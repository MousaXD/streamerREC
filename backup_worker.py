"""Host-only rclone bridge. No credentials or general command access in Docker."""
from __future__ import annotations
import argparse
import base64
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import socketserver
import stat
import subprocess
import shutil
import sys
import tempfile
import time
import threading

from recording_library import MEDIA_SUFFIXES, valid_mounted_identity
from offline_transcription import configured_engine, transcribe_file

MAX_REQUEST = 16 * 1024 * 1024
MAX_RESPONSE = 20 * 1024 * 1024
REQUEST_READ_TIMEOUT = 30
BUSY_REPLY_TIMEOUT = .1
PLAYBACK_REPLY_TIMEOUT = 5
PROOF_OPERATIONS = frozenset(('check_fast','check_local','check_metadata','sync','sync_fast','sync_reuse',
                              'sync_metadata','sync_metadata_fast','replicate',
                              'catalog_record','catalog_record_fast','restore'))
BROWSE_SCAN_LIMIT = 10000
BROWSE_SCAN_TIMEOUT = 10
CATALOG_SCAN_LIMIT = 500000
CATALOG_SCAN_TIMEOUT = 120
MAX_STAT_OUTPUT = 64 * 1024
MAX_CATALOG_OUTPUT = 32 * 1024 * 1024
MAX_REMOTE_RANGE = 4 * 1024 * 1024
MAX_RCLONE_COMMANDS = 5
MAX_RECEIPT_BYTES = 2**63-2
SAFE_ID = re.compile(r'[a-zA-Z0-9_-]{1,64}\Z')
SAFE_PART = re.compile(r'[a-zA-Z0-9_.-]{1,180}\Z')
DIGEST = re.compile(r'[0-9a-f]{32}\Z')
# A logical folder identifier inside the encrypted filesystem. It is created
# only when the operator explicitly saves a mounted destination.
VAULT_MARKER = '.streamrec-destination-id'
VAULT_FSTYPES = frozenset(('fuse.fuse-nio-adapter',))
WORKER_PROTOCOL_VERSION = 1
READ_RANGE_FAST_PROTOCOL = 1
CATALOG_RECORD_FAST_PROTOCOL = 1
FAST_METADATA_CACHE_LIMIT = 64
FAST_METADATA_CACHE_TTL = 60
STAGING_SCAN_LIMIT = 256
RESTORE_HEADROOM_BYTES = 64 * 1024 * 1024
STAGE_TOKEN = re.compile(r'[0-9a-f]{32}\.media\Z')
STAGE_WORKSPACE = re.compile(r'\.restore-[a-zA-Z0-9_-]{1,64}\Z')
_WORKER_SOURCES = ('backup_worker.py', 'offline_transcription.py',
                   'recording_library.py', 'transcript_tools.py')


def _source_fingerprint():
    """Identify the fixed worker source set at import, not mutable Git HEAD."""
    root = Path(__file__).resolve().parent
    checksum = hashlib.sha256()
    try:
        for name in _WORKER_SOURCES:
            with (root/name).open('rb') as stream:
                payload = stream.read(1024*1024+1)
            if not 0 < len(payload) <= 1024*1024:
                return None
            checksum.update(name.encode('ascii')+b'\0')
            checksum.update(len(payload).to_bytes(8,'big'))
            checksum.update(payload)
    except OSError:
        return None
    return checksum.hexdigest()


# Do not re-read changed files on each diagnostic request: a running worker
# continues to execute imported code until it is deliberately restarted.
WORKER_SOURCE_FINGERPRINT = _source_fingerprint()
# Public process-instance discriminator, not a credential or an attestation.
# Only returned on an explicit identity request within legacy-safe ping.
WORKER_INSTANCE = os.urandom(16).hex()


