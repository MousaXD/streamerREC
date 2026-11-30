"""Private host asset preparation; no Docker, provider or network operations."""
import argparse
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess

SDK_SHA = "dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac"
PERMIT = b"streamrec-isolated-startup-v1\n"
MIN_FREE = 20 * 1024**3


def require_space(path):
    if shutil.disk_usage(path).free < MIN_FREE:
        raise ValueError("Less than 20 GiB free on the asset filesystem.")


def directory(path, *, strict=False):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or path.resolve() != path.absolute()
            or info.st_mode & (0o077 if strict else 0o007)):
        raise ValueError("Invalid or insecure private directory.")
    return info


def read_regular(path, limit, *, private=True):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size > limit or (private and info.st_mode & 0o007)):
            raise ValueError("Invalid or insecure regular file.")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("File changed during inspection.")
        return data


def acl(path, uid, required):
    """Verify effective mapped UID rights and reject access by unrelated users."""
    info = path.lstat()
    if info.st_mode & 0o007:
        raise ValueError("World-accessible deployment asset.")
    if info.st_uid == uid and not info.st_mode & 0o070:
        if all(info.st_mode & ({"r": 0o400, "w": 0o200, "x": 0o100}[c])
               for c in required):
            return
        raise ValueError("Mapped owner lacks required access.")
    result = subprocess.run(["getfacl", "-cpn", "--", str(path)], check=True,
                            capture_output=True, text=True)
    entries = {}
    for line in result.stdout.splitlines():
        if not line or line.startswith("#") or line.startswith("default:"):
            continue
        value = line.split("#", 1)[0].strip()
        kind, name, rights = value.split(":")
        if (kind == "user" and name and name != str(uid)
                or kind == "group" and (name or rights != "---")
                or kind == "other" and rights != "---"):
            raise ValueError("Unexpected ACL access on private asset.")
        entries[(kind, name)] = set(rights) - {"-"}
    rights = entries.get(("user", "" if info.st_uid == uid else str(uid)), set())
    if info.st_uid != uid:
        rights &= entries.get(("mask", ""), set())
    if not set(required) <= rights:
        raise ValueError("Mapped UID lacks required ACL access.")


