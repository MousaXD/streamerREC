"""Build an offline source-layer candidate from a verified local base image.

This is deliberately not a dependency build or deployment command. It only
accepts committed source, an explicit base revision and an existing local
base image; it never retags latest, starts production or prunes images.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
MIN_FREE_BYTES = 20 * 1024**3
IMAGE = 'streamerrec-streamrec'
_FILE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*')
_TAG = re.compile(r'streamerrec-streamrec:[A-Za-z0-9][A-Za-z0-9_.-]{0,100}')


def run(*args, check=True, capture=True, timeout=None):
    return subprocess.run(args, cwd=ROOT, check=check, stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None, timeout=timeout)


def git(*args):
    return run('git', *args).stdout


def revision(value):
    if not re.fullmatch(r'[0-9a-fA-F]{7,40}', value):
        raise ValueError('Use an explicit commit hash')
    return git('rev-parse', '--verify', value + '^{commit}').decode().strip()


def source(rev, name):
    return git('show', f'{rev}:{name}')


def manifest(dockerfile):
    """Only accept the explicit flat runtime COPY allowlist in this project."""
    lines = dockerfile.decode().splitlines(keepends=True)
    copies = [i for i, line in enumerate(lines) if line.startswith('COPY main.py ')]
    if len(copies) != 1:
        raise ValueError('Unrecognized runtime COPY manifest; use canonical build')
    index = copies[0]
    parts = lines[index].split()
    if parts[-1] != './' or len(parts) < 4:
        raise ValueError('Unrecognized runtime COPY destination')
    files = parts[1:-1]
    if len(set(files)) != len(files) or any(not _FILE.fullmatch(name) or '..' in name for name in files):
        raise ValueError('Invalid runtime file manifest')
    if not {'main.py','index.html'} <= set(files):
        raise ValueError('Required runtime files missing')
    lines[index] = 'COPY <runtime-files> ./\n'
    return files, ''.join(lines)


def check_build_contract(base_rev, rev):
    base_files, base_recipe = manifest(source(base_rev,'Dockerfile'))
    files, recipe = manifest(source(rev,'Dockerfile'))
    if base_recipe != recipe or any(source(base_rev,name) != source(rev,name) for name in ('requirements.lock','requirements.txt')):
        raise ValueError('Dependency/build recipe changed; canonical rebuild required')
    # These source files also participate in compiling/installing the native
    # dependency, not just the final application's source layer.
    if any(name in files and (name not in base_files or source(base_rev,name)!=source(rev,name))
           for name in ('fixed_curl_build.py','fixed_curl_inputs.py','curl_content_policy.py')):
        raise ValueError('Native dependency build inputs changed; canonical rebuild required')
    if not set(base_files) <= set(files):
        raise ValueError('Runtime file removal requires canonical rebuild')
    return base_files, files


def inspect(tag):
    result = run('docker','image','inspect',tag,check=False)
    if result.returncode:
        return None
    return json.loads(result.stdout)[0]


def require_local_daemon():
    """A remote daemon's data-root path cannot be checked with local statvfs."""
    try:
        # Docker's explicit context takes precedence over DOCKER_HOST.
        context = os.environ.get('DOCKER_CONTEXT')
        endpoint = os.environ.get('DOCKER_HOST') if not context else None
        if not endpoint:
            args = ('docker','context','inspect','--format','{{(index .Endpoints "docker").Host}}')
            endpoint = run(*args, *([context] if context else []), timeout=10).stdout.decode().strip()
        if not endpoint.startswith('unix:///') or not stat.S_ISSOCK(Path(endpoint[7:]).stat().st_mode):
            raise ValueError('Candidate preparation requires a local Docker Unix socket')
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise ValueError('Local Docker daemon endpoint could not be verified') from None


def require_build_space():
    """Check each filesystem used by a new source layer before creating it."""
    try:
        temp_root = Path(tempfile.gettempdir())
    except OSError:
        raise ValueError('Temporary build directory could not be verified') from None
    try:
        info = json.loads(run('docker','info','--format',
                              '{"os":{{json .OSType}},"system":{{json .OperatingSystem}},"root":{{json .DockerRootDir}}}',
                              timeout=10).stdout)
        if (not isinstance(info,dict) or info.get('os')!='linux'
                or not isinstance(info.get('system'),str) or not info['system']
                or 'docker desktop' in info['system'].lower()
                or not isinstance(info.get('root'),str) or not Path(info['root']).is_absolute()):
            raise ValueError('Invalid Docker data root')
        docker_root = Path(info['root'])
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError('Local Docker data root could not be verified') from None
    for label, path in (('Repository', ROOT), ('Temporary build directory', temp_root), ('Docker data root', docker_root)):
        try:
            if not path.is_dir():
                raise OSError('Not an accessible directory')
            free = shutil.disk_usage(path).free
        except OSError:
            raise ValueError(f'{label} disk headroom could not be verified') from None
        if free < MIN_FREE_BYTES:
            raise ValueError(f'{label} has less than 20 GiB free for candidate build')


