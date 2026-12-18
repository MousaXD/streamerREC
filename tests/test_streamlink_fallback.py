import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main

URL = 'https://www.tiktok.com/@fixture/live'


class StreamlinkFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_primary_failure_uses_secondary(self):
        proc = AsyncMock(); proc.returncode = 1
        proc.communicate.return_value = (b'null', b'ERROR: The channel is not currently live')
        secondary = {'is_live': True, 'viewer_count': None, 'capture_engine': 'streamlink', 'live_check_status': 'live', 'observed_at': 123}
        with patch('main.asyncio.create_subprocess_exec', AsyncMock(return_value=proc)), patch('main._probe_tiktok_streamlink', AsyncMock(return_value=secondary)) as fallback:
            r = await main.probe_live(URL)
            self.assertEqual(r, secondary)
            fallback.assert_awaited_once()
            r = await main.probe_live(URL, allow_fallback=False)
            self.assertEqual(r['live_check_status'], 'unknown')
            self.assertEqual(fallback.await_count, 1)

    async def test_good_primary_not_replaced(self):
        for info in ({'is_live': True, 'concurrent_view_count': 41}, {'is_live': False}):
            proc = AsyncMock(); proc.returncode = 0; proc.communicate.return_value = (json.dumps(info).encode(), b'')
            with patch('main.asyncio.create_subprocess_exec', AsyncMock(return_value=proc)), patch('main._probe_tiktok_streamlink', AsyncMock()) as fallback:
                r = await main.probe_live(URL)
                self.assertEqual(r['is_live'], info['is_live'])
                fallback.assert_not_awaited()

    async def test_plugin_result_must_contain_video_and_never_leak_signed_url(self):
        proc=AsyncMock();proc.returncode=0
        for streams,expected in [({'h264_ao':{},'best':{}},False),({'h264_hd':{'type':'http','url':'https://cdn.example/live?private=SECRET'},'best':{}},True)]:
            proc.communicate.return_value=(json.dumps({'plugin':'tiktok','streams':streams,'metadata':{'title':'Public fixture'}}).encode(),b'')
            with patch('main.asyncio.create_subprocess_exec',AsyncMock(return_value=proc)) as execute,patch.object(main,'HARDENED',True),patch.object(main,'EGRESS_PROXY','http://egress:3128'):
                r=await main._probe_tiktok_streamlink(URL,'http://untrusted.example','/tmp/private/cookies.txt')
                self.assertEqual(bool(r),expected)
                self.assertIn('probe',execute.call_args.args)
                self.assertTrue(execute.call_args.args[1].endswith('tiktok_capture.py'))
                self.assertIn('http://egress:3128',execute.call_args.args)
                self.assertIn('/tmp/private/cookies.txt',execute.call_args.args)
                if r:
                    self.assertEqual(r['viewer_count'],None)
                    self.assertNotIn('SECRET',str(r))

    async def test_interrupted_streamlink_capture_is_remuxed_and_rechecked(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            recordings_dir = root / 'recordings'
            recordings_dir.mkdir()
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            streamlink = bin_dir / 'streamlink'
            streamlink.write_text(
                '#!/bin/sh\n'
                'while [ "$1" != "--output" ]; do shift; done\n'
                'ffmpeg -hide_banner -loglevel error -f lavfi -i color=black:s=64x64:r=5 '
                '-t 2 -c:v libx264 -threads 1 -f flv "$2" || exit 99\n'
                'exit 1\n'
            )
            streamlink.chmod(0o755)
            channel = {'id': 'channel', 'url': URL, 'platform': 'TikTok', 'display_name': 'Fixture',
                       'recording_id': 'partial', 'capture_engine': 'streamlink',
                       'engine_checked_at': time.time(), 'monitoring': True}
            recording = {'id': 'partial', 'channel_id': 'channel', 'url': URL, 'platform': 'TikTok',
                         'format': 'mp4', 'status': 'starting', 'created_at': time.time(), 'log': []}
            with (patch.object(main, 'channels', {'channel': channel}),
                  patch.object(main, 'recordings', {'partial': recording}),
                  patch.object(main, 'RECORDINGS_DIR', recordings_dir),
                  patch.object(main, 'STATE_FILE', root / 'state.json'),
                  patch.object(main, 'HARDENED', True),
                  patch.object(main, 'EGRESS_PROXY', 'http://egress:3128'),
                  patch.dict(main.settings, {'auto_retry': False, 'minimum_free_gib': 0}),
                  patch.dict(os.environ, {'PATH': str(bin_dir) + ':' + os.environ['PATH']}),
                  patch.object(main, '_monitor_request_recheck') as recheck,
                  patch.object(main, '_save_state')):
                await main._run_recording('partial')
                details = await main.recording_viewers('partial')
            self.assertEqual(recording['status'], 'error')
            self.assertEqual(details['capture_interruption'], 'source')
            self.assertTrue(details['playable'])
            self.assertEqual(Path(recording['filepath']).suffix, '.mp4')
            self.assertAlmostEqual(recording['duration_seconds'], 2, places=1)
            recheck.assert_called_once_with('channel', channel)

    async def test_raw_flv_is_downloadable_with_storage_stop_context(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / 'raw.flv'
            source.write_bytes(b'fixture')
            recording = {'id': 'raw', 'filepath': str(source), 'filename': source.name,
                         'status': 'completed', 'storage_stop': True}
            with (patch.object(main, 'recordings', {'raw': recording}),
                  patch.object(main, 'RECORDINGS_DIR', Path(d))):
                details = await main.recording_viewers('raw')
            self.assertEqual(details['capture_interruption'], 'storage')
            self.assertTrue(details['raw_flv'])
            self.assertTrue(details['local_available'])
            self.assertFalse(details['playable'])

    async def test_real_local_flv_to_mp4_using_selected_fallback(self):
        # A test-only executable writes real media, not network data. The
        # production plugin was also separately tested against a public live.
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); bin_dir=root/'bin';bin_dir.mkdir(); recordings_dir=root/'recordings';recordings_dir.mkdir()
            exe=bin_dir/'streamlink'; exe.write_text('''#!/usr/local/bin/python
import subprocess,sys
args=sys.argv[1:]; assert '--no-config' in args and '--no-plugin-sideloading' in args
assert args[args.index('--http-proxy')+1]=='http://egress:3128'
out=args[args.index('--output')+1]; assert out.endswith('.flv')
raise SystemExit(subprocess.call(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i','color=c=black:s=64x64:r=5','-t','3','-c:v','libx264','-threads','1','-f','flv',out]))
'''.replace('#!/usr/local/bin/python', '#!'+sys.executable, 1));exe.chmod(0o755)
            ch={'id':'testch','url':URL,'platform':'TikTok','display_name':'Fixture','recording_id':'testrec','capture_engine':'yt-dlp','engine_checked_at':time.time(),'monitoring':False}
            rec={'id':'testrec','channel_id':'testch','url':URL,'platform':'TikTok','quality':'best','format':'mp4','status':'starting','created_at':time.time(),'bytes':0,'log':[],'viewer_samples':[]}
            with patch.object(main,'channels',{'testch':ch}),patch.object(main,'recordings',{'testrec':rec}),patch.object(main,'RECORDINGS_DIR',recordings_dir),patch.object(main,'STATE_FILE',root/'state.json'),patch.object(main,'_state_export_current',False),patch.object(main,'HARDENED',True),patch.object(main,'EGRESS_PROXY','http://egress:3128'),patch.dict(main.settings,{'auto_retry':False,'auto_convert_mp4':False,'webhook_url':''}),patch.dict(os.environ,{'PATH':str(bin_dir)+':'+os.environ['PATH']}),patch('main._save_state'),patch('main._probe_tiktok_streamlink',AsyncMock(return_value={'is_live':True,'capture_engine':'streamlink'})) as choose:
                await main._run_recording('testrec')
                self.assertEqual(rec['status'],'completed',rec.get('log'))
                choose.assert_awaited_once()
                self.assertEqual(rec['capture_engine'],'streamlink')
                self.assertTrue(rec['filepath'].endswith('.mp4'))
                self.assertTrue(Path(rec['filepath']).stat().st_size>0)
                self.assertAlmostEqual(rec['duration_seconds'],3,places=1)
                self.assertEqual(rec['media_metadata']['video_codec'],'h264')
                self.assertEqual((rec['media_metadata']['width'],rec['media_metadata']['height']),(64,64))
                self.assertEqual(main._backup_metadata(rec)['media_metadata'],rec['media_metadata'])
                self.assertEqual((await main.recording_viewers('testrec'))['media_metadata'],rec['media_metadata'])
                self.assertTrue(rec['filename'].endswith('_testrec.mp4'))
                self.assertFalse(Path(rec['filepath']).parent.name.startswith('.capture-'))
                self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['testrec']['filepath'],rec['filepath'])
                self.assertEqual(list(recordings_dir.rglob('*.flv')),[])
                self.assertIsNone(ch['recording_id'])

    async def test_remux_preserves_h264_configuration_changes(self):
        def ffmpeg(*args):
            return subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', *args],
                                  check=True, capture_output=True, timeout=20)

        def frames(path):
            result = ffmpeg('-i', str(path), '-an', '-fps_mode', 'passthrough',
                            '-enc_time_base', '1:1000', '-f', 'framemd5', '-')
            self.assertEqual(result.stderr, b'')
            return [line.rsplit(b',', 1)[-1].strip() for line in result.stdout.splitlines()
                    if line and not line.startswith(b'#')]

        with tempfile.TemporaryDirectory() as d:
            workspace = Path(d)
            source = workspace / 'mixed.flv'
            with source.open('xb') as output:
                output.write(b'FLV\x01\x01\x00\x00\x00\x09\x00\x00\x00\x00')
                for offset, width in ((0, 64), (1000, 96)):
                    segment = workspace / f'{width}.flv'
                    ffmpeg('-f', 'lavfi', '-i', f'testsrc2=s={width}x64:r=5', '-t', '1',
                           '-c:v', 'libx264', '-threads', '1', '-bf', '0', str(segment))
                    data = segment.read_bytes()
                    pos = int.from_bytes(data[5:9], 'big') + 4
                    while pos < len(data):
                        header = data[pos:pos + 11]
                        size = int.from_bytes(header[1:4], 'big')
                        payload = data[pos + 11:pos + 11 + size]
                        pos += size + 15
                        if header[0] == 9 and payload[1] in (0, 1):
                            stamp = int.from_bytes(header[4:7], 'big') + offset
                            output.write(header[:4] + stamp.to_bytes(3, 'big') + header[7:])
                            output.write(payload + (size + 11).to_bytes(4, 'big'))
            expected = frames(source)
            self.assertEqual(len(expected), 10)
            identity, _ = main._capture_file_info(source)
            with patch.object(main, '_space_available', return_value=True):
                output, _ = await main._remux_owned_capture(
                    source, identity, workspace, '.mp4', '1',
                    faststart=True, preserve_avc_config=True)
            self.assertEqual(frames(output), expected)
            # Exercise the compatibility path even on modern container builds.
            with patch.object(main, '_space_available', return_value=True), \
                    patch.object(main, 'needs_flv_avc_compatibility', AsyncMock(return_value=True)):
                converted, _ = await main._remux_owned_capture(
                    source, identity, workspace, '.mp4', '1', faststart=True, preserve_avc_config=True)
                self.assertEqual(frames(converted), expected)
                source.write_bytes(source.read_bytes()[:-1])
                self.assertIsNone(await main._remux_owned_capture(
                    source, identity, workspace, '.mp4', '1', preserve_avc_config=True))
                self.assertTrue(source.is_file())