class BackupEvidenceError(RuntimeError):
    """Safe fixed diagnostic about an observed failure, never a receipt."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _failure_code(exc):
    if isinstance(exc, BackupEvidenceError):
        return exc.code
    if isinstance(exc, FileNotFoundError):
        return 'object_missing'
    if isinstance(exc, PermissionError):
        return 'permission'
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return 'timeout'
    if isinstance(exc, OSError):
        return 'no_space' if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 'destination_io'
    if isinstance(exc, (ValueError, KeyError, TypeError, RecursionError)):
        return 'invalid_request'
    message=str(exc).lower()
    if 'busy' in message or 'already running' in message or 'has not stopped' in message:
        return 'busy'
    if 'timed out' in message:
        return 'timeout'
    if 'destination filesystem changed' in message or 'destination marker' in message:
        return 'destination_changed'
    if 'destination unavailable' in message:
        return 'destination_io'
    if 'checksum mismatch' in message or 'size differs' in message or 'timestamp changed' in message:
        return 'media_unverified'
    return 'unexpected'

def _strict_json(raw):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result: raise ValueError('Duplicate backup JSON field')
            result[key]=value
        return result
    def finite_float(value):
        number=float(value)
        if not math.isfinite(number):
            raise ValueError('Invalid backup JSON number')
        return number
    return json.loads(raw,object_pairs_hook=unique,parse_constant=finite_float,
                      parse_float=finite_float)


def digest(path, *, expected=None):
    # Local hashing also needs a stable inode and a bounded read. The legacy
    # size/mtime/inode receipt signature alone is not a content identity.
    with pinned_file(path) as (stream,info):
        if expected is not None and file_identity(info)!=expected:
            raise RuntimeError('Recording changed before hashing')
        return bounded_digest(stream,info.st_size,time.monotonic()+7200)


def signature(path):
    s = path.stat()
    return [s.st_size, s.st_mtime_ns, s.st_ino]


def file_identity(info):
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


@contextmanager
def pinned_file(path, size=None, *, limit=None):
    """Do not follow a leaf symlink, read a FIFO, or trust a replaced inode."""
    before=path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_size<=0
            or size is not None and before.st_size!=size
            or limit is not None and before.st_size>limit):
        raise RuntimeError('Invalid backup file')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        opened=os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or file_identity(opened)!=file_identity(before):
            raise RuntimeError('Backup file changed')
        yield stream,before
        if (file_identity(os.fstat(stream.fileno()))!=file_identity(before)
                or file_identity(path.lstat())!=file_identity(before)):
            raise RuntimeError('Backup file changed')


def bounded_digest(stream,size,deadline):
    """Hash at most receipt size + 1, checking time between reads."""
    h=hashlib.md5(usedforsecurity=False)
    remaining=size
    while remaining:
        if time.monotonic()>=deadline:
            raise RuntimeError('Backup verification timed out')
        block=stream.read(min(remaining,1024*1024))
        if time.monotonic()>=deadline:
            raise RuntimeError('Backup verification timed out')
        if not block:
            raise RuntimeError('Backup size mismatch')
        h.update(block);remaining-=len(block)
    if time.monotonic()>=deadline:
        raise RuntimeError('Backup verification timed out')
    if stream.read(1):
        raise RuntimeError('Backup size mismatch')
    if time.monotonic()>=deadline:
        raise RuntimeError('Backup verification timed out')
    return h.hexdigest()


def component(value):
    return re.sub(r'[^a-zA-Z0-9_.-]', '_', str(value or 'unknown'))[:100].strip('.') or 'unknown'


class BackupWorker:
    def __init__(self, root, control, executable='rclone'):
        self.root = Path(root).resolve(); self.control = Path(control).resolve(); self.executable = executable
        limit = os.environ.get('STREAMREC_BACKUP_LIMIT_KIB', '')
        if limit and (not re.fullmatch(r'[1-9][0-9]{0,6}', limit) or int(limit) > 1_000_000):
            raise ValueError('STREAMREC_BACKUP_LIMIT_KIB must be an integer from 1 to 1000000')
        # Host administrator option only. Socket callers do not control rclone
        # flags, and this does not throttle a FUSE mount's independent uploader.
        self.copy_limit = ['--bwlimit', limit + 'K'] if limit else []
        self.playback_cache = {}
        self.playback_generation = 0
        self.fast_metadata_cache = {}
        self.fast_metadata_generation = 0
        self.playback_lock = threading.Lock()
        self.remote_cache = {}
        self.remote_generation = 0
        self.proof_epoch = 0
        self.playback_slots = threading.BoundedSemaphore(2)
        # A cold mounted checksum read (including its preflight stat/open)
        # can block in FUSE. Never let two such reads consume both slots.
        self.mounted_checksum_lane = threading.Lock()
        self.command_lock = threading.Lock()
        self.command_active = 0
        self.unreaped_commands = []
        self.progress_lock = threading.Lock()
        self.transfer_progress = None
        self.transcription_lock = threading.Lock()

    def progress(self):
        with self.progress_lock:
            return dict(self.transfer_progress) if self.transfer_progress else None

    def _reap_commands_locked(self):
        # Popen.poll uses nonblocking waitpid. Do not wait for a kernel-
        # blocked child while holding the lock used by diagnostics.
        remaining=[]
        for proc in self.unreaped_commands:
            try:
                if proc.poll() is None:remaining.append(proc)
            except OSError:
                remaining.append(proc)
        self.unreaped_commands=remaining

    def command_quarantined(self):
        with self.command_lock:
            self._reap_commands_locked()
            return bool(self.unreaped_commands)

    def _admit_command(self):
        with self.command_lock:
            self._reap_commands_locked()
            if self.unreaped_commands:
                raise RuntimeError('Previous backup command has not stopped; retry after it exits')
            if self.command_active>=MAX_RCLONE_COMMANDS:
                raise RuntimeError('Backup command capacity busy; retry')
            self.command_active+=1

    def _finish_command(self, proc, reaped):
        with self.command_lock:
            self.command_active-=1
            if proc is not None and not reaped:
                # SIGKILL delivery is not evidence that a blocked process
                # exited. Retain ownership until poll can actually reap it.
                self.unreaped_commands.append(proc)

    def _stream_command(self, command, timeout, consume, *, progress=False):
        """Read one bounded pipe under a wall-clock deadline; discard the other.

        Callers own their output budgets. No diagnostic output or command
        arguments are returned to clients on error.
        """
        self._admit_command()
        proc=None
        success=False
        reaped=False
        deadline=time.monotonic()+timeout
        try:
            proc=subprocess.Popen(command, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if progress else subprocess.PIPE,
                stderr=subprocess.PIPE if progress else subprocess.DEVNULL,
                start_new_session=True)
            stream=proc.stderr if progress else proc.stdout
            with selectors.DefaultSelector() as selector:
                selector.register(stream,selectors.EVENT_READ)
                while True:
                    remaining=deadline-time.monotonic()
                    if remaining<=0 or not selector.select(remaining):
                        raise RuntimeError('Backup operation timed out')
                    block=os.read(stream.fileno(),65536)
                    if not block:
                        break
                    consume(block)
            returncode=proc.wait(timeout=max(0,deadline-time.monotonic()))
            reaped=True
            if returncode:
                raise RuntimeError('Backup destination unavailable or operation failed')
            success=True
        except subprocess.TimeoutExpired:
            raise RuntimeError('Backup operation timed out') from None
        except OSError:
            raise RuntimeError('Backup destination unavailable or operation failed') from None
        finally:
            try:
                if proc is not None:
                    if not success:
                        try: os.killpg(proc.pid,signal.SIGKILL)
                        except OSError: pass
                        try:
                            proc.wait(timeout=3)
                            reaped=True
                        except (subprocess.TimeoutExpired,OSError): pass
                    stream=proc.stderr if progress else proc.stdout
                    if stream is not None: stream.close()
            finally:
                self._finish_command(proc,reaped)

    def _bounded_output(self, args, *, timeout, limit):
        output=bytearray()
        def consume(block):
            if len(output)+len(block)>limit:
                raise RuntimeError('Backup response exceeds size limit')
            output.extend(block)
        self._stream_command([self.executable,'--retries','1','--low-level-retries','1',
            '--contimeout','10s','--timeout','30s',*args],timeout,consume)
        return bytes(output)

    def _copy(self, args, timeout, file_limit=None):
        """Parse only numeric rclone stats; never expose filenames or credentials."""
        prefix=[]
        if file_limit is not None:
            # A changing remote can exceed the size checked by lsjson. A
            # process file-size limit caps the private restore output even if
            # the provider ignores rclone's transfer budget.
            limiter=shutil.which('prlimit')
            if limiter is None:
                raise RuntimeError('Bounded restore requires prlimit')
            prefix=[limiter,f'--fsize={file_limit}:{file_limit}','--']
        with self.progress_lock:
            self.transfer_progress={'bytes':0,'total_bytes':None,'speed':None,'eta_seconds':None,'updated_at':time.time()}
        pending=bytearray()
        dropping=False
        def read_stats(block):
            nonlocal dropping
            # Never retain an arbitrarily long log line, even without LF.
            lines=block.split(b'\n')
            for index,line in enumerate(lines):
                complete=index<len(lines)-1
                if len(pending)+len(line)>65536:
                    dropping=True
                    pending.clear()
                if not dropping: pending.extend(line)
                if not complete: continue
                try:
                    if dropping: continue
                    stats=_strict_json(pending).get('stats')
                    if not isinstance(stats,dict):continue
                    def numeric(key):
                        v=stats.get(key)
                        return v if type(v) in (int,float) and 0<=v<=2**63-1 else None
                    progress={'bytes':numeric('bytes'),'total_bytes':numeric('totalBytes'),
                              'speed':numeric('speed'),'eta_seconds':numeric('eta'),'updated_at':time.time()}
                    with self.progress_lock:self.transfer_progress=progress
                except (ValueError,TypeError,AttributeError,RecursionError):continue
                finally:
                    pending.clear();dropping=False
        try:
            self._stream_command([*prefix,self.executable,*self.copy_limit,'--retries','1','--low-level-retries','2',
                '--contimeout','10s','--timeout','60s','--stats','1s','--stats-log-level','NOTICE',
                '--transfers','1','--checkers','2','--multi-thread-streams','2','--buffer-size','8Mi',
                '--use-json-log',*args],timeout,read_stats,progress=True)
            return ''
        finally:
            with self.progress_lock:self.transfer_progress=None

    def run(self, *args, timeout=120, file_limit=None):
        if args and args[0]=='copyto':
            return self._copy(args,timeout,file_limit)
        limit=MAX_CATALOG_OUTPUT if args and args[0]=='lsjson' and '--recursive' in args else MAX_STAT_OUTPUT
        return self._bounded_output(args,timeout=timeout,limit=limit).decode('utf-8')

    def remotes(self):
        return [s for s in self.run('listremotes', timeout=15).splitlines() if re.fullmatch(r'[A-Za-z0-9_. -]+:', s)]

    def destination(self, target):
        if not isinstance(target, str) or not target or len(target)>1024 or any(ord(c)<32 for c in target):
            raise ValueError('Choose a valid backup destination')
        if ':' in target and not target.startswith('/'):
            name, folder = target.split(':', 1)
            if name+':' not in self.remotes() or any(p in ('.','..') for p in folder.split('/')) or '\\' in folder:
                raise ValueError('Use a configured rclone remote and a normal folder')
            return name+':'+folder.strip('/')
        p=Path(target)
        if not p.is_absolute(): raise ValueError('Use an absolute host folder path')
        resolved=p.resolve(strict=True)
        if not resolved.is_dir() or p != resolved: raise ValueError('Choose an existing folder without symlinks')
        roots=(Path.home().resolve(),Path('/mnt'),Path('/media'))
        if not any(resolved.is_relative_to(r) and resolved!=r for r in roots):
            raise ValueError('Use an existing folder under your home, /mnt or /media')
        if any(resolved.is_relative_to(r) or r.is_relative_to(resolved) for r in (self.root,self.control)):
            raise ValueError('Backup destination must be separate from recordings and control files')
        return str(resolved)

    def browse_roots(self):
        # Only these host locations, never the container filesystem or /.
        return [("Home", Path.home().resolve()), ("Mounted drives", Path('/mnt')),
                ("Removable drives", Path('/media'))]

    def browse_path(self, value, show_hidden=False):
        if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
            raise ValueError('Invalid folder')
        path = Path(value)
        if not path.is_absolute() or path != path.resolve(strict=True) or not path.is_dir():
            raise ValueError('Folder is unavailable or not a real directory')
        root = next((r for _, r in self.browse_roots() if path.is_relative_to(r)), None)
        if root is None or (not show_hidden and any(part.startswith('.') for part in path.relative_to(root).parts)):
            raise ValueError('Folder is outside the allowed locations')
        if any(path.is_relative_to(r) for r in (self.root, self.control)):
            raise ValueError('Recording and backup-control directories cannot be browsed')
        if not os.access(path, os.R_OK | os.X_OK):
            raise ValueError('Folder is not accessible')
        return path, root

    def browse(self, value=None, show_hidden=False):
        if value is None:
            roots = []
            for label, root in self.browse_roots():
                try:
                    self.browse_path(str(root))
                except (ValueError, OSError):
                    continue
                roots.append({'name': label, 'path': str(root)})
            return {'path': None, 'parent': None, 'selectable': False, 'folders': roots}
        path, root = self.browse_path(value, show_hidden)
        folders = []
        truncated = False
        deadline=time.monotonic()+BROWSE_SCAN_TIMEOUT
        with os.scandir(path) as entries:
            for scanned,entry in enumerate(entries):
                if scanned>=BROWSE_SCAN_LIMIT or time.monotonic()>=deadline:
                    truncated=True
                    break
                if (not show_hidden and entry.name.startswith('.')) or any(ord(c) < 32 for c in entry.name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    child, _ = self.browse_path(entry.path, show_hidden)
                except (ValueError, OSError):
                    continue
                folders.append({'name': entry.name, 'path': str(child)})
        folders.sort(key=lambda d: (d['name'].casefold(), d['name']))
        selectable = False
        try:
            self.destination(str(path))
            selectable = os.access(path, os.W_OK | os.X_OK)
        except (ValueError, OSError):
            pass
        return {'path': str(path), 'parent': str(path.parent) if path != root else None,
                'selectable': selectable, 'folders': folders[:1000], 'truncated': truncated or len(folders) > 1000,
                'free_bytes': shutil.disk_usage(path).free if selectable else None,
                'same_disk': path.stat().st_dev == self.root.stat().st_dev if selectable else None}

    @staticmethod
    def vault_mount_instance(destination, device):
        """Return the current kernel mount ID for a supported Cryptomator mount."""
        path=Path(destination)
        best=None
        with open('/proc/self/mountinfo', encoding='utf-8', errors='surrogateescape') as stream:
            for line in stream:
                left,sep,right=line.partition(' - ')
                fields=left.split(); detail=right.split()
                if not sep or len(fields)<6 or not detail: continue
                mount=Path(re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),fields[4]))
                if path.is_relative_to(mount):
                    # Inspect the deepest enclosing mount, never an outer
                    # Cryptomator mount shadowed by another filesystem.
                    rank=(len(mount.parts),int(fields[0]))
                    if best is None or rank>best[0]:
                        best=(rank,fields[2],detail[0])
        if (best and best[1]==f'{os.major(device)}:{os.minor(device)}'
                and best[2] in VAULT_FSTYPES):
            return best[0][1]
        return None

    def identity(self, destination):
        if not destination.startswith('/'):
            return None
        path=Path(destination)
        st=path.stat()
        raw={'device':st.st_dev,'inode':st.st_ino}
        marker=path/VAULT_MARKER
        try: marker.lstat()
        except FileNotFoundError: return raw
        mount_id=self.vault_mount_instance(destination,st.st_dev)
        if mount_id is None:
            # A file on the unlocked mount's underlying directory cannot
            # authorize it as the vault, even if someone copied the marker.
            return raw
        with pinned_file(marker,65) as (stream,info):
            if info.st_dev!=st.st_dev:
                raise RuntimeError('Backup destination marker is on a different filesystem')
            payload=stream.read(66)
        if not re.fullmatch(rb'[0-9a-f]{64}\n',payload):
            raise RuntimeError('Invalid backup destination marker; original vault required')
        after=path.stat()
        if ((after.st_dev,after.st_ino)!=(st.st_dev,st.st_ino)
                or self.vault_mount_instance(destination,after.st_dev)!=mount_id):
            raise RuntimeError('Destination filesystem changed during validation')
        return {**raw,'mount_id':mount_id,'marker':payload[:-1].decode('ascii')}

    def enroll_vault_destination(self, destination, expected_identity, expected_marker=None):
        """Explicit enrollment, never create or replace an ID during a retry."""
        identity=self.identity(destination)
        if not valid_mounted_identity(expected_identity) or identity!=expected_identity:
            raise RuntimeError('Destination filesystem changed during enrollment')
        if expected_marker is not None:
            if identity.get('marker')!=expected_marker:
                raise RuntimeError('Original backup vault marker is missing or different; unlock the original vault')
            return identity
        if 'marker' in identity:
            return identity
        mount_id=self.vault_mount_instance(destination,identity['device'])
        if mount_id is None:
            if Path(destination).is_relative_to(Path.home()/'.local/share/Cryptomator/mnt'):
                raise RuntimeError('Unlock the Cryptomator vault before saving its destination')
            return identity
        # Exclusive, fixed-name creation relative to a pinned directory.
        # No marker is overwritten, including after an interrupted enrollment.
        fd=os.open(destination,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            st=os.fstat(fd)
            if (st.st_dev,st.st_ino)!=(identity['device'],identity['inode']) or self.vault_mount_instance(destination,st.st_dev)!=mount_id:
                raise RuntimeError('Destination filesystem changed during enrollment')
            token=os.urandom(32).hex()
            marker_fd=os.open(VAULT_MARKER,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
            with os.fdopen(marker_fd,'wb') as stream:
                stream.write((token+'\n').encode('ascii'));stream.flush();os.fsync(stream.fileno())
            # A locked or substituted mount must never receive authorization.
            observed=self.identity(destination)
            if observed!={**identity,'mount_id':mount_id,'marker':token}:
                raise RuntimeError('Destination filesystem changed during enrollment')
            return observed
        finally:
            os.close(fd)

    def checked_destination(self, target, expected=None):
        destination=self.destination(target)
        if expected is not None and self.identity(destination)!=expected:
            raise RuntimeError('Destination filesystem changed; reconnect the original drive or choose the destination again')
        return destination

    def checked_destination_snapshot(self, target, expected=None):
        """Never replace an approved identity with a later mount snapshot."""
        destination=self.checked_destination(target,expected)
        identity=self.identity(destination)
        if expected is not None and identity!=expected:
            raise RuntimeError('Destination filesystem changed; reconnect the original drive or choose the destination again')
        return destination,identity

    def target_file(self, destination, relative):
        if not isinstance(relative,str) or len(relative)>1024:
            raise ValueError('Invalid backup object path')
        parts=relative.split('/')
        if not parts or parts[0]!='StreamRec' or any(not SAFE_PART.fullmatch(p) or p in ('.','..') for p in parts):
            raise ValueError('Invalid backup object path')
        if destination.startswith('/'):
            root=Path(destination); path=root.joinpath(*parts)
            if not path.resolve().is_relative_to(root) or path.resolve()!=path:
                raise ValueError('Backup path contains a symlink')
            return str(path)
        return destination+('' if destination.endswith(':') else '/')+relative

    def source(self, relative):
        if not isinstance(relative,str) or not relative or Path(relative).is_absolute(): raise ValueError('Invalid recording path')
        path=self.root/relative
        if path.resolve()!=path or not path.is_relative_to(self.root) or '..' in Path(relative).parts or Path(relative).parts[0] in ('cookies','avatars') or path.suffix.lower() not in MEDIA_SUFFIXES:
            raise ValueError('Invalid recording path')
        if any(part.startswith('.streamrec-removal-') for part in Path(relative).parts):
            raise ValueError('Removal staging is not a recording source')
        stage=path.parent/('.streamrec-removal-'+hashlib.sha256(os.fsencode(path.name)).hexdigest()[:32])
        try:
            stage.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError('Local removal stage requires reconciliation')
        if not path.is_file() or path.stat().st_size<=0: raise ValueError('Local media missing')
        return path

    def source_snapshot(self, relative):
        path=self.source(relative)
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size<=0:
            raise RuntimeError('Recording changed')
        return path, [info.st_size,info.st_mtime_ns,info.st_ino], file_identity(info)

    def check_source(self, relative, path, expected):
        if self.source(relative)!=path or file_identity(path.lstat())!=expected:
            raise RuntimeError('Recording changed during backup')

    def stat_matches(self, destination, relative, md5, size):
        target=self.target_file(destination,relative)
        try:
            if destination.startswith('/'):
                info=Path(target).lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size!=size:
                    return False
            data=_strict_json(self.run('lsjson','--stat','--hash','--hash-type','MD5','--',target,timeout=90))
            if destination.startswith('/') and (self.target_file(destination,relative)!=target
                    or file_identity(Path(target).lstat())!=file_identity(info)):
                return False
        except (OSError,RuntimeError,ValueError,subprocess.TimeoutExpired,RecursionError):
            return False
        if not isinstance(data,dict) or data.get('IsDir') is not False or type(data.get('Size')) is not int or data['Size']!=size:
            return False
        hashes=data.get('Hashes')
        if not isinstance(hashes,dict):
            return False
        matches=[value for key,value in hashes.items() if key.lower()=='md5']
        return len(matches)==1 and isinstance(matches[0],str) and matches[0].lower()==md5

    def copy_verified(self, path, destination, relative, md5, size):
        def observe():
            try:
                before=self.mounted_object_identity(destination,relative,size)
            except (FileNotFoundError,RuntimeError):
                return False,None
            if not self.stat_matches(destination,relative,md5,size):
                return False,None
            if self.mounted_object_identity(destination,relative,size)!=before:
                raise RuntimeError('Mounted backup changed during verification')
            return True,before
        verified,identity=observe()
        if not verified:
            if destination.startswith('/'):
                # A failed verification is not proof that an object is absent.
                # Do not retry writing to a known existing immutable object.
                try: Path(self.target_file(destination,relative)).lstat()
                except FileNotFoundError: pass
                else: raise BackupEvidenceError('immutable_conflict','Existing immutable backup could not verify; local file retained')
            self.run('copyto','--immutable','--checksum','--',str(path),self.target_file(destination,relative),timeout=7200)
            verified,identity=observe()
            if not verified:
                raise BackupEvidenceError('media_unverified','Destination could not verify size and MD5; local file retained')
        return identity

    def mounted_media_stat(self, destination, relative, size, mtime_ns=None):
        """Stat the decrypted file, never open or hash its video bytes."""
        if not destination.startswith('/'):
            raise ValueError('Quick checks require a mounted folder')
        info=Path(self.target_file(destination,relative)).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size!=size:
            raise RuntimeError('Mounted backup size differs; manual verification required')
        if mtime_ns is not None and info.st_mtime_ns!=mtime_ns:
            raise RuntimeError('Mounted backup timestamp changed; manual verification required')
        return info.st_mtime_ns

    def mounted_object_identity(self, destination, relative, size):
        if not destination.startswith('/'):
            return None
        info=Path(self.target_file(destination,relative)).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size!=size:
            raise RuntimeError('Mounted backup size differs; manual verification required')
        return file_identity(info)

    def copy_mounted_quick(self, path, destination, relative, size, mtime_ns=None):
        # Content-addressed paths are immutable. Never overwrite an existing
        # file or download its video to calculate a destination checksum.
        def observe():
            identity=self.mounted_object_identity(destination,relative,size)
            if mtime_ns is not None and identity[3]!=mtime_ns:
                raise RuntimeError('Mounted backup timestamp changed; manual verification required')
            return identity
        try:
            return observe()
        except FileNotFoundError:
            self.run('copyto','--immutable','--size-only','--ignore-checksum','--',str(path),self.target_file(destination,relative),timeout=7200)
            return self.mounted_object_identity(destination,relative,size)

    @staticmethod
    def metadata_payload(ref, metadata):
        if not isinstance(metadata,dict):
            raise ValueError('Invalid recording metadata')
        payload=json.dumps({'schema':1,'media':ref['media'],'md5':ref['md5'],'bytes':ref['bytes'],'recording':metadata},ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        if len(payload)>MAX_REQUEST:
            raise ValueError('Metadata is too large')
        return payload

    def validate_receipt(self,ref,*,playback=False):
        if not isinstance(ref,dict):
            raise ValueError('Invalid backup receipt')
        for path, md5, size in ((ref['media'],ref['md5'],ref['bytes']),(ref['metadata'],ref['metadata_md5'],ref['metadata_bytes'])):
            if (not isinstance(path,str) or not 0<len(path)<=1024
                    or not isinstance(md5,str) or not DIGEST.fullmatch(md5)
                    or type(size) is not int or not 0<size<=MAX_RECEIPT_BYTES):
                raise ValueError('Invalid backup receipt')
        parts=self.catalog_parts(ref['metadata'])
        media_parts=ref['media'].split('/')
        if (ref['metadata_bytes']>MAX_REQUEST or parts[4]!=ref['md5']
                or parts[5]!='recording-'+ref['metadata_md5']+'.json'
                or media_parts[:-1]!=parts[:-1] or not SAFE_PART.fullmatch(media_parts[-1])
                or media_parts[-1] in ('.','..') or media_parts[-1]==parts[5]
                or re.fullmatch(r'recording-[0-9a-f]{32}\.json',media_parts[-1])
                or playback and Path(media_parts[-1]).suffix.lower() not in MEDIA_SUFFIXES):
            raise ValueError('Invalid content-addressed backup paths')

    def _verify_target(self,ref,target):
        try:
            before=tuple(self.mounted_object_identity(target,ref[path],ref[size]) for path,size in (('media','bytes'),('metadata','metadata_bytes')))
        except (OSError,RuntimeError,ValueError):
            return False
        for path, md5, size in ((ref['media'],ref['md5'],ref['bytes']),(ref['metadata'],ref['metadata_md5'],ref['metadata_bytes'])):
            if not self.stat_matches(target,path,md5,size): return False
        try:
            return before==tuple(self.mounted_object_identity(target,ref[path],ref[size]) for path,size in (('media','bytes'),('metadata','metadata_bytes')))
        except (OSError,RuntimeError,ValueError):
            return False

    def verify(self, ref):
        deadline=time.monotonic()+240
        epoch=self.proof_snapshot()
        verified=False
        try:
            self.validate_receipt(ref)
            target,identity=self.checked_destination_snapshot(ref['destination'],ref.get('destination_identity'))
            verified=(self._verify_target(ref,target) and self.identity(target)==identity
                      and time.monotonic()<deadline and self.proof_snapshot()==epoch)
            return verified
        finally:
            if not verified:
                self.invalidate_playback_proofs()

    def invalidate_playback_proofs(self):
        # An explicit failed proof must revoke both warm cache entries and
        # already admitted readers, including different verification modes.
        # Conservative global invalidation avoids trusting an alias or a
        # changed mount/remote identity that cannot be keyed reliably.
        with self.playback_lock:
            self.playback_cache.clear()
            self.fast_metadata_cache.clear()
            self.remote_cache.clear()
            self.playback_generation+=1
            self.fast_metadata_generation+=1
            self.remote_generation+=1
            self.proof_epoch+=1

    def proof_snapshot(self):
        with self.playback_lock:
            return self.proof_epoch

    def require_proof_epoch(self, epoch):
        if self.proof_snapshot()!=epoch:
            raise RuntimeError('Backup verification invalidated during operation')

    def replicate(self, ref, destination, identity=None):
        """Copy an existing verified backup to another configured destination."""
        self.validate_receipt(ref)
        source,source_identity=self.checked_destination_snapshot(ref['destination'],ref.get('destination_identity'))
        target,target_identity=self.checked_destination_snapshot(destination,identity)
        objects=((ref['media'],ref['md5'],ref['bytes']),(ref['metadata'],ref['metadata_md5'],ref['metadata_bytes']))
        source_objects=tuple(self.mounted_object_identity(source,path,size) for path,_,size in objects)
        verified_objects=[]
        def check_destinations():
            if self.identity(source)!=source_identity or self.identity(target)!=target_identity:
                raise RuntimeError('Destination filesystem changed')
        def check_objects():
            check_destinations()
            if tuple(self.mounted_object_identity(source,path,size) for path,_,size in objects)!=source_objects:
                raise RuntimeError('Source backup changed during replication')
            for path,size,observed in verified_objects:
                if self.mounted_object_identity(target,path,size)!=observed:
                    raise RuntimeError('Secondary backup changed during replication')
            check_destinations()
        if not self._verify_target(ref,source): raise RuntimeError('Source backup failed verification')
        check_objects()
        for path, md5, size in objects:
            # A mounted object may have changed after an earlier checksum
            # observation. Bind each proof to an identity, then retain that
            # identity across the other object's copy and verification.
            try: observed=self.mounted_object_identity(target,path,size)
            except FileNotFoundError: observed=None
            if target.startswith('/') and observed is not None:
                if not self.stat_matches(target,path,md5,size):
                    raise RuntimeError('Existing immutable secondary backup could not verify')
            elif not self.stat_matches(target,path,md5,size):
                check_objects()
                if target.startswith('/'):
                    # A failed check is not proof of absence. In particular,
                    # never retry over a partial object left by an interruption.
                    try: Path(self.target_file(target,path)).lstat()
                    except FileNotFoundError: pass
                    else: raise RuntimeError('Existing immutable secondary backup could not verify')
                self.run('copyto','--immutable','--checksum','--',self.target_file(source,path),self.target_file(target,path),timeout=7200)
                observed=self.mounted_object_identity(target,path,size)
                if not self.stat_matches(target,path,md5,size):
                    raise RuntimeError('Secondary copy verification failed')
            elif target.startswith('/'):
                # The object appeared between the absence observation and
                # stat_matches; do not adopt an identity after verification.
                raise RuntimeError('Secondary backup changed during replication')
            else:
                if not self.stat_matches(target,path,md5,size):
                    raise RuntimeError('Secondary copy verification failed')
            verified_objects.append((path,size,observed))
            check_objects()
        return {'ref':{**ref,'destination':target,'destination_identity':target_identity,'verified_at':time.time(),'verification_method':'checksum','remote_mtime_ns':None}}

    @staticmethod
    def catalog_parts(relative):
        if not isinstance(relative,str): raise ValueError('Invalid metadata path')
        parts=relative.split('/')
        if (len(parts)!=6 or parts[0]!='StreamRec' or not SAFE_ID.fullmatch(parts[3])
            or not DIGEST.fullmatch(parts[4]) or not re.fullmatch(r'recording-[0-9a-f]{32}\.json',parts[5])
            or any(not SAFE_PART.fullmatch(x) or x in ('.','..') for x in parts)):
            raise ValueError('Invalid metadata path')
        return parts

    def catalog(self, destination, identity=None, offset=0):
        if type(offset) is not int or not 0<=offset<=100000: raise ValueError('Invalid catalog offset')
        target,identity=self.checked_destination_snapshot(destination,identity)
        latest={}
        if target.startswith('/'):
            root=Path(target)/'StreamRec'
            if root.is_symlink(): raise ValueError('Unsafe backup folder')
            # glob can materialize entire directories before yielding a row;
            # bound every entry visited, including irrelevant files. Never
            # report a partial scan as a complete catalog/page count.
            scanned=0
            deadline=time.monotonic()+CATALOG_SCAN_TIMEOUT
            def visit(folder,depth):
                nonlocal scanned
                if folder.resolve()!=folder:
                    raise ValueError('Unsafe backup folder')
                with os.scandir(folder) as entries:
                    for entry in entries:
                        scanned+=1
                        if scanned>CATALOG_SCAN_LIMIT or time.monotonic()>=deadline:
                            raise RuntimeError('Catalog scan limit reached; split destination into smaller folders')
                        if not SAFE_PART.fullmatch(entry.name) or entry.name in ('.','..'):
                            continue
                        path=Path(entry.path)
                        if depth<4:
                            if entry.is_dir(follow_symlinks=False):
                                yield from visit(path,depth+1)
                        elif entry.name.startswith('recording-') and entry.name.endswith('.json'):
                            info=entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode) and path.resolve()==path:
                                yield str(path.relative_to(Path(target))),info.st_mtime,info.st_size
            rows=visit(root,0) if root.exists() else ()
        else:
            root=target+('' if target.endswith(':') else '/')+'StreamRec'
            try:
                data=_strict_json(self.run('lsjson','--recursive','--files-only','--include','recording-*.json','--',root,timeout=180))
            except (ValueError,RecursionError):
                raise RuntimeError('Invalid backup catalog response') from None
            if not isinstance(data,list) or any(not isinstance(row,dict) or not isinstance(row.get('Path'),str)
                    or not isinstance(row.get('ModTime',''),str) for row in data):
                raise RuntimeError('Invalid backup catalog response')
            rows=(('StreamRec/'+row['Path'],row.get('ModTime',''),row.get('Size',0)) for row in data)
        for relative,modified,size in rows:
            try: parts=self.catalog_parts(relative)
            except ValueError: continue
            if type(size) is not int or not 0<size<=MAX_REQUEST: continue
            entry={'id':parts[3],'platform':parts[1],'account':parts[2],'metadata':relative,'modified':modified}
            old=latest.get(parts[3])
            if old is None or (modified,relative)>(old['modified'],old['metadata']):
                latest[parts[3]]=entry
            if len(latest)>100000: raise RuntimeError('Catalog too large; split destination into smaller folders')
        ordered=sorted(latest.values(),key=lambda x:x['id'])
        if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during catalog scan')
        return {'entries':ordered[offset:offset+200],'total':len(ordered),'next_offset':offset+200 if offset+200<len(ordered) else None}

    def parse_catalog_record(self, payload, relative, parts, target, identity):
        md5=hashlib.md5(payload,usedforsecurity=False).hexdigest()
        if len(payload)>MAX_REQUEST or parts[5]!='recording-'+md5+'.json':
            raise ValueError('Metadata checksum mismatch')
        try: data=_strict_json(payload)
        except (ValueError,RecursionError): raise ValueError('Invalid recording metadata') from None
        if not isinstance(data,dict) or type(data.get('schema')) is not int or data['schema']!=1 or not isinstance(data.get('recording'),dict):
            raise ValueError('Unsupported metadata schema')
        media=data.get('media')
        if (data.get('md5')!=parts[4] or not isinstance(media,str) or media.rsplit('/',1)[0]!=relative.rsplit('/',1)[0]
            or data['recording'].get('id')!=parts[3] or Path(media).suffix.lower() not in MEDIA_SUFFIXES
            or type(data.get('bytes')) is not int or not 0<data['bytes']<=MAX_RECEIPT_BYTES):
            raise ValueError('Invalid recording metadata')
        ref={'destination':target,'destination_identity':identity,'media':media,'md5':data['md5'],'bytes':data['bytes'],
             'metadata':relative,'metadata_md5':md5,'metadata_bytes':len(payload)}
        return {'recording':data['recording'],'ref':ref}

    def catalog_record(self, destination, relative, identity=None):
        parts=self.catalog_parts(relative)
        target,identity=self.checked_destination_snapshot(destination,identity)
        obj=self.target_file(target,relative)
        metadata_identity=None
        if target.startswith('/'):
            path=Path(obj)
            with pinned_file(path,limit=MAX_REQUEST) as (stream,info):
                metadata_identity=file_identity(info)
                payload=stream.read(info.st_size+1)
                if len(payload)!=info.st_size:
                    raise RuntimeError('Backup metadata changed during catalog recovery')
        else:
            # Limit the provider response to the largest supported metadata document.
            payload=self._bounded_output(('cat','--count',str(MAX_REQUEST+1),'--',obj),timeout=120,limit=MAX_REQUEST)
        if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during catalog recovery')
        result=self.parse_catalog_record(payload,relative,parts,target,identity)
        ref=result['ref'];ref['verified_at']=time.time()
        if not self.verify(ref): raise RuntimeError('Recovered media or metadata failed checksum verification')
        if self.identity(target)!=identity:
            raise RuntimeError('Destination filesystem changed during catalog recovery')
        if metadata_identity is not None:
            if (Path(self.target_file(target,relative))!=path
                    or file_identity(path.lstat())!=metadata_identity):
                raise RuntimeError('Backup metadata changed during catalog recovery')
        return result

    def catalog_record_fast(self, destination, relative, identity=None):
        """Recover mounted metadata and current media stat, not video integrity."""
        parts=self.catalog_parts(relative)
        if (not isinstance(destination,str) or not destination.startswith('/')
                or not valid_mounted_identity(identity)):
            raise ValueError('Fast catalog recovery requires a mounted destination identity')
        target=self.checked_destination(destination,identity)
        meta=Path(self.target_file(target,relative))

        def check_metadata(info):
            if (self.checked_destination(destination,identity)!=target
                    or Path(self.target_file(target,relative))!=meta
                    or file_identity(meta.lstat())!=file_identity(info)):
                raise RuntimeError('Backup metadata changed during catalog recovery')

        def media_stat(ref):
            path=Path(self.target_file(target,ref['media']))
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size!=ref['bytes'] or info.st_mtime_ns<0:
                raise RuntimeError('Mounted backup size or timestamp invalid; manual verification required')
            return file_identity(info)

        with pinned_file(meta,limit=MAX_REQUEST) as (stream,meta_info):
            check_metadata(meta_info)
            payload=stream.read(meta_info.st_size+1)
            if len(payload)!=meta_info.st_size:
                raise RuntimeError('Backup metadata size changed')
            result=self.parse_catalog_record(payload,relative,parts,target,dict(identity))
            ref=result['ref']
            self.validate_receipt(ref,playback=True)
            before=media_stat(ref)
            check_metadata(meta_info)
        if media_stat(ref)!=before:
            raise RuntimeError('Mounted backup changed during catalog recovery')
        check_metadata(meta_info)
        ref.update(verification_method='size_and_metadata',quick_checked_at=time.time(),remote_mtime_ns=before[3])
        return result

    def remote_read(self, ref, offset, count, epoch=None):
        """Read a bounded remote range after provider MD5/size checks.

        Remote verification is a provider-reported object check, not a
        per-block checksum. Recheck periodically during playback.
        """
        deadline=time.monotonic()+240
        epoch=self.proof_snapshot() if epoch is None else epoch
        if type(offset) is not int or type(count) is not int or offset<0 or not 1<=count<=MAX_REMOTE_RANGE:
            raise ValueError('Invalid playback range')
        self.validate_receipt(ref,playback=True)
        if offset>=ref['bytes']:
            raise ValueError('Invalid media receipt')
        if not isinstance(ref.get('destination'),str) or ref['destination'].startswith('/'):
            raise ValueError('Remote playback requires a configured remote')
        target=self.checked_destination(ref['destination'],ref.get('destination_identity'))
        media=self.target_file(target,ref['media'])
        meta=self.target_file(target,ref['metadata'])
        key=(media,meta,ref['md5'],ref['metadata_md5'],ref['bytes'],ref['metadata_bytes'])
        try:
            with self.playback_lock:
                if epoch!=self.proof_epoch:
                    raise RuntimeError('Remote verification invalidated during preflight')
                generation=self.remote_generation
                checked=self.remote_cache.get(key)
                if checked is not None and time.monotonic()-checked>=60:
                    self.remote_cache.pop(key,None)
                    checked=None
            cached_proof=checked is not None
            if checked is None:
                if not self._verify_target(ref,target):
                    raise RuntimeError('Remote backup failed verification')
                checked=time.monotonic()
            count=min(count,ref['bytes']-offset)
            remaining=deadline-time.monotonic()
            if remaining<=0:
                raise RuntimeError('Backup playback timed out')
            data=self._bounded_output(('cat','--offset',str(offset),'--count',str(count),'--',media),timeout=min(60,remaining),limit=count)
            if time.monotonic()>=deadline:
                raise RuntimeError('Backup playback timed out')
            if len(data)!=count:
                raise RuntimeError('Remote playback range unavailable')
            # Only a complete small object can be checked against the
            # receipt with the bytes already returned. A partial range
            # still has no independent per-block integrity proof.
            if offset==0 and count==ref['bytes'] and hashlib.md5(data,usedforsecurity=False).hexdigest()!=ref['md5']:
                raise RuntimeError('Remote playback checksum mismatch')
            # A provider-reported proof can expire during a slow range. Do
            # not deliver that range on the strength of an expired observation.
            # A refreshed stat still does not prove partial-range integrity.
            if time.monotonic()-checked>=60:
                # Never add a second pair of remote stat calls to a cold
                # request (already up to 180 s verification + 60 s range).
                if not cached_proof:
                    raise RuntimeError('Remote verification expired during playback')
                if not self._verify_target(ref,target):
                    raise RuntimeError('Remote backup failed verification')
                checked=time.monotonic()
            with self.playback_lock:
                if time.monotonic()>=deadline:
                    raise RuntimeError('Backup playback timed out')
                if epoch!=self.proof_epoch or generation!=self.remote_generation:
                    raise RuntimeError('Remote verification invalidated during playback')
                if key not in self.remote_cache and len(self.remote_cache)>=32:self.remote_cache.clear()
                self.remote_cache[key]=max(checked,self.remote_cache.get(key,checked))
            return {'data':base64.b64encode(data).decode('ascii')}
        except BaseException:
            with self.playback_lock:
                self.remote_cache.pop(key,None)
                self.remote_generation+=1
            raise

    def read_range(self, ref, offset, count, *, fast=False):
        if not self.playback_slots.acquire(blocking=False):
            raise RuntimeError('Backup playback busy; retry')
        epoch=self.proof_snapshot()
        try:
            if fast:
                result=self.local_read_fast(ref,offset,count,epoch)
            elif ref['destination'].startswith('/'):
                result=self.local_read(ref,offset,count,epoch)
            else:
                result=self.remote_read(ref,offset,count,epoch)
            self.require_proof_epoch(epoch)
            return result
        except BaseException as exc:
            # Admission refusal is not a failed integrity check. Every other
            # failed read (including preflight) revokes all modes.
            if not (isinstance(exc,RuntimeError) and str(exc)=='Backup playback busy; retry'):
                self.invalidate_playback_proofs()
            raise
        finally:
            self.playback_slots.release()

    def read_range_fast(self, ref, offset, count):
        return self.read_range(ref,offset,count,fast=True)

    def local_read_fast(self, ref, offset, count, epoch=None):
        """Explicit mounted size/timestamp/metadata check, not a video checksum.

        Only the requested media bytes are read. Cache metadata verification
        separately; never reuse the full-media cache or retry a failed quick
        check with a checksum read.
        """
        deadline=time.monotonic()+270
        epoch=self.proof_snapshot() if epoch is None else epoch
        if type(offset) is not int or type(count) is not int or offset<0 or not 1<=count<=512*1024:
            raise ValueError('Invalid playback range')
        self.validate_receipt(ref,playback=True)
        expected=ref.get('destination_identity')
        checked=ref.get('quick_checked_at')
        stamp=ref.get('remote_mtime_ns')
        destination=ref.get('destination')
        if (not isinstance(destination,str) or not destination.startswith('/')
                or not valid_mounted_identity(expected)
                or ref.get('verification_method')!='size_and_metadata'
                or type(stamp) is not int or stamp<0
                or type(checked) not in (int,float) or not 0<checked<=time.time()
                or offset>=ref['bytes']):
            raise ValueError('Fast playback requires a mounted quick-check receipt with destination identity and timestamp')
        target=self.checked_destination(destination,expected)
        media=Path(self.target_file(target,ref['media']))
        meta=Path(self.target_file(target,ref['metadata']))
        count=min(count,ref['bytes']-offset)
        def check_paths(media_info,meta_info):
            if (self.checked_destination(destination,expected)!=target
                    or Path(self.target_file(target,ref['media']))!=media
                    or Path(self.target_file(target,ref['metadata']))!=meta
                    or file_identity(media.lstat())!=file_identity(media_info)
                    or file_identity(meta.lstat())!=file_identity(meta_info)):
                raise RuntimeError('Backup changed during playback')

        with pinned_file(media,ref['bytes']) as (f,media_info), pinned_file(meta,ref['metadata_bytes'],limit=MAX_REQUEST) as (m,meta_info):
            if media_info.st_mtime_ns!=stamp:
                raise RuntimeError('Mounted backup timestamp changed; manual verification required')
            key=(str(meta),ref['metadata_md5'],ref['metadata_bytes'],tuple(sorted(expected.items())),file_identity(meta_info))
            with self.playback_lock:
                if epoch!=self.proof_epoch:
                    raise RuntimeError('Mounted metadata verification invalidated during preflight')
                # Retire an earlier identity for this path, including an old
                # destination mount identity, instead of keeping its proof.
                for old in list(self.fast_metadata_cache):
                    if old[0]==key[0] and old!=key:
                        self.fast_metadata_cache.pop(old)
                        self.fast_metadata_generation += 1
                generation=self.fast_metadata_generation
                verified_at=self.fast_metadata_cache.get(key)
                if verified_at is not None and time.monotonic()-verified_at>=FAST_METADATA_CACHE_TTL:
                    self.fast_metadata_cache.pop(key)
                    verified_at=None
            if verified_at is None:
                if bounded_digest(m,ref['metadata_bytes'],deadline)!=ref['metadata_md5']:
                    raise RuntimeError('Backup metadata checksum mismatch')
                verified_at=time.monotonic()
            check_paths(media_info,meta_info)
            if time.monotonic()>=deadline:
                raise RuntimeError('Backup playback timed out')
            # pread bypasses the buffered file object's read-ahead and never
            # requests bytes outside the explicitly bounded media range.
            data=os.pread(f.fileno(),count,offset)
        check_paths(media_info,meta_info)
        if len(data)!=count:
            raise RuntimeError('Backup changed during playback')
        with self.playback_lock:
            # Cache only after both pinned files, the mount and the range
            # passed all checks. Hits keep the original verification time.
            current=time.monotonic()
            if epoch!=self.proof_epoch or generation!=self.fast_metadata_generation:
                raise RuntimeError('Mounted metadata verification invalidated during playback')
            if current>=deadline:
                raise RuntimeError('Backup playback timed out')
            if current-verified_at>=FAST_METADATA_CACHE_TTL:
                raise RuntimeError('Mounted metadata verification expired during playback; retry')
            if key not in self.fast_metadata_cache and len(self.fast_metadata_cache)>=FAST_METADATA_CACHE_LIMIT:
                self.fast_metadata_cache.pop(min(self.fast_metadata_cache,key=self.fast_metadata_cache.get))
            self.fast_metadata_cache[key]=max(verified_at,self.fast_metadata_cache.get(key,verified_at))
        return {'data':base64.b64encode(data).decode('ascii')}

    def local_read(self, ref, offset, count, epoch=None):
        """Bounded read of a checksum-verified immutable backup on a host mount."""
        epoch=self.proof_snapshot() if epoch is None else epoch
        if type(offset) is not int or type(count) is not int or offset < 0 or not 1 <= count <= 512 * 1024:
            raise ValueError('Invalid playback range')
        self.validate_receipt(ref,playback=True)
        if offset>=ref['bytes']:
            raise ValueError('Invalid media receipt')
        # Admission precedes any mounted filesystem call. A rejected caller
        # must retry rather than wait in another scarce playback slot, or
        # invalidate the proof being established by the admitted request.
        if not self.mounted_checksum_lane.acquire(blocking=False):
            raise RuntimeError('Backup playback busy; retry')
        held=True
        def release_lane():
            nonlocal held
            if held:
                held=False
                self.mounted_checksum_lane.release()
        try:
            return self._local_read(ref,offset,count,release_lane,epoch)
        finally:
            release_lane()

    def _local_read(self, ref, offset, count, release_lane,epoch):
        deadline=time.monotonic()+270
        target,identity = self.checked_destination_snapshot(ref['destination'], ref.get('destination_identity'))
        if not target.startswith('/'):
            raise ValueError('Direct playback requires a mounted folder')
        media = Path(self.target_file(target,ref['media']))
        meta = Path(self.target_file(target,ref['metadata']))
        key=(str(media),str(meta),ref['md5'],ref['metadata_md5'],tuple(sorted(identity.items())))
        def check_paths(before):
            if (self.checked_destination(target,identity)!=target
                    or Path(self.target_file(target,ref['media']))!=media
                    or Path(self.target_file(target,ref['metadata']))!=meta
                    or (file_identity(media.lstat()),file_identity(meta.lstat()))!=before):
                raise RuntimeError('Backup changed during playback')
        try:
            with pinned_file(media,ref['bytes']) as (f,media_info), pinned_file(meta,ref['metadata_bytes']) as (m,meta_info):
                before=(file_identity(media_info),file_identity(meta_info))
                check_paths(before)
                with self.playback_lock:
                    if epoch!=self.proof_epoch:
                        raise RuntimeError('Mounted checksum verification invalidated during preflight')
                    cached=self.playback_cache.get(key)
                    generation=self.playback_generation
                verified_at=None
                if not cached or cached[0]!=before or time.monotonic()-cached[1]>=300:
                    if bounded_digest(f,ref['bytes'],deadline)!=ref['md5'] or bounded_digest(m,ref['metadata_bytes'],deadline)!=ref['metadata_md5']:
                        raise RuntimeError('Backup checksum mismatch')
                    verified_at=time.monotonic()
                check_paths(before)
                if time.monotonic()>=deadline:
                    raise RuntimeError('Backup playback timed out')
                if verified_at is None:
                    # Warm requests have independently pinned and checked
                    # both files. Let another preflight proceed; a cold
                    # request retains the lane until its proof is published.
                    release_lane()
                data=os.pread(f.fileno(),min(count,ref['bytes']-offset),offset)
            check_paths(before)
            if len(data)!=min(count,ref['bytes']-offset):
                raise RuntimeError('Backup changed during playback')
            with self.playback_lock:
                current=time.monotonic()
                if epoch!=self.proof_epoch or generation!=self.playback_generation:
                    raise RuntimeError('Mounted checksum verification invalidated during playback')
                if current>=deadline:
                    raise RuntimeError('Backup playback timed out')
                if current-(verified_at if verified_at is not None else cached[1])>=300:
                    raise RuntimeError('Mounted checksum verification expired during playback; retry')
                if verified_at is not None:
                    if len(self.playback_cache)>=64:self.playback_cache.clear()
                    self.playback_cache[key]=(before,verified_at)
            return {'data':base64.b64encode(data).decode('ascii')}
        except BaseException:
            with self.playback_lock:
                self.playback_cache.pop(key,None)
                self.playback_generation+=1
            raise

    def stage_directory(self, *, create=False):
        stage=self.control/'staging'
        if create:
            stage.mkdir(mode=0o755,exist_ok=True)
        if not stage.exists() and not stage.is_symlink():
            return None
        if stage.resolve()!=stage or not stat.S_ISDIR(stage.lstat().st_mode):
            raise ValueError('Unsafe restore staging directory')
        return stage

    def staging_inventory(self):
        """Bounded, aggregate stat-only inventory. Never infer orphan ownership.

        A token's mtime may be the original media timestamp. A workspace or
        token may be active, abandoned or unrecognized: no cleanup decision
        can be made from these counts alone.
        """
        result = {'state':'unavailable','scanned':0,'truncated':False,
                  'token_files':0,'token_bytes':0,'workspaces':0,
                  'workspace_files':0,'workspace_bytes':0,'unrecognized':0}
        # The worker is a Unix-socket host service. Fail closed on a platform
        # without descriptor-relative, no-follow directory inspection.
        if not hasattr(os,'O_DIRECTORY') or not hasattr(os,'O_NOFOLLOW'):
            return result
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        control_fd = stage_fd = None

        def identity(info):
            return info.st_dev,info.st_ino

        def visit(fd, *, workspace=False):
            with os.scandir(fd) as entries:
                for entry in entries:
                    if result['scanned'] >= STAGING_SCAN_LIMIT:
                        result['truncated'] = True
                        return
                    result['scanned'] += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        result['unrecognized'] += 1
                        continue
                    if workspace:
                        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                            result['workspace_files'] += 1
                            result['workspace_bytes'] += info.st_size
                        else:
                            result['unrecognized'] += 1
                    elif STAGE_TOKEN.fullmatch(entry.name) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        result['token_files'] += 1
                        result['token_bytes'] += info.st_size
                    elif (STAGE_WORKSPACE.fullmatch(entry.name) and stat.S_ISDIR(info.st_mode)
                          and info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode)&0o077):
                        result['workspaces'] += 1
                        if result['scanned'] >= STAGING_SCAN_LIMIT:
                            result['truncated'] = True
                            return
                        child = None
                        try:
                            child = os.open(entry.name,flags,dir_fd=fd)
                            if identity(os.fstat(child)) != identity(info):
                                raise OSError('Workspace changed')
                            visit(child,workspace=True)
                        except OSError:
                            result['unrecognized'] += 1
                            result['truncated'] = True
                        finally:
                            if child is not None:
                                os.close(child)
                        if result['truncated']:
                            return
                    else:
                        result['unrecognized'] += 1

        try:
            control_fd = os.open(self.control,flags)
            try:
                stage_fd = os.open('staging',flags,dir_fd=control_fd)
            except FileNotFoundError:
                if identity(self.control.lstat()) != identity(os.fstat(control_fd)):
                    raise OSError('Control directory changed')
                result['state'] = 'missing'
                return result
            before = os.fstat(stage_fd)
            visit(stage_fd)
            if (identity(os.stat('staging',dir_fd=control_fd,follow_symlinks=False)) != identity(before)
                    or identity(self.control.lstat()) != identity(os.fstat(control_fd))):
                raise OSError('Staging directory changed')
            result['state'] = 'available'
        except (OSError,TypeError,NotImplementedError):
            # A partial snapshot of a replaced directory is not authoritative.
            result.update(state='unavailable',truncated=True,scanned=0,token_files=0,
                          token_bytes=0,workspaces=0,workspace_files=0,workspace_bytes=0,
                          unrecognized=0)
        finally:
            if stage_fd is not None: os.close(stage_fd)
            if control_fd is not None: os.close(control_fd)
        return result

    def restore(self, ref, token):
        deadline=time.monotonic()+7450
        def remaining():
            left=deadline-time.monotonic()
            if left<=0:
                raise RuntimeError('Backup restore timed out')
            return left
        if not isinstance(token,str) or not DIGEST.fullmatch(token):
            raise ValueError('Invalid restore token')
        self.validate_receipt(ref)
        # Fail before touching a potentially unavailable remote when local
        # staging already lacks space. Leave modest headroom for filesystem
        # metadata and unrelated local work; this is not a disk reservation.
        stage=self.stage_directory()
        if stage is not None:
            path=stage/(token+'.media')
            if path.exists() or path.is_symlink():
                raise RuntimeError('Restore already exists')
        if shutil.disk_usage(stage if stage is not None else self.control).free<ref['bytes']+RESTORE_HEADROOM_BYTES:
            raise RuntimeError('Not enough temporary space above restore headroom')
        remaining()
        target,identity=self.checked_destination_snapshot(ref['destination'],ref.get('destination_identity'))
        remaining()
        if not self._verify_target(ref,target) or self.identity(target)!=identity:
            raise RuntimeError('Backup could not be verified')
        remaining()
        stage=self.stage_directory(create=True)
        stage_info=stage.lstat()
        stage.chmod(0o755)
        path=stage/(token+'.media')
        if path.exists() or path.is_symlink():
            raise RuntimeError('Restore already exists')
        if shutil.disk_usage(stage).free<ref['bytes']+RESTORE_HEADROOM_BYTES:
            raise RuntimeError('Not enough temporary space above restore headroom')
        remaining()
        # Never send rclone directly to the published token. On failure,
        # cleanup is confined to this fresh private workspace.
        workspace=tempfile.TemporaryDirectory(prefix='.restore-',dir=stage)
        cleaned=False
        try:
            private=Path(workspace.name)/'download.media'
            self.run('copyto','--immutable','--checksum','--max-transfer',str(ref['bytes']+1)+'B',
                     '--cutoff-mode','HARD','--',self.target_file(target,ref['media']),str(private),
                     timeout=min(7200,remaining()),file_limit=ref['bytes'])
            remaining()
            media_fd=stage_fd=control_fd=None
            try:
                with pinned_file(private,ref['bytes']) as (stream,before):
                    if before.st_nlink!=1 or bounded_digest(stream,ref['bytes'],deadline)!=ref['md5']:
                        raise RuntimeError('Restored file did not match backup checksum')
                    # Keep the verified inode open across the context's final
                    # identity check and all subsequent publication steps.
                    media_fd=os.dup(stream.fileno())
                stage_fd=os.open(stage,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                control_fd=os.open(self.control,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                stage_identity=(stage_info.st_dev,stage_info.st_ino)
                control_info=os.fstat(control_fd)
                control_identity=(control_info.st_dev,control_info.st_ino)

                def check_stage():
                    current=self.stage_directory()
                    if current is None:
                        raise RuntimeError('Restore staging directory changed')
                    info=current.lstat(); opened=os.fstat(stage_fd)
                    parent=self.control.lstat()
                    child=os.stat('staging',dir_fd=control_fd,follow_symlinks=False)
                    if ((info.st_dev,info.st_ino)!=stage_identity
                            or (opened.st_dev,opened.st_ino)!=stage_identity
                            or (child.st_dev,child.st_ino)!=stage_identity
                            or (parent.st_dev,parent.st_ino)!=control_identity):
                        raise RuntimeError('Restore staging directory changed')

                def check_private(expected):
                    info=os.fstat(media_fd)
                    if (info.st_nlink!=1 or file_identity(info)!=expected
                            or file_identity(private.lstat())!=expected):
                        raise RuntimeError('Restored file changed before publication')

                if self.identity(target)!=identity:
                    raise RuntimeError('Destination filesystem changed')
                check_stage()
                check_private(file_identity(before))
                # chmod intentionally changes ctime; apply it to the pinned
                # file, then establish a fresh identity for the link check.
                os.fchmod(media_fd,0o644)
                after=os.fstat(media_fd)
                if file_identity(after)[:4]!=file_identity(before)[:4]:
                    raise RuntimeError('Restored file changed before publication')
                os.fsync(media_fd)
                check_stage()
                check_private(file_identity(after))
                remaining()
                # Link the verified descriptor rather than reopening an
                # untrusted name. linkat refuses an existing public token.
                if sys.platform.startswith('linux'):
                    os.link(f'/proc/self/fd/{media_fd}',path.name,dst_dir_fd=stage_fd,follow_symlinks=True)
                else:
                    os.link(private,path.name,dst_dir_fd=stage_fd,follow_symlinks=False)
                published=os.stat(path.name,dir_fd=stage_fd,follow_symlinks=False)
                if (published.st_nlink!=2 or file_identity(published)[:4]!=file_identity(before)[:4]
                        or file_identity(published)!=file_identity(os.fstat(media_fd))):
                    raise RuntimeError('Restored file changed during publication')
                os.fsync(stage_fd)
                check_stage()
                if file_identity(os.stat(path.name,dir_fd=stage_fd,follow_symlinks=False))!=file_identity(published):
                    raise RuntimeError('Restored file changed during publication')
                # Keep both descriptors pinned through cleanup. The earlier
                # fsync covered a two-link intermediate state, not the final
                # single-link token that the caller can actually consume.
                workspace.cleanup()
                cleaned=True
                check_stage()
                final=os.stat(path.name,dir_fd=stage_fd,follow_symlinks=False)
                if (not stat.S_ISREG(final.st_mode) or final.st_nlink!=1
                        or file_identity(final)[:4]!=file_identity(published)[:4]
                        or file_identity(final)!=file_identity(os.fstat(media_fd))):
                    raise RuntimeError('Restored file changed during workspace cleanup')
                os.fsync(media_fd)
                os.fsync(stage_fd)
                # The staging directory itself may have been newly created.
                # Persist its entry in the existing control directory too.
                os.fsync(control_fd)
                check_stage()
                if (file_identity(os.stat(path.name,dir_fd=stage_fd,follow_symlinks=False))!=file_identity(final)
                        or file_identity(os.fstat(media_fd))!=file_identity(final)):
                    raise RuntimeError('Restored file changed during workspace cleanup')
                remaining()
                # Do not unlink a public name on failure: it may belong to someone else.
            finally:
                if control_fd is not None:os.close(control_fd)
                if stage_fd is not None:os.close(stage_fd)
                if media_fd is not None:os.close(media_fd)
        finally:
            if not cleaned:workspace.cleanup()
        remaining()
        return {'restored':True}

    def execute(self, req):
        # Read-only proof operations may run concurrently with range reads.
        # Failure must revoke cached evidence even if no range itself failed.
        if req.get('op') in PROOF_OPERATIONS:
            epoch=self.proof_snapshot()
            try:
                result=self._execute(req)
                if result.get('verified') is False:
                    self.invalidate_playback_proofs()
                    return result
                self.require_proof_epoch(epoch)
                return result
            except BaseException:
                self.invalidate_playback_proofs()
                raise
        return self._execute(req)

    def _execute(self, req):
        # Do not age-reap token files by mtime: rclone preserves historical
        # timestamps and another request may be consuming a fresh restore.
        # The caller explicitly discards its token when done.
        op=req.get('op')
        if op=='destinations': return {'remotes':self.remotes()}
        if op=='browse': return self.browse(req.get('path'), show_hidden=req.get('show_hidden') is True)
        if op=='ping': return {}
        if op=='transcription_status': return {'configured':bool(configured_engine()),'busy':self.transcription_lock.locked()}
        if op=='transcribe':
            if not self.transcription_lock.acquire(blocking=False): raise RuntimeError('Local transcription already running')
            try: return {'cues':transcribe_file(self.source(req['source']),req.get('language','auto'))}
            except (OSError,subprocess.SubprocessError,KeyError): raise RuntimeError('Local transcription failed') from None
            finally:self.transcription_lock.release()
        if op=='read_range': return self.read_range(req['ref'],req['offset'],req['count'])
        if op=='read_range_fast': return self.read_range_fast(req['ref'],req['offset'],req['count'])
        if op=='validate':
            target=self.destination(req['destination'])
            if target.startswith('/'):
                if not os.access(target,os.W_OK|os.X_OK): raise ValueError('Destination is not writable')
                kind='mounted_folder'
            else:
                # A configured rclone alias/local/union/crypt backend is not
                # independent proof of direct upstream provider durability.
                name=target.split(':',1)[0]+':'
                rows=self.run('listremotes','--long',timeout=15).splitlines()
                backend=next((row[len(name):].strip().split()[0] for row in rows if row.startswith(name+' ') and row[len(name):].strip()),'')
                kind='direct_cloud' if backend in ('drive','onedrive','dropbox','s3','b2','azureblob','google cloud storage','googlecloudstorage') else 'unknown_remote'
            identity=(self.enroll_vault_destination(target,req.get('expected_identity'),req.get('expected_marker'))
                      if target.startswith('/') and req.get('enroll_mount') is True
                      else self.identity(target))
            return {'destination':target,'identity':identity,'kind':kind}
        if op=='verify': return {'verified':self.verify(req['ref']),'checked_at':time.time()}
        if op=='check_fast':
            deadline=time.monotonic()+120
            ref=req['ref']; self.validate_receipt(ref)
            target,identity=self.checked_destination_snapshot(ref['destination'],ref.get('destination_identity'))
            stamp=self.mounted_media_stat(target,ref['media'],ref['bytes'],ref.get('remote_mtime_ns'))
            media_identity=self.mounted_object_identity(target,ref['media'],ref['bytes'])
            if media_identity[3]!=stamp: raise RuntimeError('Mounted backup changed during check')
            # Only read the small JSON sidecar, never the video bytes.
            try:
                metadata_identity=self.mounted_object_identity(target,ref['metadata'],ref['metadata_bytes'])
            except FileNotFoundError:
                raise BackupEvidenceError('object_missing','Backup sidecar not observed; explicit sync can recheck it') from None
            except RuntimeError:
                raise BackupEvidenceError('metadata_invalid','Backup metadata missing or changed; sync required') from None
            if not self.stat_matches(target,ref['metadata'],ref['metadata_md5'],ref['metadata_bytes']):
                raise BackupEvidenceError('metadata_invalid','Backup metadata missing or changed; sync required')
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during check')
            self.mounted_media_stat(target,ref['media'],ref['bytes'],stamp)
            if self.mounted_object_identity(target,ref['media'],ref['bytes'])!=media_identity:
                raise RuntimeError('Mounted backup changed during check')
            if self.mounted_object_identity(target,ref['metadata'],ref['metadata_bytes'])!=metadata_identity:
                raise RuntimeError('Backup metadata changed during check')
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during check')
            if time.monotonic()>=deadline: raise RuntimeError('Backup check timed out')
            return {'ref':{**ref,'verification_method':'size_and_metadata','quick_checked_at':time.time(),'remote_mtime_ns':stamp}}
        if op=='replicate': return self.replicate(req['ref'],req['destination'],req.get('destination_identity'))
        if op=='catalog': return self.catalog(req['destination'],req.get('destination_identity'),req.get('offset',0))
        if op=='catalog_record': return self.catalog_record(req['destination'],req['metadata'],req.get('destination_identity'))
        if op=='catalog_record_fast': return self.catalog_record_fast(req['destination'],req['metadata'],req.get('destination_identity'))
        if op in ('check_metadata','sync_metadata','sync_metadata_fast'):
            ref=req['ref']; self.validate_receipt(ref)
            if not isinstance(req['metadata'],dict) or req['metadata'].get('id')!=ref['media'].split('/')[3]:
                # Preserve the legacy read-only negative contract and the
                # execute() proof invalidation path. Only repair may write.
                if op=='check_metadata':
                    return {'verified':False}
                raise ValueError('Recording metadata does not match backup receipt owner')
            target,identity=self.checked_destination_snapshot(ref['destination'],ref.get('destination_identity')); payload=self.metadata_payload(ref,req['metadata']); md5=hashlib.md5(payload,usedforsecurity=False).hexdigest()
            if op=='check_metadata':
                # Compare the generated sidecar to its receipt, not the
                # remote object. A changed mount still invalidates the check.
                if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during check')
                return {'verified':md5==ref['metadata_md5'] and len(payload)==ref['metadata_bytes']}
            try:
                media_identity=self.mounted_object_identity(target,ref['media'],ref['bytes'])
            except FileNotFoundError:
                if self.identity(target) != identity:
                    raise RuntimeError('Destination filesystem changed during backup') from None
                raise BackupEvidenceError('media_missing', 'Video not found at the saved backup path') from None
            if op=='sync_metadata_fast':
                stamp=self.mounted_media_stat(target,ref['media'],ref['bytes'],ref.get('remote_mtime_ns'))
                if media_identity[3]!=stamp: raise RuntimeError('Mounted backup changed during backup')
                # Check an existing small sidecar; reconstruct a missing one
                # from the saved receipt and recording metadata. Neither case
                # renews verified_at or claims a checksum of the video.
                try: Path(self.target_file(target,ref['metadata'])).lstat()
                except FileNotFoundError: pass
                else:
                    if not self.stat_matches(target,ref['metadata'],ref['metadata_md5'],ref['metadata_bytes']):
                        raise BackupEvidenceError('metadata_invalid','Backup metadata could not be verified; video left untouched')
            elif not self.stat_matches(target,ref['media'],ref['md5'],ref['bytes']):
                raise BackupEvidenceError('media_unverified','Backup media could not be verified')
            relative=ref['media'].rsplit('/',1)[0]+'/recording-'+md5+'.json'
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            if self.mounted_object_identity(target,ref['media'],ref['bytes'])!=media_identity:
                raise RuntimeError('Mounted backup changed during backup')
            with tempfile.NamedTemporaryFile() as f:
                f.write(payload);f.flush();metadata_identity=self.copy_verified(Path(f.name),target,relative,md5,len(payload))
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            if self.mounted_object_identity(target,ref['media'],ref['bytes'])!=media_identity:
                raise RuntimeError('Mounted backup changed during backup')
            if op=='sync_metadata_fast':
                self.mounted_media_stat(target,ref['media'],ref['bytes'],stamp)
                if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
                evidence={'verification_method':'size_and_metadata','quick_checked_at':time.time(),'remote_mtime_ns':stamp}
            else:
                evidence={'verification_method':'checksum','verified_at':time.time(),'remote_mtime_ns':None}
            if self.mounted_object_identity(target,relative,len(payload))!=metadata_identity:
                raise RuntimeError('Backup metadata changed during backup')
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            return {'ref':{**ref,'metadata':relative,'metadata_md5':md5,'metadata_bytes':len(payload),**evidence}}
        if op=='check_local':
            ref=req['ref'];self.validate_receipt(ref)
            source,before,source_identity=self.source_snapshot(req['source']);md5=digest(source,expected=source_identity)
            payload=self.metadata_payload({**ref,'md5':md5,'bytes':before[0]},req['metadata'])
            self.check_source(req['source'],source,source_identity)
            media_verified=before[0]==ref['bytes'] and md5==ref['md5']
            return {'media_verified':media_verified,'verified':media_verified and len(payload)==ref['metadata_bytes'] and hashlib.md5(payload,usedforsecurity=False).hexdigest()==ref['metadata_md5']}
        if op=='restore':
            return self.restore(req['ref'],req['token'])
        if op=='discard_stage':
            token=req['token']
            if not isinstance(token,str) or not DIGEST.fullmatch(token): raise ValueError('Invalid restore token')
            stage=self.stage_directory()
            if stage is not None:
                path=stage/(token+'.media')
                try: info=path.lstat()
                except FileNotFoundError: return {}
                if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
                    raise ValueError('Unsafe staged file')
                path.unlink()
            return {}
        if op in ('sync','sync_reuse','sync_fast'):
            source,before,source_identity=self.source_snapshot(req['source']); prior=req.get('prior') or {}
            if not isinstance(prior,dict): raise ValueError('Invalid prior backup receipt')
            # A prior receipt is not a trustworthy local checksum cache. An
            # in-place edit can preserve size, mtime and inode. Hash locally
            # even in quick mode; no mounted video checksum is requested.
            md5=digest(source,expected=source_identity)
            self.check_source(req['source'],source,source_identity)
            target,identity=self.checked_destination_snapshot(req['destination'],req.get('destination_identity')); meta=req['metadata']; rid=meta['id']
            if not isinstance(rid,str) or not SAFE_ID.fullmatch(rid): raise ValueError('Invalid recording ID')
            base='StreamRec/'+component(meta.get('platform'))+'/'+component(meta.get('account_username') or meta.get('account_display_name'))+'/'+rid+'/'+md5
            name=component(source.name)
            if Path(name).suffix.lower()!=source.suffix.lower():
                name=component(source.stem)[:100-len(source.suffix)]+source.suffix
            media=base+'/'+name
            reused=False
            media_identity=None
            fast=op=='sync_fast'
            if fast and (not target.startswith('/') or not req.get('destination_identity')):
                raise ValueError('Quick sync requires an approved mounted folder')
            if op=='sync_reuse' or (fast and req.get('legacy')):
                legacy=req['legacy']
                if (not target.startswith('/') or not isinstance(legacy,dict)
                        or legacy.get('destination')!=target.rstrip('/')+'/StreamRec' or not legacy.get('identity')):
                    raise ValueError('Invalid legacy nested backup folder')
                old,old_identity=self.checked_destination_snapshot(legacy['destination'],legacy['identity'])
                # An interrupted earlier transfer may have no receipt. Reuse
                # its exact content-addressed media rather than copying it again.
                old_media=Path(self.target_file(old,media))
                try: old_media.lstat()
                except FileNotFoundError: pass
                else:
                    try:
                        media_identity=self.mounted_object_identity(old,media,before[0])
                    except RuntimeError:
                        if fast: raise
                        raise RuntimeError('Existing nested media could not be verified; no duplicate media uploaded') from None
                    if fast:
                        self.mounted_media_stat(old,media,before[0])
                    elif not self.stat_matches(old,media,md5,before[0]):
                        raise RuntimeError('Existing nested media could not be verified; no duplicate media uploaded')
                    if self.identity(old)!=old_identity: raise RuntimeError('Destination filesystem changed during backup')
                    if self.mounted_object_identity(old,media,before[0])!=media_identity:
                        raise RuntimeError('Mounted backup changed during backup')
                    target=old; identity=old_identity; reused=True
            # Immutable, content-addressed media and independently versioned metadata.
            payload=self.metadata_payload({'media':media,'md5':md5,'bytes':before[0]},meta)
            meta_md5=hashlib.md5(payload,usedforsecurity=False).hexdigest(); metadata=base+'/recording-'+meta_md5+'.json'
            self.check_source(req['source'],source,source_identity)
            if fast:
                # If this is the same logical object as a prior receipt, a
                # retry must not silently adopt a changed timestamp. This also
                # applies after a remount. A missing object may still be copied
                # from local media, and older receipts may lack a timestamp.
                expected_stamp=prior.get('remote_mtime_ns') if (
                    prior.get('destination')==target and prior.get('media')==media
                    and prior.get('md5')==md5 and prior.get('bytes')==before[0]) else None
                observed=self.copy_mounted_quick(source,target,media,before[0],expected_stamp)
                if reused and observed!=media_identity:
                    raise RuntimeError('Mounted backup changed during backup')
                media_identity=observed
                stamp=media_identity[3]
            elif not reused:
                media_identity=self.copy_verified(source,target,media,md5,before[0])
            if self.mounted_object_identity(target,media,before[0])!=media_identity:
                raise RuntimeError('Mounted backup changed during backup')
            if fast and media_identity[3]!=stamp: raise RuntimeError('Mounted backup changed during backup')
            self.check_source(req['source'],source,source_identity)
            with tempfile.NamedTemporaryFile() as f:
                f.write(payload);f.flush();metadata_identity=self.copy_verified(Path(f.name),target,metadata,meta_md5,len(payload))
            self.check_source(req['source'],source,source_identity)
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            if self.mounted_object_identity(target,media,before[0])!=media_identity:
                raise RuntimeError('Mounted backup changed during backup')
            if fast:
                self.mounted_media_stat(target,media,before[0],stamp)
                if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
                evidence={'verification_method':'size_and_metadata','quick_checked_at':time.time(),'remote_mtime_ns':stamp}
            else:
                evidence={'verification_method':'checksum','verified_at':time.time()}
            self.check_source(req['source'],source,source_identity)
            if self.mounted_object_identity(target,metadata,len(payload))!=metadata_identity:
                raise RuntimeError('Backup metadata changed during backup')
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            return {'ref':{'destination':target,'destination_identity':identity,'media':media,'metadata':metadata,'md5':md5,'bytes':before[0],'metadata_md5':meta_md5,'metadata_bytes':len(payload),'signature':before,**evidence},'signature':before}
        raise ValueError('Unsupported backup operation')


class BoundedBackupServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    # Bound concurrent host requests. Read-only browsing/ping do not wait for
    # a long rclone transfer; remote writes and local staging mutations
    # each stay serialized, without coupling unrelated staging cleanup to
    # an unavailable remote.
    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(8)
        # Reserve three connections for diagnostics and explicit staging
        # cleanup. A stalled
        # kernel filesystem call cannot be cancelled by a socket deadline.
        self.work_slots = threading.BoundedSemaphore(5)
        self.work_activity_lock = threading.Lock()
        self.work_active = 0
        self.inventory_lock = threading.Lock()
        self.discovery_lock = threading.Lock()
        self.transfer_lock = threading.Lock()
        self.staging_lock = threading.Lock()
        self.catalog_lock = threading.Lock()
        # Keep admission through the range response, not just its I/O. Slow
        # readers must not fill the ordinary work pool with buffered media.
        self.playback_reply_slots = threading.BoundedSemaphore(2)
        self.playback_activity_lock = threading.Lock()
        self.playback_active = 0
        super().__init__(*args, **kwargs)

    def transfer_busy(self):
        # Preserve the legacy diagnostic meaning: staging mutations are
        # busy even when isolated from the remote transfer lock.
        return self.transfer_lock.locked() or self.staging_lock.locked() or self.worker.command_quarantined()

    def worker_status(self):
        # At most one status request may enter a potentially blocked staging
        # scan. Other callers still get current in-memory activity state.
        if self.inventory_lock.acquire(blocking=False):
            try: inventory = self.worker.staging_inventory()
            finally: self.inventory_lock.release()
        else:
            inventory={'state':'unavailable','scanned':0,'truncated':True,
                       'token_files':0,'token_bytes':0,'workspaces':0,
                       'workspace_files':0,'workspace_bytes':0,'unrecognized':0}
        with self.playback_activity_lock:
            playback = self.playback_active > 0
        with self.work_activity_lock:
            active_work = self.work_active
        return {'protocol_version':WORKER_PROTOCOL_VERSION,
                'source_fingerprint':WORKER_SOURCE_FINGERPRINT,
                'active_work_requests':active_work,
                'busy':{'transfer':self.transfer_busy(),
                        'transcription':self.worker.transcription_lock.locked(),
                        'playback':playback},
                'staging':inventory}

    def admit_work(self):
        with self.work_activity_lock:
            if not self.work_slots.acquire(blocking=False):
                raise RuntimeError('Backup worker busy; retry after current operation')
            self.work_active += 1

    def release_work(self):
        with self.work_activity_lock:
            self.work_active -= 1
            self.work_slots.release()

    def admit_playback(self):
        if not self.playback_reply_slots.acquire(blocking=False):
            raise RuntimeError('Backup playback busy; retry')
        with self.playback_activity_lock:
            self.playback_active += 1

    def release_playback(self):
        with self.playback_activity_lock:
            self.playback_active -= 1
        self.playback_reply_slots.release()

    def read_range(self, req):
        if req.get('op')=='read_range_fast':
            return self.worker.read_range_fast(req['ref'],req['offset'],req['count'])
        return self.worker.read_range(req['ref'],req['offset'],req['count'])

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                # This runs in the accept loop, not a bounded worker thread.
                request.settimeout(BUSY_REPLY_TIMEOUT)
                request.sendall(b'{"ok":false,"error":"Backup worker busy","error_code":"busy"}\n')
            except OSError: pass
            finally: self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try: super().process_request_thread(request, client_address)
        finally: self.slots.release()


class Handler(socketserver.StreamRequestHandler):
    def read_request(self):
        # A socket timeout is per recv, not per request. A drip-fed frame
        # must not occupy one of the limited worker slots indefinitely.
        deadline=time.monotonic()+REQUEST_READ_TIMEOUT
        data=bytearray()
        while len(data)<=MAX_REQUEST:
            remaining=deadline-time.monotonic()
            if remaining<=0:
                raise RuntimeError('Backup request timed out')
            self.connection.settimeout(remaining)
            block=self.connection.recv(min(65536,MAX_REQUEST+1-len(data)))
            if time.monotonic()>=deadline:
                raise RuntimeError('Backup request timed out')
            if not block:
                # EOF is not a frame delimiter. A timed-out or cancelled
                # client may have sent valid JSON but not committed its LF.
                raise ValueError('Incomplete backup request')
            end=block.find(b'\n')
            if end>=0:
                data.extend(block[:end+1])
                if len(data)>MAX_REQUEST: raise ValueError('Backup request too large')
                if block[end+1:]: raise ValueError('Unexpected data after backup request')
                return _strict_json(data)
            data.extend(block)
        raise ValueError('Backup request too large')

    def handle(self):
        self.work_admitted=False
        self.staging_admitted=False
        self.playback_admitted=False
        try:
            self.handle_request()
        finally:
            if self.playback_admitted:
                self.server.release_playback()
            if self.staging_admitted:
                self.server.staging_lock.release()
            if self.work_admitted:
                self.server.release_work()

    def handle_request(self):
        self.connection.settimeout(REQUEST_READ_TIMEOUT)
        proof_epoch=None
        try:
            req=self.read_request()
            if not isinstance(req,dict): raise ValueError('Invalid backup request')
            if req.get('op') in PROOF_OPERATIONS or req.get('op') in ('verify','read_range','read_range_fast'):
                proof_epoch=self.server.worker.proof_snapshot()
            if req.get('op') not in ('ping','worker_status','discard_stage'):
                self.server.admit_work()
                self.work_admitted=True
            if req.get('op')=='ping':
                # Legacy ping bypasses execute too. Advertise capability here
                # so callers never probe unsupported operations on an older
                # worker whose execute path implicitly reaps staged files.
                result={'busy':self.server.transfer_busy(),'transfer':self.server.worker.progress(),
                        'worker_status_protocol':WORKER_PROTOCOL_VERSION,
                        'read_range_fast_protocol':READ_RANGE_FAST_PROTOCOL,
                        'catalog_record_fast_protocol':CATALOG_RECORD_FAST_PROTOCOL}
                if req.get('identity') is True:
                    result['worker_identity']={'schema':1,'instance':WORKER_INSTANCE,
                                               'source_fingerprint':WORKER_SOURCE_FINGERPRINT}
            elif req.get('op')=='worker_status':
                result=self.server.worker_status()
            elif req.get('op') in ('browse','destinations'):
                if not self.server.discovery_lock.acquire(blocking=False):
                    raise RuntimeError('Backup destination discovery is already running')
                try:
                    if req.get('op')=='browse':
                        result=self.server.worker.browse(req.get('path'),show_hidden=req.get('show_hidden') is True)
                    else:
                        result={'remotes':self.server.worker.remotes()}
                finally: self.server.discovery_lock.release()
            elif req.get('op')=='catalog':
                # A remote or FUSE directory scan can outlast its client.
                # The listing does not write any objects or restore staging.
                if not self.server.catalog_lock.acquire(blocking=False):
                    raise RuntimeError('Backup catalog scan is already running')
                try:
                    result=self.server.worker.execute(req)
                finally:
                    self.server.catalog_lock.release()
            elif req.get('op') in ('transcription_status','transcribe'):
                result=self.server.worker.execute(req)
            elif req.get('op') in ('read_range','read_range_fast'):
                self.server.admit_playback()
                self.playback_admitted=True
                result=self.server.read_range(req)
            elif req.get('op')=='discard_stage':
                # Only the existing explicit token cleanup is allowed here.
                # Keep one reserved slot available even when the remote
                # transfer is stuck. Never race an active restore.
                if not self.server.staging_lock.acquire(blocking=False):
                    raise RuntimeError('Restore staging is busy; retry after current operation')
                self.staging_admitted=True
                result=self.server.worker.execute(req)
            else:
                if not self.server.transfer_lock.acquire(blocking=False):
                    raise RuntimeError('Backup transfer already running; retry after current file')
                try:
                    if req.get('op')=='restore':
                        if not self.server.staging_lock.acquire(blocking=False):
                            raise RuntimeError('Restore staging is busy; retry after current operation')
                        self.staging_admitted=True
                    result=self.server.worker.execute(req)
                finally: self.server.transfer_lock.release()
            if req.get('proof_identity') is True:
                if req.get('op')=='ping':
                    proof_epoch=self.server.worker.proof_snapshot()
                    result['proof_identity']={'schema':1,'instance':WORKER_INSTANCE,'epoch':proof_epoch}
                elif proof_epoch is not None and result.get('verified') is not False:
                    result['proof_identity']={'schema':1,'instance':WORKER_INSTANCE,'epoch':proof_epoch}
            response={'ok':True,**result}
        except (ValueError,KeyError,TypeError,RuntimeError,OSError,subprocess.TimeoutExpired,RecursionError) as exc:
            # Do not return OSError details: they can contain host paths.
            response={'ok':False,'error':str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Backup operation failed',
                      'error_code':_failure_code(exc)}
        try:
            # Catalog metadata is bounded UTF-8 on disk. ASCII escaping can
            # expand it beyond the bridge's frame limit despite valid input.
            try:
                payload=json.dumps(response,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()+b'\n'
                if len(payload)>MAX_RESPONSE: raise ValueError('Response too large')
            except (ValueError,TypeError,RecursionError):
                payload=b'{"ok":false,"error":"Backup response invalid or too large"}\n'
            # Recheck after serialization, not just inside the range/hash
            # operation. Never hold the proof lock across a socket write.
            if (proof_epoch is not None and response.get('ok') is True
                    and response.get('verified') is not False
                    and self.server.worker.proof_snapshot()!=proof_epoch):
                payload=b'{"ok":false,"error":"Backup verification invalidated before reply"}\n'
            # Only the completed response gets this shorter deadline. The
            # worker's verification/read budgets remain unchanged.
            self.connection.settimeout(PLAYBACK_REPLY_TIMEOUT if self.playback_admitted else 30)
            self.connection.sendall(payload)
        except OSError:pass


def main():
    p=argparse.ArgumentParser();p.add_argument('--recordings',required=True);p.add_argument('--control',required=True);a=p.parse_args()
    control=Path(a.control).resolve();socket=control/'worker.sock'
    if socket.exists(): socket.unlink()
    with BoundedBackupServer(str(socket),Handler) as server:
        server.worker=BackupWorker(a.recordings,control)
        os.chmod(socket,0o666) # access restricted by control directory ACL
        server.serve_forever()

if __name__=='__main__':main()