def verify_files(tag, rev, files):
    expected = {name:hashlib.sha256(source(rev,name)).hexdigest() for name in files}
    code = 'import hashlib,json,pathlib,sys; print(json.dumps({n:hashlib.sha256((pathlib.Path("/app")/n).read_bytes()).hexdigest() for n in sys.argv[1:]}))'
    actual = json.loads(run('docker','run','--rm','--pull=never','--network','none','--read-only','--cap-drop','ALL',
                            '--security-opt','no-new-privileges','--entrypoint','python',tag,'-c',code,*files).stdout)
    if actual != expected:
        raise ValueError('Image runtime files do not match committed source')


def verify_image_contract(base, candidate, rev):
    # The generated recipe has exactly one filesystem-changing instruction.
    # Also reject any changed command, privileges, env, or other image config.
    layers = base.get('RootFS',{}).get('Layers') or []
    actual_layers = candidate.get('RootFS',{}).get('Layers') or []
    if not layers or len(actual_layers) != len(layers) + 1 or actual_layers[:-1] != layers:
        raise ValueError('Candidate does not retain exactly the verified base plus one source layer')
    expected = dict(base.get('Config') or {})
    expected['Labels'] = {**(expected.get('Labels') or {}), 'org.opencontainers.image.revision':rev}
    if candidate.get('Config') != expected:
        raise ValueError('Candidate runtime configuration differs from verified base')


def build(base_tag, base_rev, rev):
    if not _TAG.fullmatch(base_tag) or base_tag == IMAGE + ':latest':
        raise ValueError('Use a named, preserved local rollback/base image, not latest')
    if git('status','--porcelain'):
        raise ValueError('Working tree must be clean')
    base_rev, rev = revision(base_rev), revision(rev)
    if git('rev-parse','HEAD').decode().strip() != rev:
        raise ValueError('Candidate must be the current committed HEAD')
    base_files, files = check_build_contract(base_rev, rev)
    require_local_daemon()
    base = inspect(base_tag)
    if base is None:
        raise ValueError('Local base image missing; no pull attempted')
    verify_files(base_tag, base_rev, base_files)
    candidate = IMAGE + ':candidate-' + rev[:7]
    existing = inspect(candidate)
    if existing is not None:
        if (existing.get('Config',{}).get('Labels') or {}).get('org.opencontainers.image.revision') != rev:
            raise ValueError('Existing candidate tag has a different revision; not overwritten')
    else:
        require_build_space()
        # Only committed, explicitly allowlisted source enters the context.
        with tempfile.TemporaryDirectory(prefix='streamrec-candidate-') as td:
            context = Path(td)
            for name in files:
                (context/name).write_bytes(source(rev,name))
            (context/'Dockerfile').write_text(f'FROM {base_tag}\nCOPY {" ".join(files)} /app/\nLABEL org.opencontainers.image.revision="{rev}"\n')
            run('docker','build','--pull=false','--network','none','--tag',candidate,str(context),capture=False)
        existing = inspect(candidate)
    current_base = inspect(base_tag)
    if current_base is None or current_base['Id'] != base['Id']:
        raise ValueError('Base image changed during candidate preparation')
    if existing is None or (existing.get('Config',{}).get('Labels') or {}).get('org.opencontainers.image.revision') != rev:
        raise ValueError('Candidate revision label mismatch')
    verify_image_contract(base, existing, rev)
    verify_files(candidate,rev,files)
    return {'candidate':candidate,'image_id':existing['Id'],'source_revision':rev,
            'runtime_files_verified':len(files),'size_bytes':existing['Size']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-image', required=True)
    parser.add_argument('--base-revision', required=True)
    parser.add_argument('--revision', required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(build(args.base_image,args.base_revision,args.revision),sort_keys=True))
    except (ValueError,OSError,subprocess.CalledProcessError) as exc:
        # Never print subprocess arguments/output that may contain host data.
        print(f'Candidate preparation failed: {exc if isinstance(exc,ValueError) else type(exc).__name__}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
