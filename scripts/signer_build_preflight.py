"""Advisory feasibility check for a dedicated Linux offline signer test runner.

Never builds, fetches, runs a broker, or authorizes deployment. Run only on
an operator-approved runner with preprovisioned non-secret dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess


REVIEWED_TREE = "5332264916ed34b8f38a1c67466205a9cc7a15b7"
GIB = 1024**3
COMMAND_TIMEOUT = 30


def canonical_dir(value):
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("invalid directory")
    return path


def device(path):
    return path.stat().st_dev


def layout_ok(protected, source, target, cache, scratch):
    build_dirs = (source, target, cache, scratch)
    # No nested/aliased paths. The build output, cache and temporary files
    # must all use the same separately provisioned device.
    if any(a == b or a.is_relative_to(b) or b.is_relative_to(a)
           for i, a in enumerate(build_dirs) for b in build_dirs[i+1:]):
        return False
    devices = {device(p) for p in build_dirs}
    return len(devices) == 1 and device(protected) not in devices


def available_memory(proc_root=Path("/proc"), root=Path("/sys/fs/cgroup")):
    """Conservative Linux host/cgroup-v2 headroom, not a memory reservation."""
    try:
        available = next(int(line.split()[1]) * 1024
                         for line in (proc_root / "meminfo").read_text().splitlines()
                         if line.startswith("MemAvailable:"))
        groups = (proc_root / "self/cgroup").read_text().splitlines()
        # v1/hybrid accounting is not supported by this gate.
        if len(groups) != 1 or not groups[0].startswith("0::/"):
            return None
        current = root / groups[0][4:]
        if not current.is_dir() or not current.is_relative_to(root):
            return None
        # A parent cgroup can impose a tighter limit than our own group.
        for group in (current, *current.parents):
            if not group.is_relative_to(root):
                break
            limit_file = group / "memory.max"
            if not limit_file.is_file():
                # A root cgroup may have no local memory controller limit.
                if group != root:
                    return None
                continue
            limit = limit_file.read_text().strip()
            if limit != "max":
                used = int((group / "memory.current").read_text().strip())
                if used < 0 or int(limit) <= 0:
                    return None
                available = min(available, max(0, int(limit) - used))
        return max(0, available)
    except (OSError, ValueError, StopIteration, IndexError):
        return None


def safe_environment(cache, target, scratch, rustc):
    # Do not inherit tokens, proxy settings, wrappers, flags, or the user's
    # Cargo/Rustup configuration. Use actual provisioned toolchain binaries,
    # not rustup shims that would require another user's home.
    return {
        "PATH": os.defpath,
        "HOME": str(scratch),
        "CARGO_HOME": str(cache),
        "CARGO_TARGET_DIR": str(target),
        "TMPDIR": str(scratch),
        "RUSTC": str(rustc),
        "CARGO_NET_OFFLINE": "true",
        "CARGO_BUILD_JOBS": "1",
        "CARGO_PROFILE_DEV_DEBUG": "0",
        "CARGO_PROFILE_TEST_DEBUG": "0",
        "CARGO_INCREMENTAL": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "LC_ALL": "C",
    }


def has_cargo_config(source, cache, scratch):
    # Cargo can load ancestor configuration even for an explicit manifest.
    # Refuse it rather than inspect potentially sensitive configuration.
    config_dirs = [cache, scratch / ".cargo",
                   *(parent / ".cargo" for parent in (source, *source.parents))]
    return any(os.path.lexists(directory / name)
               for directory in config_dirs for name in ("config", "config.toml"))


def verified_source(source, env):
    command = ["git", "-c", "core.fsmonitor=false", "-C", str(source)]
    tree = subprocess.run([*command, "rev-parse", "HEAD^{tree}"],
                          env=env, capture_output=True, timeout=COMMAND_TIMEOUT,
                          check=True).stdout.strip()
    if tree != REVIEWED_TREE.encode("ascii"):
        return False
    # Verify actual bytes, not just git status (which can hide changes via
    # skip-worktree/assume-unchanged). The reviewed tree has 784 regular
    # files, about 5.2 MB total; keep this verification bounded.
    listing = subprocess.run([*command, "ls-tree", "-r", "-z", REVIEWED_TREE],
                             env=env, capture_output=True, timeout=COMMAND_TIMEOUT,
                             check=True).stdout
    if len(listing) > 1024**2:
        return False
    expected = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, digest = metadata.split()
        relative = Path(os.fsdecode(name))
        if (kind != b"blob" or mode not in (b"100644", b"100755")
                or relative.is_absolute() or ".." in relative.parts
                or ".git" in relative.parts or relative in expected):
            return False
        expected[relative] = (mode, digest)
    if not expected or len(expected) > 1000 or Path("Cargo.lock") not in expected:
        return False
    seen = set()
    total = 0
    directories = 0
    def failed(error):
        raise error
    for directory, dirs, files in os.walk(source, followlinks=False, onerror=failed):
        directories += 1
        if directories > 1500 or len(dirs) > 1500 or len(files) > 1000:
            return False
        root = Path(directory)
        if root == source:
            if ".git" in dirs:
                dirs.remove(".git")
            if ".git" in files:  # worktree metadata file
                files.remove(".git")
        for name in dirs:
            if not stat.S_ISDIR((root / name).lstat().st_mode):
                return False
        for name in files:
            path = root / name
            relative = path.relative_to(source)
            if relative not in expected:
                return False
            info = path.lstat()
            mode, digest = expected[relative]
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 1024**2
                    or bool(info.st_mode & stat.S_IXUSR) != (mode == b"100755")):
                return False
            total += info.st_size
            if total > 10 * 1024**2:
                return False
            with path.open("rb") as stream:
                data = stream.read(1024**2 + 1)
            if len(data) != info.st_size:
                return False
            actual = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data,
                                  usedforsecurity=False).hexdigest().encode("ascii")
            if actual != digest:
                return False
            seen.add(relative)
    return seen == expected.keys()


def offline_graph(cargo, source, env, scope):
    selection = ["--workspace"] if scope == "workspace" else ["-p", "ttl-live-api"]
    result = subprocess.run(
        [str(cargo), "tree", "--locked", "--offline", *selection,
         "-e", "normal,build,dev"],
        cwd=source, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=COMMAND_TIMEOUT, check=False,
    )
    return result.returncode == 0


def executable(value):
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("invalid toolchain executable")
    return path


def check(args):
    report = {"scope": args.scope, "source_verified": False,
              "offline_graph_resolved": False, "separate_device": False,
              "disk_free_bytes": None, "memory_available_bytes": None,
              "blockers": [], "build_authorized": False,
              "deployment_authorized": False, "build_performed": False}
    reasons = report["blockers"]
    try:
        protected, source, target, cache, scratch = (
            canonical_dir(getattr(args, name))
            for name in ("protected_root", "source", "target", "cargo_home", "scratch")
        )
        if not layout_ok(protected, source, target, cache, scratch):
            reasons.append("separate_build_device_or_layout_unverified")
            return report
        report["separate_device"] = True
        report["disk_free_bytes"] = min(shutil.disk_usage(p).free
                                        for p in (source, target, cache, scratch))
        report["memory_available_bytes"] = available_memory()
        if report["disk_free_bytes"] < args.min_disk_gib * GIB:
            reasons.append("disk_below_operator_budget")
        memory = report["memory_available_bytes"]
        if memory is None or memory < args.min_memory_gib * GIB:
            reasons.append("memory_below_budget_or_unverified")
        if reasons:
            return report
        if has_cargo_config(source, cache, scratch):
            reasons.append("ambient_cargo_configuration_present")
            return report
        if any(os.path.lexists(cache / name) for name in ("credentials", "credentials.toml")):
            reasons.append("cargo_credentials_present")
            return report
        cargo, rustc = executable(args.cargo), executable(args.rustc)
        env = safe_environment(cache, target, scratch, rustc)
        report["source_verified"] = verified_source(source, env)
        if not report["source_verified"]:
            reasons.append("reviewed_source_tree_unverified")
            return report
        report["offline_graph_resolved"] = offline_graph(cargo, source, env, args.scope)
        if not report["offline_graph_resolved"]:
            reasons.append("locked_offline_graph_unavailable")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        reasons.append("preflight_unverified")
    return report


def positive_int(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("positive GiB budget required")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("protected-root", "source", "target", "cargo-home", "scratch",
                 "cargo", "rustc"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--min-disk-gib", required=True, type=positive_int)
    parser.add_argument("--min-memory-gib", required=True, type=positive_int)
    parser.add_argument("--scope", choices=("broker", "workspace"), default="broker")
    report = check(parser.parse_args())
    print(json.dumps(report, sort_keys=True))
    return 2 if report["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
