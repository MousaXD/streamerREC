"""Host-only rclone bridge. No credentials or general command access in Docker."""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socketserver
import stat
import subprocess
import shutil
import tempfile
import time
import threading

from recording_library import MEDIA_SUFFIXES
from offline_transcription import configured_engine, transcribe_file

MAX_REQUEST = 16 * 1024 * 1024
SAFE_ID = re.compile(r'[a-zA-Z0-9_-]{1,64}\Z')
SAFE_PART = re.compile(r'[a-zA-Z0-9_.-]{1,180}\Z')
DIGEST = re.compile(r'[0-9a-f]{32}\Z')
WORKER_PROTOCOL_VERSION = 1
STAGING_SCAN_LIMIT = 256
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


def digest(path):
    h = hashlib.md5(usedforsecurity=False)
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def signature(path):
    s = path.stat()
    return [s.st_size, s.st_mtime_ns, s.st_ino]


def component(value):
    return re.sub(r'[^a-zA-Z0-9_.-]', '_', str(value or 'unknown'))[:100].strip('.') or 'unknown'


class BackupWorker:
    def __init__(self, root, control, executable='rclone'):
        self.root = Path(root).resolve(); self.control = Path(control).resolve(); self.executable = executable
        self.playback_cache = {}
        self.playback_lock = threading.Lock()
        self.remote_cache = {}
        self.remote_slots = threading.BoundedSemaphore(2)
        self.progress_lock = threading.Lock()
        self.transfer_progress = None
        self.transcription_lock = threading.Lock()

    def progress(self):
        with self.progress_lock:
            return dict(self.transfer_progress) if self.transfer_progress else None

    def _copy(self, args, timeout):
        """Parse only numeric rclone stats; never expose filenames or credentials."""
        with self.progress_lock:
            self.transfer_progress={'bytes':0,'total_bytes':None,'speed':None,'eta_seconds':None,'updated_at':time.time()}
        proc=None
        reader=None
        def read_stats():
            for line in iter(lambda:proc.stderr.readline(65536),b''):
                try:
                    stats=json.loads(line).get('stats')
                    if not isinstance(stats,dict):continue
                    def numeric(key):
                        v=stats.get(key)
                        return v if type(v) in (int,float) and math.isfinite(v) and v>=0 else None
                    progress={'bytes':numeric('bytes'),'total_bytes':numeric('totalBytes'),
                              'speed':numeric('speed'),'eta_seconds':numeric('eta'),'updated_at':time.time()}
                    with self.progress_lock:self.transfer_progress=progress
                except (ValueError,TypeError,AttributeError):continue
        try:
            proc=subprocess.Popen([self.executable,'--retries','1','--low-level-retries','2',
                '--contimeout','10s','--timeout','60s','--stats','1s','--stats-log-level','NOTICE',
                '--use-json-log',*args],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            reader=threading.Thread(target=read_stats,daemon=True);reader.start()
            if proc.wait(timeout=timeout):
                raise RuntimeError('Backup destination unavailable or operation failed')
            return ''
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill();proc.wait()
                if reader is not None:reader.join()
                proc.stderr.close()
            with self.progress_lock:self.transfer_progress=None

    def run(self, *args, timeout=120):
        if args and args[0]=='copyto':
            return self._copy(args,timeout)
        result = subprocess.run([self.executable, '--retries', '1', '--low-level-retries', '2', '--contimeout', '10s', '--timeout', '60s', *args],
                                capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode:
            raise RuntimeError('Backup destination unavailable or operation failed')
        return result.stdout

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
        with os.scandir(path) as entries:
            for entry in entries:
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
                'selectable': selectable, 'folders': folders[:1000], 'truncated': len(folders) > 1000,
                'free_bytes': shutil.disk_usage(path).free if selectable else None,
                'same_disk': path.stat().st_dev == self.root.stat().st_dev if selectable else None}

    def identity(self, destination):
        if destination.startswith('/'):
            st=Path(destination).stat()
            return {'device':st.st_dev,'inode':st.st_ino}
        return None

    def checked_destination(self, target, expected=None):
        destination=self.destination(target)
        if expected is not None and self.identity(destination)!=expected:
            raise RuntimeError('Destination filesystem changed; reconnect the original drive or choose the destination again')
        return destination

    def target_file(self, destination, relative):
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
        if not path.is_file() or path.stat().st_size<=0: raise ValueError('Local media missing')
        return path

    def stat_matches(self, destination, relative, md5, size):
        target=self.target_file(destination,relative)
        try:
            data=json.loads(self.run('lsjson','--stat','--hash','--hash-type','MD5','--',target,timeout=90))
        except (RuntimeError,ValueError,subprocess.TimeoutExpired):
            return False
        return not data.get('IsDir') and data.get('Size')==size and str({k.lower():v for k,v in data.get('Hashes',{}).items()}.get('md5','')).lower()==md5

    def copy_verified(self, path, destination, relative, md5, size):
        if not self.stat_matches(destination,relative,md5,size):
            self.run('copyto','--immutable','--checksum','--',str(path),self.target_file(destination,relative),timeout=7200)
        if not self.stat_matches(destination,relative,md5,size):
            raise RuntimeError('Destination could not verify size and MD5; local file retained')

    @staticmethod
    def metadata_payload(ref, metadata):
        if not isinstance(metadata,dict):
            raise ValueError('Invalid recording metadata')
        payload=json.dumps({'schema':1,'media':ref['media'],'md5':ref['md5'],'bytes':ref['bytes'],'recording':metadata},ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        if len(payload)>MAX_REQUEST:
            raise ValueError('Metadata is too large')
        return payload

    def verify(self, ref):
        target=self.checked_destination(ref['destination'],ref.get('destination_identity'))
        for path, md5, size in ((ref['media'],ref['md5'],ref['bytes']),(ref['metadata'],ref['metadata_md5'],ref['metadata_bytes'])):
            if not isinstance(md5,str) or not DIGEST.fullmatch(md5) or type(size) is not int or size<=0:
                raise ValueError('Invalid backup receipt')
            if not self.stat_matches(target,path,md5,size): return False
        return True

    def replicate(self, ref, destination, identity=None):
        """Copy an existing verified backup to another configured destination."""
        source=self.checked_destination(ref['destination'],ref.get('destination_identity'))
        target=self.checked_destination(destination,identity)
        if not self.verify(ref): raise RuntimeError('Source backup failed verification')
        target_identity=self.identity(target)
        for path, md5, size in ((ref['media'],ref['md5'],ref['bytes']),(ref['metadata'],ref['metadata_md5'],ref['metadata_bytes'])):
            if not self.stat_matches(target,path,md5,size):
                self.run('copyto','--immutable','--checksum','--',self.target_file(source,path),self.target_file(target,path),timeout=7200)
            if not self.stat_matches(target,path,md5,size):
                raise RuntimeError('Secondary copy verification failed')
        if self.identity(target)!=target_identity: raise RuntimeError('Destination filesystem changed')
        return {'ref':{**ref,'destination':target,'destination_identity':target_identity,'verified_at':time.time()}}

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
        target=self.checked_destination(destination,identity)
        latest={}
        if target.startswith('/'):
            root=Path(target)/'StreamRec'
            if root.is_symlink(): raise ValueError('Unsafe backup folder')
            rows=((str(p.relative_to(Path(target))),p.stat().st_mtime,p.stat().st_size)
                  for p in root.glob('*/*/*/*/recording-*.json')
                  if not p.is_symlink() and p.resolve()==p and p.is_file())
        else:
            root=target+('' if target.endswith(':') else '/')+'StreamRec'
            data=json.loads(self.run('lsjson','--recursive','--files-only','--include','recording-*.json','--',root,timeout=180))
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
        return {'entries':ordered[offset:offset+200],'total':len(ordered),'next_offset':offset+200 if offset+200<len(ordered) else None}

    def catalog_record(self, destination, relative, identity=None):
        parts=self.catalog_parts(relative)
        target=self.checked_destination(destination,identity)
        obj=self.target_file(target,relative)
        if target.startswith('/'):
            path=Path(obj)
            if path.stat().st_size>MAX_REQUEST: raise ValueError('Metadata is too large')
            with path.open('rb') as stream:
                payload=stream.read(MAX_REQUEST+1)
        else:
            # Limit the provider response to the largest supported metadata document.
            proc=subprocess.run([self.executable,'--retries','1','--low-level-retries','1','--contimeout','10s','--timeout','60s','cat','--count',str(MAX_REQUEST+1),'--',obj],capture_output=True,timeout=120)
            if proc.returncode: raise RuntimeError('Metadata could not be read')
            payload=proc.stdout
        md5=hashlib.md5(payload,usedforsecurity=False).hexdigest()
        if len(payload)>MAX_REQUEST or parts[5]!='recording-'+md5+'.json':
            raise ValueError('Metadata checksum mismatch')
        data=json.loads(payload)
        if not isinstance(data,dict) or data.get('schema')!=1 or not isinstance(data.get('recording'),dict):
            raise ValueError('Unsupported metadata schema')
        media=data.get('media')
        if (data.get('md5')!=parts[4] or not isinstance(media,str) or media.rsplit('/',1)[0]!=relative.rsplit('/',1)[0]
            or data['recording'].get('id')!=parts[3] or Path(media).suffix.lower() not in MEDIA_SUFFIXES
            or type(data.get('bytes')) is not int or data['bytes']<=0):
            raise ValueError('Invalid recording metadata')
        ref={'destination':target,'destination_identity':self.identity(target),'media':media,'md5':data['md5'],'bytes':data['bytes'],
             'metadata':relative,'metadata_md5':md5,'metadata_bytes':len(payload),'verified_at':time.time()}
        if not self.verify(ref): raise RuntimeError('Recovered media or metadata failed checksum verification')
        return {'recording':data['recording'],'ref':ref}

    def remote_read(self, ref, offset, count):
        """Read a bounded remote range after provider MD5/size checks.

        Remote verification is a provider-reported object check, not a
        per-block checksum. Recheck periodically during playback.
        """
        if type(offset) is not int or type(count) is not int or offset<0 or not 1<=count<=4*1024*1024:
            raise ValueError('Invalid playback range')
        if type(ref.get('bytes')) is not int or not 0<=offset<ref['bytes']:
            raise ValueError('Invalid media receipt')
        if not DIGEST.fullmatch(str(ref.get('md5',''))) or not DIGEST.fullmatch(str(ref.get('metadata_md5',''))):
            raise ValueError('Invalid backup checksum')
        parts=self.catalog_parts(ref['metadata'])
        if (parts[4]!=ref['md5'] or parts[5]!='recording-'+ref['metadata_md5']+'.json'
                or ref['media'].rsplit('/',1)[0]!=ref['metadata'].rsplit('/',1)[0]
                or Path(ref['media']).suffix.lower() not in MEDIA_SUFFIXES):
            raise ValueError('Invalid content-addressed backup paths')
        if not self.remote_slots.acquire(blocking=False):
            raise RuntimeError('Remote playback busy; retry')
        try:
            # A configured remote only; no inline rclone connection strings.
            target=self.checked_destination(ref['destination'],ref.get('destination_identity'))
            media=self.target_file(target,ref['media'])
            meta=self.target_file(target,ref['metadata'])
            key=(media,meta,ref['md5'],ref['metadata_md5'],ref['bytes'],ref['metadata_bytes'])
            with self.playback_lock:
                checked=self.remote_cache.get(key,0)
            if time.monotonic()-checked>60 or not checked:
                if not self.verify(ref):
                    with self.playback_lock:self.remote_cache.pop(key,None)
                    raise RuntimeError('Remote backup failed verification')
                with self.playback_lock:
                    if len(self.remote_cache)>=32:self.remote_cache.clear()
                    self.remote_cache[key]=time.monotonic()
            count=min(count,ref['bytes']-offset)
            proc=subprocess.Popen([self.executable,'--retries','1','--low-level-retries','1',
                '--contimeout','10s','--timeout','30s','cat','--offset',str(offset),'--count',str(count),
                '--',media],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
            result=[]
            def bounded_read():
                result.append(proc.stdout.read(count+1))
            reader=threading.Thread(target=bounded_read,daemon=True)
            reader.start()
            try:
                proc.wait(timeout=60)
                reader.join()
                if proc.returncode or not result or len(result[0])!=count:
                    raise RuntimeError('Remote playback range unavailable')
                return {'data':base64.b64encode(result[0]).decode('ascii')}
            except BaseException:
                with self.playback_lock:self.remote_cache.pop(key,None)
                raise
            finally:
                if proc.poll() is None:
                    proc.kill();proc.wait()
                reader.join();proc.stdout.close()
        finally:
            self.remote_slots.release()

    def read_range(self, ref, offset, count):
        if ref['destination'].startswith('/'):
            return self.local_read(ref,offset,count)
        return self.remote_read(ref,offset,count)

    def local_read(self, ref, offset, count):
        """Bounded read of a checksum-verified immutable backup on a host mount."""
        if type(offset) is not int or type(count) is not int or offset < 0 or not 1 <= count <= 512 * 1024:
            raise ValueError('Invalid playback range')
        target = self.checked_destination(ref['destination'], ref.get('destination_identity'))
        if not target.startswith('/'):
            raise ValueError('Direct playback requires a mounted folder')
        if not DIGEST.fullmatch(str(ref.get('md5',''))) or not DIGEST.fullmatch(str(ref.get('metadata_md5',''))):
            raise ValueError('Invalid backup checksum')
        media = Path(self.target_file(target,ref['media']))
        meta = Path(self.target_file(target,ref['metadata']))
        if media.parent != meta.parent or media.parent.name != ref['md5'] or meta.name != 'recording-'+ref['metadata_md5']+'.json':
            raise ValueError('Invalid content-addressed backup paths')
        if media.suffix.lower() not in MEDIA_SUFFIXES or type(ref.get('bytes')) is not int or ref['bytes'] <= 0 or offset >= ref['bytes']:
            raise ValueError('Invalid media receipt')
        key=(str(media),str(meta),ref['md5'],ref['metadata_md5'])
        def snapshot():
            return tuple((x.stat().st_dev,x.stat().st_ino,x.stat().st_size,x.stat().st_mtime_ns,x.stat().st_ctime_ns) for x in (media,meta))
        with self.playback_lock:
            before=snapshot()
            if before[0][2]!=ref['bytes'] or before[1][2]!=ref['metadata_bytes']:
                raise RuntimeError('Backup size mismatch')
            cached=self.playback_cache.get(key)
            if not cached or cached[0]!=before or time.monotonic()-cached[1]>300:
                if digest(media)!=ref['md5'] or digest(meta)!=ref['metadata_md5'] or snapshot()!=before:
                    raise RuntimeError('Backup checksum mismatch')
                if len(self.playback_cache)>=64:self.playback_cache.clear()
                self.playback_cache[key]=(before,time.monotonic())
        with media.open('rb') as f:
            f.seek(offset);data=f.read(min(count,ref['bytes']-offset))
        if snapshot()!=before or len(data)!=min(count,ref['bytes']-offset):
            raise RuntimeError('Backup changed during playback')
        return {'data':base64.b64encode(data).decode('ascii')}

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
        if not isinstance(token,str) or not DIGEST.fullmatch(token):
            raise ValueError('Invalid restore token')
        if not self.verify(ref):
            raise RuntimeError('Backup could not be verified')
        stage=self.stage_directory(create=True)
        stage_info=stage.lstat()
        stage.chmod(0o755)
        path=stage/(token+'.media')
        if path.exists() or path.is_symlink():
            raise RuntimeError('Restore already exists')
        if shutil.disk_usage(stage).free<ref['bytes']:
            raise RuntimeError('Not enough temporary space for restore')
        # Never send rclone directly to the published token. On failure,
        # cleanup is confined to this fresh private workspace.
        with tempfile.TemporaryDirectory(prefix='.restore-',dir=stage) as folder:
            private=Path(folder)/'download.media'
            target=self.checked_destination(ref['destination'],ref.get('destination_identity'))
            self.run('copyto','--immutable','--checksum','--',self.target_file(target,ref['media']),str(private),timeout=7200)
            before=private.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size!=ref['bytes'] or digest(private)!=ref['md5']:
                raise RuntimeError('Restored file did not match backup checksum')
            after=private.lstat()
            if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise RuntimeError('Restored file changed during verification')
            current_stage=self.stage_directory()
            if current_stage is None:
                raise RuntimeError('Restore staging directory changed')
            current_info=current_stage.lstat()
            if (current_info.st_dev,current_info.st_ino)!=(stage_info.st_dev,stage_info.st_ino):
                raise RuntimeError('Restore staging directory changed')
            private.chmod(0o644)
            with private.open('rb') as stream:
                os.fsync(stream.fileno())
            # link is atomic and refuses existing files, including symlinks.
            # Do not unlink a public name on failure: it may belong to someone else.
            os.link(private,path,follow_symlinks=False)
            if os.name!='nt':
                fd=os.open(stage,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
                try:os.fsync(fd)
                finally:os.close(fd)
        return {'restored':True}

    def execute(self, req):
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
            return {'destination':target,'identity':self.identity(target),'kind':kind}
        if op=='verify': return {'verified':self.verify(req['ref']),'checked_at':time.time()}
        if op=='replicate': return self.replicate(req['ref'],req['destination'],req.get('destination_identity'))
        if op=='catalog': return self.catalog(req['destination'],req.get('destination_identity'),req.get('offset',0))
        if op=='catalog_record': return self.catalog_record(req['destination'],req['metadata'],req.get('destination_identity'))
        if op in ('check_metadata','sync_metadata'):
            ref=req['ref']; target=self.checked_destination(ref['destination'],ref.get('destination_identity')); payload=self.metadata_payload(ref,req['metadata']); md5=hashlib.md5(payload,usedforsecurity=False).hexdigest()
            if op=='check_metadata': return {'verified':md5==ref['metadata_md5']}
            if not self.stat_matches(target,ref['media'],ref['md5'],ref['bytes']): raise RuntimeError('Backup media could not be verified')
            relative=ref['media'].rsplit('/',1)[0]+'/recording-'+md5+'.json'
            with tempfile.NamedTemporaryFile() as f:
                f.write(payload);f.flush();self.copy_verified(Path(f.name),target,relative,md5,len(payload))
            return {'ref':{**ref,'metadata':relative,'metadata_md5':md5,'metadata_bytes':len(payload),'verified_at':time.time()}}
        if op=='check_local':
            source=self.source(req['source']);before=signature(source);ref=req['ref'];md5=digest(source)
            payload=self.metadata_payload({**ref,'md5':md5,'bytes':before[0]},req['metadata'])
            return {'verified':signature(source)==before and before[0]==ref['bytes'] and md5==ref['md5'] and hashlib.md5(payload,usedforsecurity=False).hexdigest()==ref['metadata_md5']}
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
        if op=='sync':
            source=self.source(req['source']); before=signature(source); prior=req.get('prior') or {}
            # Only reuse the previous checksum if the file identity is unchanged.
            # Explicit eviction and full check always hash the local bytes afresh.
            md5=prior.get('md5') if prior.get('signature')==before and DIGEST.fullmatch(str(prior.get('md5',''))) else digest(source)
            if signature(source)!=before: raise RuntimeError('Recording changed during hashing')
            target=self.checked_destination(req['destination'],req.get('destination_identity')); identity=self.identity(target); meta=req['metadata']; rid=meta['id']
            if not isinstance(rid,str) or not SAFE_ID.fullmatch(rid): raise ValueError('Invalid recording ID')
            base='StreamRec/'+component(meta.get('platform'))+'/'+component(meta.get('account_username') or meta.get('account_display_name'))+'/'+rid+'/'+md5
            name=component(source.name)
            if Path(name).suffix.lower()!=source.suffix.lower():
                name=component(source.stem)[:100-len(source.suffix)]+source.suffix
            media=base+'/'+name
            # Immutable, content-addressed media and independently versioned metadata.
            payload=self.metadata_payload({'media':media,'md5':md5,'bytes':before[0]},meta)
            meta_md5=hashlib.md5(payload,usedforsecurity=False).hexdigest(); metadata=base+'/recording-'+meta_md5+'.json'
            self.copy_verified(source,target,media,md5,before[0])
            if signature(source)!=before: raise RuntimeError('Recording changed during upload')
            with tempfile.NamedTemporaryFile() as f:
                f.write(payload);f.flush();self.copy_verified(Path(f.name),target,metadata,meta_md5,len(payload))
            if signature(source)!=before: raise RuntimeError('Recording changed during backup')
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            return {'ref':{'destination':target,'destination_identity':identity,'media':media,'metadata':metadata,'md5':md5,'bytes':before[0],'metadata_md5':meta_md5,'metadata_bytes':len(payload),'verified_at':time.time(),'signature':before},'signature':before}
        raise ValueError('Unsupported backup operation')


class BoundedBackupServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    # Bound concurrent host requests. Read-only browsing/ping do not wait for
    # a long rclone transfer; writes and staging cleanup stay serialized.
    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(8)
        self.transfer_lock = threading.Lock()
        self.playback_activity_lock = threading.Lock()
        self.playback_active = 0
        super().__init__(*args, **kwargs)

    def worker_status(self):
        inventory = self.worker.staging_inventory()
        with self.playback_activity_lock:
            playback = self.playback_active > 0
        return {'protocol_version':WORKER_PROTOCOL_VERSION,
                'source_fingerprint':WORKER_SOURCE_FINGERPRINT,
                'busy':{'transfer':self.transfer_lock.locked(),
                        'transcription':self.worker.transcription_lock.locked(),
                        'playback':playback},
                'staging':inventory}

    def read_range(self, req):
        with self.playback_activity_lock:
            self.playback_active += 1
        try:
            return self.worker.read_range(req['ref'],req['offset'],req['count'])
        finally:
            with self.playback_activity_lock:
                self.playback_active -= 1

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try: request.sendall(b'{"ok":false,"error":"Backup worker busy"}\n')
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
    def handle(self):
        self.connection.settimeout(30)
        try:
            data=self.rfile.readline(MAX_REQUEST+1)
            if len(data)>MAX_REQUEST: raise ValueError('Backup request too large')
            req=json.loads(data)
            if not isinstance(req,dict): raise ValueError('Invalid backup request')
            if req.get('op')=='ping':
                # Legacy ping bypasses execute too. Advertise capability here
                # so callers never probe unsupported operations on an older
                # worker whose execute path implicitly reaps staged files.
                result={'busy':self.server.transfer_lock.locked(),'transfer':self.server.worker.progress(),
                        'worker_status_protocol':WORKER_PROTOCOL_VERSION}
            elif req.get('op')=='worker_status':
                result=self.server.worker_status()
            elif req.get('op')=='browse':
                result=self.server.worker.browse(req.get('path'),show_hidden=req.get('show_hidden') is True)
            elif req.get('op')=='destinations':
                result={'remotes':self.server.worker.remotes()}
            elif req.get('op') in ('transcription_status','transcribe'):
                result=self.server.worker.execute(req)
            elif req.get('op')=='read_range':
                result=self.server.read_range(req)
            else:
                if not self.server.transfer_lock.acquire(blocking=False):
                    raise RuntimeError('Backup transfer already running; retry after current file')
                try: result=self.server.worker.execute(req)
                finally: self.server.transfer_lock.release()
            response={'ok':True,**result}
        except (ValueError,KeyError,TypeError,RuntimeError,OSError,subprocess.TimeoutExpired) as exc:
            response={'ok':False,'error':str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Backup operation failed'}
        try:self.wfile.write(json.dumps(response).encode()+b'\n')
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
