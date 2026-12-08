import hashlib
import json
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import build_candidate as candidate


class CandidateBuildTests(unittest.TestCase):
    def test_manifest_allows_only_flat_explicit_runtime_files(self):
        dockerfile = b'FROM fixture\nCOPY main.py index.html media_metadata.py ./\nUSER fixture\n'
        files, recipe = candidate.manifest(dockerfile)
        self.assertEqual(files,['main.py','index.html','media_metadata.py'])
        self.assertEqual(recipe,'FROM fixture\nCOPY <runtime-files> ./\nUSER fixture\n')
        for invalid in (b'COPY main.py ../private index.html ./\n',b'COPY main.py *.py index.html ./\n',
                        b'COPY main.py index.html /other\n',b'COPY main.py main.py index.html ./\n',
                        b'COPY main.py helper.py ./\n',b'COPY main.py index.html ./\nCOPY main.py index.html ./\n'):
            with self.subTest(value=invalid),self.assertRaises(ValueError):
                candidate.manifest(invalid)

    def test_source_layer_rejects_dependency_changes_and_removed_runtime_files(self):
        base = {'Dockerfile':b'FROM fixture\nCOPY main.py index.html helper.py ./\n',
                'requirements.lock':b'pin','requirements.txt':b'pin'}
        for changed in ({'requirements.lock':b'new pin'},
                        {'Dockerfile':b'FROM other\nCOPY main.py index.html helper.py ./\n'},
                        {'Dockerfile':b'FROM fixture\nCOPY main.py index.html ./\n'}):
            with patch.object(candidate,'source',side_effect=lambda rev,name: (base if rev=='old' else {**base,**changed})[name]):
                with self.assertRaises(ValueError):
                    candidate.check_build_contract('old','new')
        with patch.object(candidate,'source',side_effect=lambda rev,name: base[name] if rev=='old' or name!='Dockerfile' else b'FROM fixture\nCOPY main.py index.html helper.py added.py ./\n'):
            self.assertEqual(candidate.check_build_contract('old','new')[1][-1],'added.py')

    def test_refuse_latest_and_dirty_tree_before_docker(self):
        with patch.object(candidate,'run') as run:
            with self.assertRaises(ValueError):
                candidate.build('streamerrec-streamrec:latest','1234567','abcdef0')
            run.assert_not_called()
        with patch.object(candidate,'git',return_value=b' M main.py\n'),patch.object(candidate,'inspect') as inspect:
            with self.assertRaises(ValueError):
                candidate.build('streamerrec-streamrec:rollback-fixture','1234567','abcdef0')
            inspect.assert_not_called()

    def test_native_build_input_change_requires_canonical_rebuild(self):
        old={'Dockerfile':b'FROM fixture\nCOPY main.py index.html fixed_curl_build.py ./\n',
             'requirements.lock':b'pin','requirements.txt':b'pin','fixed_curl_build.py':b'old'}
        with patch.object(candidate,'source',side_effect=lambda rev,name:
                          b'new' if rev=='new' and name=='fixed_curl_build.py' else old[name]):
            with self.assertRaisesRegex(ValueError,'Native dependency build inputs'):
                candidate.check_build_contract('old','new')

    def test_candidate_must_preserve_config_and_exact_layer_prefix(self):
        base={'RootFS':{'Layers':['fixture1','fixture2']},'Config':{'User':'fixture','Labels':{'title':'fixture'},'Cmd':['server']}}
        good={'RootFS':{'Layers':['fixture1','fixture2','source']},'Config':{'User':'fixture','Labels':{'title':'fixture','org.opencontainers.image.revision':'rev'},'Cmd':['server']}}
        candidate.verify_image_contract(base,good,'rev')
        for bad in ({**good,'RootFS':{'Layers':['fixture1','fixture2','source','extra']}},
                    {**good,'Config':{**good['Config'],'User':'root'}},
                    {**good,'Config':{**good['Config'],'Cmd':['other']}}):
            with self.assertRaises(ValueError):candidate.verify_image_contract(base,bad,'rev')

    def test_local_daemon_endpoint_respects_context_and_rootless_host(self):
        socket = SimpleNamespace(st_mode=stat.S_IFSOCK)
        endpoint = b'unix:///run/user/999/docker.sock\n'
        with patch.dict(candidate.os.environ, {'DOCKER_CONTEXT':'fixture','DOCKER_HOST':'ssh://remote'},clear=True), \
             patch.object(candidate,'run',return_value=SimpleNamespace(stdout=endpoint)) as run, \
             patch.object(Path,'stat',return_value=socket) as inspect_socket:
            candidate.require_local_daemon()
            self.assertEqual(run.call_args.args[-1],'fixture')
            inspect_socket.assert_called_once()
        with patch.dict(candidate.os.environ, {'DOCKER_HOST':endpoint.decode().strip()},clear=True), \
             patch.object(candidate,'run') as run,patch.object(Path,'stat',return_value=socket):
            candidate.require_local_daemon()
            run.assert_not_called()

    def test_remote_or_unverifiable_endpoint_is_rejected(self):
        for endpoint in ('ssh://remote','tcp://127.0.0.1:2375','unix://relative','unix:///missing'):
            with self.subTest(endpoint=endpoint),patch.dict(candidate.os.environ,{'DOCKER_HOST':endpoint},clear=True), \
                 patch.object(candidate,'run') as run,patch.object(Path,'stat',side_effect=FileNotFoundError):
                with self.assertRaisesRegex(ValueError,'local Docker|Local Docker'):
                    candidate.require_local_daemon()
                run.assert_not_called()
        with patch.dict(candidate.os.environ,{},clear=True), \
             patch.object(candidate,'run',side_effect=subprocess.TimeoutExpired('docker',10)):
            with self.assertRaisesRegex(ValueError,'endpoint could not be verified'):
                candidate.require_local_daemon()

    def test_every_build_filesystem_must_have_headroom(self):
        repo,temp,store = map(Path,('/fixture/repo','/fixture/temp','/fixture/docker'))
        info = json.dumps({'os':'linux','system':'Fixture Linux','root':str(store)}).encode()
        for low, label in ((None,None),(repo,'Repository'),(temp,'Temporary build directory'),(store,'Docker data root')):
            with self.subTest(low=low),patch.object(candidate,'ROOT',repo), \
                 patch.object(candidate.tempfile,'gettempdir',return_value=str(temp)), \
                 patch.object(candidate,'run',return_value=SimpleNamespace(stdout=info)), \
                 patch.object(Path,'is_dir',return_value=True), \
                 patch.object(candidate.shutil,'disk_usage',side_effect=lambda path: SimpleNamespace(free=candidate.MIN_FREE_BYTES-int(path==low))) as usage:
                if low is None:
                    candidate.require_build_space()
                    self.assertEqual([call.args[0] for call in usage.call_args_list],[repo,temp,store])
                else:
                    with self.assertRaisesRegex(ValueError,label+' has less than 20 GiB'):
                        candidate.require_build_space()

    def test_unverifiable_docker_storage_fails_closed(self):
        valid = {'os':'linux','system':'Fixture Linux','root':'/fixture/docker'}
        for info in (b'not json',json.dumps({**valid,'root':'relative'}).encode(),
                     json.dumps({**valid,'system':'Docker Desktop'}).encode(),
                     json.dumps({**valid,'os':'windows'}).encode()):
            with self.subTest(info=info),patch.object(candidate,'run',return_value=SimpleNamespace(stdout=info)), \
                 patch.object(candidate.shutil,'disk_usage') as usage:
                with self.assertRaisesRegex(ValueError,'Docker data root could not be verified'):
                    candidate.require_build_space()
                usage.assert_not_called()
        with patch.object(candidate,'run',return_value=SimpleNamespace(stdout=json.dumps(valid).encode())), \
             patch.object(Path,'is_dir',return_value=True), \
             patch.object(candidate.shutil,'disk_usage',side_effect=[SimpleNamespace(free=candidate.MIN_FREE_BYTES)]*2+[PermissionError()]):
            with self.assertRaisesRegex(ValueError,'Docker data root disk headroom could not be verified'):
                candidate.require_build_space()

    def test_build_space_failure_prevents_context_creation_and_build(self):
        rev='a'*40
        base={'Id':'fixture'}
        with patch.object(candidate,'git',side_effect=[b'',rev.encode()]), \
             patch.object(candidate,'revision',return_value=rev), \
             patch.object(candidate,'check_build_contract',return_value=(['main.py'],['main.py'])), \
             patch.object(candidate,'require_local_daemon'),patch.object(candidate,'inspect',side_effect=[base,None]), \
             patch.object(candidate,'verify_files'), \
             patch.object(candidate,'require_build_space',side_effect=ValueError('Docker data root has less than 20 GiB free')), \
             patch.object(candidate.tempfile,'TemporaryDirectory') as directory,patch.object(candidate,'run') as run:
            with self.assertRaisesRegex(ValueError,'Docker data root'):
                candidate.build('streamerrec-streamrec:rollback-fixture',rev,rev)
            directory.assert_not_called()
            run.assert_not_called()

    def test_file_verification_never_pulls(self):
        payload=b'fixture source'
        output=json.dumps({'main.py':hashlib.sha256(payload).hexdigest()}).encode()
        with patch.object(candidate,'source',return_value=payload), \
             patch.object(candidate,'run',return_value=SimpleNamespace(stdout=output)) as run:
            candidate.verify_files('streamerrec-streamrec:fixture','rev',['main.py'])
            self.assertIn('--pull=never',run.call_args.args)
            self.assertIn('--network',run.call_args.args)

    def test_existing_candidate_still_verifies_provenance_without_new_build(self):
        rev='a'*40
        base={'Id':'base','RootFS':{'Layers':['base']},'Config':{'User':'fixture'}}
        existing={'Id':'candidate','Size':123,'RootFS':{'Layers':['base','source']},
                  'Config':{'User':'fixture','Labels':{'org.opencontainers.image.revision':rev}}}
        with patch.object(candidate,'git',side_effect=[b'',rev.encode()]), \
             patch.object(candidate,'revision',return_value=rev), \
             patch.object(candidate,'check_build_contract',return_value=(['main.py'],['main.py'])), \
             patch.object(candidate,'require_local_daemon'), \
             patch.object(candidate,'inspect',side_effect=[base,existing,base]), \
             patch.object(candidate,'verify_files') as verify, \
             patch.object(candidate,'require_build_space') as space,patch.object(candidate,'run') as run:
            result=candidate.build('streamerrec-streamrec:rollback-fixture',rev,rev)
            self.assertEqual(result['image_id'],'candidate')
            self.assertEqual(verify.call_count,2)
            space.assert_not_called()
            run.assert_not_called()