def grant_new(path, uid, rights):
    if path.stat().st_uid != uid:
        subprocess.run(["setfacl", "-m", f"u:{uid}:{rights}", "--", str(path)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    acl(path, uid, rights.replace("-", ""))


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_directory(path, uid, rights):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        directory(path)
        acl(path, uid, rights.replace("-", ""))
    else:
        grant_new(path, uid, rights)
        sync_dir(path.parent)


def exclusive_file(path, data, uid, *, owner=False):
    # No cleanup or replacement on failure: partial provisioning is evidence.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        if owner and os.fstat(stream.fileno()).st_uid != uid:
            os.fchown(stream.fileno(), uid, -1)
        os.fsync(stream.fileno())
    if not owner:
        grant_new(path, uid, "r--")
    sync_dir(path.parent)


def exists(path):
    return os.path.lexists(path)


def base(uid, prepare=False):
    for path, rights in ((Path("recordings"), "rwx"), (Path("backup-control"), "r-x")):
        if prepare:
            make_directory(path, uid, rights)
        else:
            directory(path)
            acl(path, uid, rights.replace("-", ""))
        require_space(path)


def signer_assets(uid, source=None):
    assets = Path(".local-signer")
    control = Path("backup-control")
    broker = assets / "broker.key"
    recorder = control / "local-signer.key"
    sdk = assets / "webmssdk.js"
    directory(control)
    acl(control, uid, "rx")
    require_space(control)
    if source is not None:
        bundle = read_regular(source, 1024 * 1024, private=False)
        if hashlib.sha256(bundle).hexdigest() != SDK_SHA:
            raise ValueError("Offline SDK checksum mismatch.")
        # Validate existing key/SDK state before any write.
        if exists(assets):
            directory(assets)
            require_space(assets)
            acl(assets, uid, "rx")
        if exists(assets / "state") and not all(exists(p) for p in (broker, recorder, sdk)):
            raise ValueError("Existing admission state has incomplete assets; preserve for review.")
        if exists(broker) != exists(recorder):
            raise ValueError("Incomplete key pair; preserve both paths for review.")
        if exists(sdk) and read_regular(sdk, 1024 * 1024) != bundle:
            raise ValueError("Existing SDK differs; no replacement permitted.")
        if exists(broker):
            verify_keys(broker, recorder, uid)
        if exists(sdk):
            acl(sdk, uid, "r")
        if not exists(assets):
            make_directory(assets, uid, "r-x")
        if not exists(broker):
            key = secrets.token_hex(32).encode("ascii") + b"\n"
            exclusive_file(broker, key, uid)
            exclusive_file(recorder, key, uid)
        if not exists(sdk):
            exclusive_file(sdk, bundle, uid)
    directory(assets)
    require_space(assets)
    acl(assets, uid, "rx")
    verify_keys(broker, recorder, uid)
    if hashlib.sha256(read_regular(sdk, 1024 * 1024)).hexdigest() != SDK_SHA:
        raise ValueError("Signer SDK checksum mismatch.")
    acl(sdk, uid, "r")


def verify_keys(broker, recorder, uid):
    key = read_regular(broker, 65)
    if not re.fullmatch(rb"[0-9a-f]{64}\n?", key) or not hmac.compare_digest(
            key, read_regular(recorder, 65)):
        raise ValueError("Signer key files are invalid or do not match.")
    acl(broker, uid, "r")
    acl(recorder, uid, "r")


def admission(uid, enroll=False):
    state = Path(".local-signer/state")
    if enroll:
        # Existing directories, including partial enrollments, never re-arm.
        if exists(state):
            raise ValueError("Admission state already exists; no reset or rearm.")
        if os.geteuid() not in (0, uid):
            raise ValueError("First admission needs the mapped owner or authorized privileged host operator.")
        state.mkdir(mode=0o700)
        if state.stat().st_uid != uid:
            os.chown(state, uid, -1)
        exclusive_file(state / "startup-permit", PERMIT, uid, owner=True)
        sync_dir(state.parent)
    info = directory(state, strict=True)
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Admission directory must be mode 0700 and owned by mapped UID.")
    require_space(state)
    if exists(state / "runtime-blocked"):
        raise ValueError("Signer runtime admission is blocked; no automatic reset or rearm.")
    if exists(state / "startup-attempted"):
        raise ValueError("Signer startup permit already spent; no automatic reset or rearm.")
    permit = state / "startup-permit"
    if read_regular(permit, len(PERMIT)) != PERMIT:
        raise ValueError("Invalid startup permit.")
    if permit.stat().st_uid != uid or permit.stat().st_mode & 0o077:
        raise ValueError("Startup permit must be private and owned by mapped UID.")
    acl(permit, uid, "r")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare-recorder", "check-recorder",
                                            "prepare-signer", "check-signer", "enroll-first-signer"))
    parser.add_argument("uid", type=int)
    parser.add_argument("sdk", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        if not 0 < args.uid < 2**32 - 1:
            raise ValueError("Provide the verified non-root host-mapped UID.")
        if (args.sdk is not None) != (args.action == "prepare-signer"):
            raise ValueError("An offline SDK path is required only for explicit signer preparation.")
        for tool in ("getfacl", "setfacl"):
            if not shutil.which(tool):
                raise ValueError(f"Missing required host tool: {tool}")
        os.umask(0o077)
        require_space(Path("."))
        if args.action in ("prepare-recorder", "check-recorder"):
            base(args.uid, args.action == "prepare-recorder")
        else:
            signer_assets(args.uid, args.sdk)
            if args.action != "prepare-signer":
                admission(args.uid, args.action == "enroll-first-signer")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        # Never print paths from exception messages or subprocess output.
        message = str(error) if isinstance(error, ValueError) else "Host asset operation failed; preserve existing state for review."
        parser.exit(1, message + "\n")


if __name__ == "__main__":
    main()
