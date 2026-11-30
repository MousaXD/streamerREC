"""Host-only rclone bridge. No credentials or general command access in Docker."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socketserver
import subprocess
import shutil
import tempfile
import time

from recording_library import MEDIA_SUFFIXES

MAX_REQUEST = 16 * 1024 * 1024
SAFE_ID = re.compile(r'[a-zA-Z0-9_-]{1,64}\Z')
SAFE_PART = re.compile(r'[a-zA-Z0-9_.-]{1,180}\Z')
DIGEST = re.compile(r'[0-9a-f]{32}\Z')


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

    def run(self, *args, timeout=120):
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
        return json.dumps({'schema':1,'media':ref['media'],'md5':ref['md5'],'bytes':ref['bytes'],'recording':metadata},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()

    def verify(self, ref):
        target=self.checked_destination(ref['destination'],ref.get('destination_identity'))
        for path, md5, size in ((ref['media'],ref['md5'],ref['bytes']),(ref['metadata'],ref['metadata_md5'],ref['metadata_bytes'])):
            if not isinstance(md5,str) or not DIGEST.fullmatch(md5) or type(size) is not int or size<=0:
                raise ValueError('Invalid backup receipt')
            if not self.stat_matches(target,path,md5,size): return False
        return True

    def execute(self, req):
        stage=self.control/'staging'
        if stage.is_dir():
            for f in stage.iterdir():
                if re.fullmatch(r'[0-9a-f]{32}\.media',f.name) and f.is_file() and not f.is_symlink() and time.time()-f.stat().st_mtime>86400:
                    f.unlink(missing_ok=True)
        op=req.get('op')
        if op=='destinations': return {'remotes':self.remotes()}
        if op=='browse': return self.browse(req.get('path'), show_hidden=req.get('show_hidden') is True)
        if op=='ping': return {}
        if op=='validate':
            target=self.destination(req['destination']); return {'destination':target,'identity':self.identity(target)}
        if op=='verify': return {'verified':self.verify(req['ref']),'checked_at':time.time()}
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
            ref=req['ref']; token=req['token']
            if not isinstance(token,str) or not DIGEST.fullmatch(token): raise ValueError('Invalid restore token')
            if not self.verify(ref): raise RuntimeError('Backup could not be verified')
            stage=self.control/'staging'; stage.mkdir(mode=0o755,exist_ok=True); stage.chmod(0o755)
            path=stage/(token+'.media')
            if path.exists(): raise RuntimeError('Restore already exists')
            if shutil.disk_usage(stage).free<ref['bytes']: raise RuntimeError('Not enough temporary space for restore')
            try:
                self.run('copyto','--immutable','--checksum','--',self.target_file(self.checked_destination(ref['destination'],ref.get('destination_identity')),ref['media']),str(path),timeout=7200)
                if path.stat().st_size!=ref['bytes'] or digest(path)!=ref['md5']: raise RuntimeError('Restored file did not match backup checksum')
                path.chmod(0o644)
                return {'restored':True}
            except BaseException:
                path.unlink(missing_ok=True);raise
        if op=='discard_stage':
            token=req['token']
            if not isinstance(token,str) or not DIGEST.fullmatch(token): raise ValueError('Invalid restore token')
            (self.control/'staging'/(token+'.media')).unlink(missing_ok=True)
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
            media=base+'/'+component(source.name)
            # Immutable, content-addressed media and independently versioned metadata.
            payload=json.dumps({'schema':1,'media':media,'md5':md5,'bytes':before[0],'recording':meta},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
            meta_md5=hashlib.md5(payload,usedforsecurity=False).hexdigest(); metadata=base+'/recording-'+meta_md5+'.json'
            self.copy_verified(source,target,media,md5,before[0])
            if signature(source)!=before: raise RuntimeError('Recording changed during upload')
            with tempfile.NamedTemporaryFile() as f:
                f.write(payload);f.flush();self.copy_verified(Path(f.name),target,metadata,meta_md5,len(payload))
            if signature(source)!=before: raise RuntimeError('Recording changed during backup')
            if self.identity(target)!=identity: raise RuntimeError('Destination filesystem changed during backup')
            return {'ref':{'destination':target,'destination_identity':identity,'media':media,'metadata':metadata,'md5':md5,'bytes':before[0],'metadata_md5':meta_md5,'metadata_bytes':len(payload),'verified_at':time.time(),'signature':before},'signature':before}
        raise ValueError('Unsupported backup operation')


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(30)
        try:
            data=self.rfile.readline(MAX_REQUEST+1)
            if len(data)>MAX_REQUEST: raise ValueError('Backup request too large')
            result=self.server.worker.execute(json.loads(data))
            response={'ok':True,**result}
        except (ValueError,KeyError,TypeError,RuntimeError,OSError,subprocess.TimeoutExpired) as exc:
            response={'ok':False,'error':str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Backup operation failed'}
        try:self.wfile.write(json.dumps(response).encode()+b'\n')
        except OSError:pass


def main():
    p=argparse.ArgumentParser();p.add_argument('--recordings',required=True);p.add_argument('--control',required=True);a=p.parse_args()
    control=Path(a.control).resolve();socket=control/'worker.sock'
    if socket.exists(): socket.unlink()
    with socketserver.UnixStreamServer(str(socket),Handler) as server:
        server.worker=BackupWorker(a.recordings,control)
        os.chmod(socket,0o666) # access restricted by control directory ACL
        server.serve_forever()

if __name__=='__main__':main()
