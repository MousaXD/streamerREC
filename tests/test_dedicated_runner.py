"""Preflight fixtures; never connect to a daemon or build anything."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import verify_dedicated_runner as runner


class DedicatedRunnerTests(unittest.TestCase):
    def test_host_identity_rejects_protected_or_wrong_runner(self):
        trusted = runner.sha256(b'fixture-runner')
        protected = runner.sha256(b'fixture-protected')
        runner.identity(b'fixture-runner', trusted, protected)
        for host, expected, denied in [(b'fixture-protected', trusted, protected),
                                      (b'fixture-runner', trusted, trusted),
                                      (b'fixture-runner', 'short', protected)]:
            with self.assertRaises(ValueError):
                runner.identity(host, expected, denied)

    def test_hardware_requires_both_memory_and_storage(self):
        with patch.object(runner, 'available_memory', return_value=16*runner.GIB), \
             patch.object(runner.shutil, 'disk_usage', return_value=Mock(free=40*runner.GIB)):
            runner.resources(Path('/fixture'), Path('/docker'))
        with patch.object(runner, 'available_memory', return_value=15*runner.GIB):
            with self.assertRaisesRegex(ValueError, 'memory'):
                runner.resources(Path('/fixture'))
        with patch.object(runner, 'available_memory', return_value=16*runner.GIB), \
             patch.object(runner.shutil, 'disk_usage', side_effect=[Mock(free=50*runner.GIB), Mock(free=39*runner.GIB)]):
            with self.assertRaisesRegex(ValueError, 'disk'):
                runner.resources(Path('/fixture'), Path('/docker'))

    def test_manifest_binds_exact_recipe_and_immutable_ids(self):
        dig = 'a'*64
        rev = 'b'*40
        snapshot = {Path('signer/Cargo.lock'): (b'lock', 0o644),
                    Path('requirements.lock'): (b'python', 0o644),
                    Path('signer/Dockerfile'): (f'FROM rust:1@sha256:{dig} AS builder\nFROM debian:1@sha256:{dig} AS runtime\n'.encode(), 0o644),
                    Path('Dockerfile'): (f'FROM python:1@sha256:{dig}\n'.encode(), 0o644)}
        manifest = {'revision': rev, 'images': {role: 'sha256:'+dig for role in runner.ROLES}}
        for key, name in [('signer_lock_sha256','signer/Cargo.lock'),('recorder_lock_sha256','requirements.lock'),
                          ('signer_recipe_sha256','signer/Dockerfile'),('recorder_recipe_sha256','Dockerfile')]:
            manifest[key] = runner.sha256(snapshot[Path(name)][0])
        _, bases, _ = runner.recipe_inputs(snapshot, rev, manifest)
        self.assertEqual(bases['runtime'], 'debian:1@sha256:'+dig)
        with self.assertRaises(ValueError):
            runner.recipe_inputs(snapshot, 'c'*40, manifest)
        manifest['images']['builder'] = 'rust:latest'
        with self.assertRaises(ValueError):
            runner.recipe_inputs(snapshot, rev, manifest)

    def test_base_digest_and_layer_ancestry(self):
        digest = 'a'*64
        image = 'sha256:'+'b'*64
        base = {'Id': 'sha256:'+'c'*64, 'RepoDigests': ['rust@sha256:'+digest], 'RootFS': {'Layers':['base']}}
        derived = {'Id':image,'Os':'linux','Architecture':'amd64','RootFS':{'Layers':['base','deps']},'Config':{}}
        ref = 'rust:1@sha256:'+digest
        runner.verify_image(base, derived, ref, image)
        with self.assertRaises(ValueError):
            runner.verify_image({**base,'RepoDigests':[]}, derived, ref, image)
        with self.assertRaises(ValueError):
            runner.verify_image(base, {**derived,'RootFS':{'Layers':['different']}}, ref, image)
        with self.assertRaises(ValueError):
            runner.verify_image(base, {**derived,'Config':{'Env':['API_TOKEN=fixture']}}, ref, image)

    @unittest.skipUnless(shutil.which('git'), 'Git fixture requires Git')
    def test_source_verification_rejects_hidden_and_ignored_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            runner.git(root,'init','-q')
            lock = root/'fixture.lock'
            lock.write_text('fixture')
            (root/'.gitignore').write_text('ignored\n')
            runner.git(root,'add','.')
            runner.git(root,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture')
            rev = runner.git(root,'rev-parse','HEAD').decode().strip()
            self.assertEqual(runner.exact_source(root,rev)[Path('fixture.lock')][0], b'fixture')
            runner.git(root,'update-index','--assume-unchanged','fixture.lock')
            lock.write_text('changed')
            with self.assertRaisesRegex(ValueError, 'source_bytes_mismatch'):
                runner.exact_source(root,rev)
            lock.write_text('fixture')
            (root/'ignored').write_text('fixture only')
            with self.assertRaisesRegex(ValueError, 'unexpected_source_file'):
                runner.exact_source(root,rev)

    def test_build_command_is_isolated_and_capped(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            docker = runner.Docker(root)
            with patch.object(runner.subprocess, 'run') as invoke:
                docker.run('fixture','sha256:'+'a'*64,'true',[(root,'/src',True)],
                           workdir='/src',user='999:999',readonly=True,timeout=10)
            args = invoke.call_args.args[0]
            for token in ('--read-only','--network','none','--pull','never','--cap-drop','ALL','--memory','12g','--pids-limit','512','-i'):
                self.assertIn(token,args)
            self.assertEqual(invoke.call_args.kwargs['env'],runner.ENV)
            self.assertNotIn('--privileged',args)
