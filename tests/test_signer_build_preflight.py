"""Synthetic-only release gate tests: no Cargo build, provider or Docker."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest
from unittest.mock import patch, Mock

from scripts import signer_build_preflight as gate


class SignerBuildPreflightTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name).resolve()
        self.paths = {}
        for name in ("protected_root", "source", "target", "cargo_home", "scratch"):
            path = root / name
            path.mkdir()
            self.paths[name] = path
        self.args = argparse.Namespace(**self.paths, cargo="/fixture/cargo",
                                       rustc="/fixture/rustc", scope="broker",
                                       min_disk_gib=8, min_memory_gib=2)

    def test_same_device_and_nested_dirs_are_rejected(self):
        with patch.object(gate, "device", return_value=1):
            self.assertFalse(gate.layout_ok(*self.paths.values()))
        with patch.object(gate, "device", side_effect=lambda p: 1 if p == self.paths["protected_root"] else 2):
            self.assertTrue(gate.layout_ok(*self.paths.values()))
            nested = dict(self.paths, target=self.paths["source"] / "target")
            self.assertFalse(gate.layout_ok(*nested.values()))
        with patch.object(gate, "offline_graph") as graph:
            self.assertIn("separate_build_device_or_layout_unverified", gate.check(self.args)["blockers"])
            graph.assert_not_called()

    def test_resource_and_configuration_fail_before_cargo(self):
        with patch.object(gate, "layout_ok", return_value=True), \
             patch.object(gate.shutil, "disk_usage", return_value=Mock(free=7*gate.GIB)), \
             patch.object(gate, "available_memory", return_value=None), \
             patch.object(gate, "offline_graph") as graph:
            report = gate.check(self.args)
            self.assertIn("disk_below_operator_budget", report["blockers"])
            self.assertIn("memory_below_budget_or_unverified", report["blockers"])
            graph.assert_not_called()
        with patch.object(gate, "layout_ok", return_value=True), \
             patch.object(gate.shutil, "disk_usage", return_value=Mock(free=9*gate.GIB)), \
             patch.object(gate, "available_memory", return_value=3*gate.GIB), \
             patch.object(gate, "has_cargo_config", return_value=True), \
             patch.object(gate, "offline_graph") as graph:
            self.assertIn("ambient_cargo_configuration_present", gate.check(self.args)["blockers"])
            graph.assert_not_called()

    def test_success_is_advisory_and_missing_graph_blocks(self):
        with patch.object(gate, "layout_ok", return_value=True), \
             patch.object(gate.shutil, "disk_usage", return_value=Mock(free=9*gate.GIB)), \
             patch.object(gate, "available_memory", return_value=3*gate.GIB), \
             patch.object(gate, "has_cargo_config", return_value=False), \
             patch.object(gate, "executable", side_effect=Path), \
             patch.object(gate, "verified_source", return_value=True) as verify, \
             patch.object(gate, "offline_graph", return_value=True) as graph:
            report = gate.check(self.args)
            self.assertEqual(report["blockers"], [])
            self.assertTrue(report["offline_graph_resolved"])
            self.assertFalse(report["build_authorized"])
            self.assertFalse(report["deployment_authorized"])
            self.assertFalse(report["build_performed"])
            graph.return_value = False
            self.assertIn("locked_offline_graph_unavailable", gate.check(self.args)["blockers"])
            graph.reset_mock()
            verify.return_value = False
            self.assertIn("reviewed_source_tree_unverified", gate.check(self.args)["blockers"])
            graph.assert_not_called()

    def test_graph_uses_locked_offline_only_and_scrubbed_environment(self):
        with patch.dict(os.environ, {"CARGO_REGISTRIES_CRATES_IO_TOKEN": "fixture",
                                     "RUSTC_WRAPPER": "fixture",
                                     "HTTP_PROXY": "fixture"}):
            env = gate.safe_environment(self.paths["cargo_home"], self.paths["target"],
                                        self.paths["scratch"], Path("/fixture/rustc"))
        self.assertNotIn("CARGO_REGISTRIES_CRATES_IO_TOKEN", env)
        self.assertNotIn("RUSTC_WRAPPER", env)
        self.assertNotIn("HTTP_PROXY", env)
        self.assertEqual(env["CARGO_NET_OFFLINE"], "true")
        self.assertEqual(env["CARGO_BUILD_JOBS"], "1")
        with patch.object(gate.subprocess, "run", return_value=Mock(returncode=0)) as run:
            self.assertTrue(gate.offline_graph(Path("/fixture/cargo"), self.paths["source"], env, "broker"))
            command = run.call_args.args[0]
            self.assertEqual(command[:6], ["/fixture/cargo", "tree", "--locked", "--offline", "-p", "ttl-live-api"])
            self.assertEqual(run.call_args.kwargs["env"], env)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["timeout"], gate.COMMAND_TIMEOUT)
            gate.offline_graph(Path("/fixture/cargo"), self.paths["source"], env, "workspace")
            self.assertIn("--workspace", run.call_args.args[0])

    def test_ancestor_config_is_detected_without_reading_contents(self):
        config = self.paths["source"].parent / ".cargo"
        config.mkdir()
        (config / "config.toml").write_text("fixture only")
        self.assertTrue(gate.has_cargo_config(self.paths["source"], self.paths["cargo_home"], self.paths["scratch"]))

    def test_credential_file_blocks_without_reading_contents(self):
        (self.paths["cargo_home"] / "credentials.toml").write_text("fixture only")
        with patch.object(gate, "layout_ok", return_value=True), \
             patch.object(gate.shutil, "disk_usage", return_value=Mock(free=9*gate.GIB)), \
             patch.object(gate, "available_memory", return_value=3*gate.GIB), \
             patch.object(gate, "offline_graph") as graph:
            self.assertIn("cargo_credentials_present", gate.check(self.args)["blockers"])
            graph.assert_not_called()

    @unittest.skipUnless(shutil.which("git"), "Real Git fixture requires host Git")
    def test_actual_git_tree_verification_rejects_hidden_change_and_extra_file(self):
        source = self.paths["source"]
        env = gate.safe_environment(self.paths["cargo_home"], self.paths["target"],
                                    self.paths["scratch"], Path("/fixture/rustc"))
        def git(*args):
            return subprocess.run(["git", "-C", str(source), *args],
                                  env=env, check=True, capture_output=True).stdout
        git("init", "-q")
        lock = source / "Cargo.lock"
        lock.write_text("fixture lock")
        git("add", "Cargo.lock")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        tree = git("rev-parse", "HEAD^{tree}").decode().strip()
        with patch.object(gate, "REVIEWED_TREE", tree):
            self.assertTrue(gate.verified_source(source, env))
            git("update-index", "--assume-unchanged", "Cargo.lock")
            lock.write_text("modified fixture")
            self.assertFalse(gate.verified_source(source, env))
            lock.write_text("fixture lock")
            (source / "extra").write_text("untracked")
            self.assertFalse(gate.verified_source(source, env))

    def test_source_bytes_and_untracked_files_checked_without_git(self):
        source = self.paths["source"]
        data = b"fixture lock"
        lock = source / "Cargo.lock"
        lock.write_bytes(data)
        digest = hashlib.sha1(b"blob 12\0" + data, usedforsecurity=False).hexdigest().encode()
        listing = b"100644 blob " + digest + b"\tCargo.lock\0"
        with patch.object(gate.subprocess, "run", side_effect=[
            Mock(stdout=gate.REVIEWED_TREE.encode()), Mock(stdout=listing),
            Mock(stdout=gate.REVIEWED_TREE.encode()), Mock(stdout=listing),
            Mock(stdout=gate.REVIEWED_TREE.encode()), Mock(stdout=listing),
        ]):
            self.assertTrue(gate.verified_source(source, {}))
            lock.write_bytes(b"changed lock")
            self.assertFalse(gate.verified_source(source, {}))
            lock.write_bytes(data)
            (source / "ignored").write_text("fixture")
            self.assertFalse(gate.verified_source(source, {}))

    def test_memory_headroom_includes_ancestor_cgroup_limits(self):
        root = self.paths["scratch"]
        proc, cgroup = root / "proc", root / "cgroup"
        (proc / "self").mkdir(parents=True)
        (cgroup / "parent/child").mkdir(parents=True)
        (proc / "meminfo").write_text("MemAvailable: 8388608 kB\n")
        (proc / "self/cgroup").write_text("0::/parent/child\n")
        (cgroup / "memory.max").write_text("max")
        (cgroup / "parent/memory.max").write_text(str(4*gate.GIB))
        (cgroup / "parent/memory.current").write_text(str(3*gate.GIB))
        (cgroup / "parent/child/memory.max").write_text("max")
        self.assertEqual(gate.available_memory(proc, cgroup), gate.GIB)
        (proc / "self/cgroup").write_text("1:memory:/legacy\n")
        self.assertIsNone(gate.available_memory(proc, cgroup))

    def test_subprocess_timeout_fails_closed_without_error_details(self):
        with patch.object(gate, "layout_ok", return_value=True), \
             patch.object(gate.shutil, "disk_usage", return_value=Mock(free=9*gate.GIB)), \
             patch.object(gate, "available_memory", return_value=3*gate.GIB), \
             patch.object(gate, "has_cargo_config", return_value=False), \
             patch.object(gate, "executable", side_effect=Path), \
             patch.object(gate, "verified_source", return_value=True), \
             patch.object(gate, "offline_graph", side_effect=subprocess.TimeoutExpired("fixture-private-path", 30)):
            report = gate.check(self.args)
            self.assertIn("preflight_unverified", report["blockers"])
            self.assertNotIn("fixture-private-path", str(report))


if __name__ == "__main__":
    unittest.main()
