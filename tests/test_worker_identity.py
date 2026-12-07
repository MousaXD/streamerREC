"""Kernel peer/executable evidence against a private disposable worker only."""
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import inspect_worker_identity as identity

ROOT=Path(__file__).resolve().parents[1]


@unittest.skipUnless(hasattr(socket,'SO_PEERCRED') and Path('/proc/self/exe').exists(), 'Linux peer credentials required')
class WorkerIdentityTests(unittest.TestCase):
    def test_real_worker_peer_and_executable_pins(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);media=root/'media';control=root/'control';media.mkdir();control.mkdir()
            config=root/'rclone.conf';config.touch(mode=0o600)
            source=hashlib.sha256()
            for name in ('backup_worker.py','offline_transcription.py','recording_library.py','transcript_tools.py'):
                raw=(ROOT/name).read_bytes();source.update(name.encode()+b'\0'+len(raw).to_bytes(8,'big')+raw)
            executable=hashlib.sha256(Path('/proc/self/exe').read_bytes()).hexdigest()
            env={'PATH':os.defpath,'HOME':folder,'TMPDIR':folder,'RCLONE_CONFIG':str(config),'PYTHONDONTWRITEBYTECODE':'1'}
            proc=subprocess.Popen([sys.executable,str(ROOT/'backup_worker.py'),'--recordings',str(media),'--control',str(control)],
                                  cwd=root,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                sock=control/'worker.sock';deadline=time.monotonic()+5
                while not sock.exists() and time.monotonic()<deadline and proc.poll() is None:time.sleep(.05)
                args={'expected_uid':os.getuid(),'expected_source':source.hexdigest(),'expected_executable':executable}
                result=identity.inspect(sock,**args)
                self.assertEqual(result['pid'],proc.pid)
                self.assertEqual(result['loaded_python_provenance'],'unknown')
                self.assertFalse(result['deployment_authorized'])
                self.assertEqual(identity.inspect(sock,**args),result)
                for key,value in [('expected_uid',os.getuid()+1),('expected_source','0'*64),('expected_executable','0'*64)]:
                    with self.subTest(key=key),self.assertRaises(ValueError):identity.inspect(sock,**{**args,key:value})
                symlink=root/'alias';symlink.symlink_to(sock)
                with self.assertRaises(ValueError):identity.inspect(symlink,**args)
                original=identity.ping;calls=0
                def changed(*a):
                    nonlocal calls
                    p,t,i=original(*a);calls+=1
                    return p,t,({**i,'instance':'0'*32} if calls==2 else i)
                with patch.object(identity,'ping',side_effect=changed),self.assertRaises(ValueError):identity.inspect(sock,**args)
                self.assertEqual(calls,2)
            finally:
                proc.terminate()
                try:proc.wait(timeout=5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=5)
