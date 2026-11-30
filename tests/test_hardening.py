import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main
from network_policy import allowed_host, approved_url


class DestinationPolicyTests(unittest.TestCase):
    def test_allowed_stream_hosts(self):
        for host in ('www.tiktok.com', 'pull-hls-f16-tt01.tiktokcdn.com', 'www.bigo.tv', 'slink.bigovideo.tv'):
            self.assertTrue(allowed_host(host), host)

    def test_public_web_hosts_and_cdns_are_allowed(self):
        for url in ('https://example.com/live', 'https://www.youtube.com/@creator/live', 'https://cdn.new-provider.net/stream.m3u8', 'https://1.1.1.1/', 'https://[2606:4700:4700::1111]/'):
            with self.subTest(url=url):
                self.assertEqual(approved_url(url), url)
        self.assertEqual(main.detect_platform('https://tiktok.com.evil.example/@abc/live'), 'Unknown')
        self.assertEqual(main.detect_platform('https://example.com/tiktok.com'), 'Unknown')
        self.assertEqual(main.detect_platform('https://www.tiktok.com/@abc/live'), 'TikTok')

    def test_private_hosts_and_unsafe_urls_are_denied(self):
        for url in ('https://127.0.0.1/', 'https://169.254.169.254/', 'http://10.0.0.1/', 'http://100.64.0.1/', 'http://172.21.0.1/', 'http://192.168.1.1/', 'http://224.0.0.1/', 'http://[::1]/', 'http://[::ffff:127.0.0.1]/', 'http://[fc00::1]/', 'http://[fe80::1]/', 'http://[2001:db8::1]/', 'http://127.1/', 'http://2130706433/', 'http://0x7f.0.0.1/', 'http://router.lan/', 'http://egress/', 'http://localhost./', 'https://www.tiktok.com:8443/@abc/live', 'https://user:password@www.tiktok.com/@abc/live', 'file:///etc/passwd', 'ftp://example.com/', 'http://example.com/\\bad', 'http://example.com/\nfoo'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                approved_url(url)

    def test_tiktok_profile_normalizes_to_live_only(self):
        self.assertEqual(approved_url('https://www.tiktok.com/@abc'), 'https://www.tiktok.com/@abc/live')
        self.assertEqual(approved_url('https://www.tiktok.com/@abc/live?x=1'), 'https://www.tiktok.com/@abc/live')
        self.assertEqual(approved_url('https://WWW.TIKTOK。COM./@abc'), 'https://www.tiktok.com/@abc/live')
        with self.assertRaises(ValueError):
            approved_url('https://www.tiktok.com/@abc/video/123')
        with self.assertRaises(ValueError):
            approved_url('https://www.tiktok。com/@abc/video/123')

    def test_special_purpose_ip_literals_are_denied(self):
        for host in ('192.0.0.9', '192.88.99.1', '2001:20::1', '3fff::1',
                     '64:ff9b::a00:1', '64:ff9b:1::a00:1', '5f00::1'):
            with self.subTest(host=host):
                self.assertFalse(allowed_host(host))
                authority = f'[{host}]' if ':' in host else host
                with self.assertRaises(ValueError):
                    approved_url(f'https://{authority}/')

    def test_ambiguous_authorities_are_denied(self):
        for url in ('https://[v1.example]/', 'https://example.com../',
                    'https://prefix[2606:4700:4700::1111]/',
                    'https://[2606:4700:4700::1111]suffix/'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                approved_url(url)
        self.assertEqual(approved_url('https://example.com./live'), 'https://example.com./live')
        self.assertEqual(approved_url('https://[2606:4700:4700::1111]:443/'),
                         'https://[2606:4700:4700::1111]:443/')

    def test_hardened_disallows_custom_network_and_cli_options(self):
        with patch.object(main, 'HARDENED', True):
            for field in ('proxy', 'webhook_url', 'extra_args'):
                with self.subTest(field=field), self.assertRaises(main.HTTPException):
                    main._validate_hardened_options({field: 'untrusted'})

    def test_cookie_and_media_paths_cannot_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'recordings'; root.mkdir()
            cookies = root / 'cookies'; cookies.mkdir()
            media = root / 'TikTok' / 'video.mp4'; media.parent.mkdir(); media.touch()
            outside = Path(directory) / 'outside.mp4'; outside.touch()
            escape = root / 'escape.mp4'; escape.symlink_to(outside)
            with patch.object(main, 'RECORDINGS_DIR', root), patch.object(main, 'COOKIES_DIR', cookies):
                self.assertEqual(main._media_path(str(media)), media)
                for path in (str(outside), str(escape), str(root / 'account.json'), str(cookies / 'video.mp4')):
                    with self.assertRaises(ValueError):
                        main._media_path(path)
                for name in ('../account.json', '/etc/passwd', 'not-a-cookie.json'):
                    with self.assertRaises(ValueError):
                        main._cookie_path(name)


class RecorderRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_check_rejects_regular_video(self):
        for data, expected in (({'is_live': False}, False), ({'live_status': 'is_live'}, True)):
            proc = AsyncMock(); proc.returncode = 0; proc.communicate.return_value = (json.dumps(data).encode(), b'')
            with patch.object(main, 'HARDENED', True), patch.object(main, 'EGRESS_PROXY', 'http://egress:3128'), patch('main.asyncio.create_subprocess_exec', AsyncMock(return_value=proc)) as create:
                self.assertEqual(await main.check_is_live('https://www.tiktok.com/@abc/live'), expected)
                self.assertIn('http://egress:3128', create.call_args.args)

    async def test_startup_failure_clears_recording_pointer(self):
        rec = {'id': 'test', 'channel_id': 'channel', 'url': 'https://www.tiktok.com/@abc/live', 'status': 'starting', 'log': []}
        channel = {'recording_id': 'test'}
        with patch.object(main, 'recordings', {'test': rec}), patch.object(main, 'channels', {'channel': channel}), patch('main._run_recording', AsyncMock(side_effect=PermissionError('denied'))), patch('main._save_state'):
            await main.run_recording('test')
            self.assertEqual(rec['status'], 'error')
            self.assertIsNone(channel['recording_id'])
            self.assertIn('denied', rec['log'][0])
