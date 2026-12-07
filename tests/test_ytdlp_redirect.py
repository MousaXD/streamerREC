"""Exercise the actual pinned Unix zipapp's urllib redirect handler offline."""
import shutil
import subprocess
import sys
import unittest
import zipfile


class YtdlpRedirectTests(unittest.TestCase):
    def test_sensitive_headers_do_not_cross_redirect_origin(self):
        path = shutil.which('yt-dlp')
        if not path or not zipfile.is_zipfile(path):
            self.skipTest('Unix yt-dlp zipapp required (canonical recorder fixture)')
        # Use a fresh interpreter so an installed Python package cannot shadow
        # the executable whose digest canonical inventory verifies. No network.
        probe = r'''
import sys
import urllib.request
sys.path.insert(0, sys.argv[1])
from yt_dlp.networking._urllib import RedirectHandler
handler = RedirectHandler()
for code in (301, 302, 303, 307, 308):
    request = urllib.request.Request('https://example.invalid/start', headers={
        'Authorization': 'fixture-only', 'Proxy-Authorization': 'fixture-only',
        'Cookie': 'fixture-only', 'Accept': 'application/json'})
    for target, same in [('https://example.invalid/next', True),
                         ('https://other.invalid/next', False),
                         ('https://example.invalid:8443/next', False),
                         ('http://example.invalid/next', False)]:
        result = handler.redirect_request(request, None, code, '', {}, target)
        headers = {key.lower(): value for key, value in result.header_items()}
        assert ('authorization' in headers) == same, (code, same, 'authorization')
        assert 'proxy-authorization' not in headers, (code, same, 'proxy-authorization')
        assert 'cookie' not in headers and headers['accept'] == 'application/json'
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', probe, path],
                                capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
