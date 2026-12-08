"""Build-time, exact-source HTTP decoding mitigation for curl-cffi 0.17.0.

Upstream's original 0.17.0 wheel contains zstd 1.5.7; the canonical
Linux amd64 build now requires an independently observed zstd 1.6.0
extension. Keep this separate defense-in-depth policy for the shared
high-level HTTP request setup (including yt-dlp's curl-cffi handler),
not raw Curl or other native entry points. Preserve TLS impersonation
and chunked framing.
Refuse compressed responses rather than hand encoded bytes to extractors.
Never run the installer against a live interpreter or production tree.
"""
import base64
import csv
import hashlib
import importlib.metadata
import io
from pathlib import Path
import sys

UPSTREAM_SHA256 = 'd8056ac29831d6f20bd95b6ded0742f5c6996bf6eb4ded91a53bd67d28503737'
PATCHED_SHA256 = '713c47affd7394cdf9ad97cbae1eb9603df60f954fd19abce89f2ddcd9c7cfa4'
POLICY_NAME = 'identity-only-v3'
POLICY_CHECKS = 33
MODULE = 'curl_cffi/requests/utils.py'
ANCHORS = (
    (b'    h.update(headers)\n', b'    h.update(headers)\n'
     b'    # StreamRec: do not request compressed HTTP response bodies.\n'
     b'    h["Accept-Encoding"] = "identity"\n'),
    (b'        for option, setting in curl_options.items():\n            c.setopt(option, setting)\n',
     b'''        for option, setting in curl_options.items():
            # Curl.setopt appends to the native slist. Sanitize before the
            # original call, not by appending a second header list afterward.
            if option == CurlOpt.HTTPBASEHEADER:
                raise ValueError("Raw base-header override conflicts with HTTP identity policy")
            if option in (CurlOpt.HTTPHEADER, CurlOpt.HTTP3_HTTPHEADER,
                          CurlOpt.PROXYHEADER, CurlOpt.WS_HTTPHEADER):
                safe_headers = []
                for raw_header in setting:
                    line = raw_header.encode() if isinstance(raw_header, str) else raw_header
                    if not isinstance(line, bytes) or any(ch in line for ch in (b"\\r", b"\\n", b"\\0")):
                        raise ValueError("Invalid raw HTTP header")
                    name = line.split(b":", 1)[0].split(b";", 1)[0].strip().lower()
                    if name != b"accept-encoding":
                        safe_headers.append(line)
                if option == CurlOpt.WS_HTTPHEADER:
                    # Native WS handshake uses its own list rather than the
                    # ordinary HTTP headers when explicitly overridden.
                    safe_headers.append(b"Accept-Encoding: identity")
                setting = safe_headers
            c.setopt(option, setting)
'''),
    (b'    return req, buffer, header_buffer, q, header_recved, quit_now\n',
     b'''    # StreamRec: after all fingerprint and caller options, disable native
    # content decoding. Reject unsupported transfer codings before body IO.
    # Header callbacks are invoked for each response, including redirects.
    c.setopt(CurlOpt.HTTP_CONTENT_DECODING, 0)
    c.setopt(CurlOpt.ACCEPT_ENCODING, b"identity")
    c.setopt(CurlOpt.TRANSFER_ENCODING, 0)
    c.setopt(CurlOpt.HTTP_TRANSFER_DECODING, 1)
    c.setopt(CurlOpt.HEADER, 0)
    c.setopt(CurlOpt.SUPPRESS_CONNECT_HEADERS, 0)

    def identity_header(line):
        # Reject obsolete folding rather than interpreting an ambiguous coding.
        if line.startswith((b" ", b"\\t")):
            return CURL_WRITEFUNC_ERROR
        name, sep, value = line.partition(b":")
        name = name.strip().lower()
        if sep and name in (b"content-encoding", b"transfer-encoding"):
            coding = value.strip().lower()
            allowed = b"identity" if name == b"content-encoding" else b"chunked"
            if coding != allowed:
                return CURL_WRITEFUNC_ERROR
        return header_buffer.write(line)

    c.setopt(CurlOpt.HEADERFUNCTION, identity_header)
    return req, buffer, header_buffer, q, header_recved, quit_now
'''),
)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def native_zstd_identity():
    """Linux candidate-only observation of the actual bundled decoder.

    Resolve symbols from the imported curl-cffi extension, not the system
    libzstd or global loader namespace. A version banner by itself is not
    evidence that the wheel was rebuilt against a reviewed source archive.
    """
    import ctypes
    import os
    import stat
    from curl_cffi import _wrapper
    path = Path(_wrapper.__file__).resolve(strict=True)
    library = ctypes.CDLL(str(path))

    class DlInfo(ctypes.Structure):
        _fields_ = [('filename',ctypes.c_char_p),('base',ctypes.c_void_p),
                    ('symbol',ctypes.c_char_p),('address',ctypes.c_void_p)]

    locate = ctypes.CDLL(None).dladdr
    locate.argtypes = [ctypes.c_void_p,ctypes.POINTER(DlInfo)]
    locate.restype = ctypes.c_int
    for name in ('curl_version','curl_easy_impersonate','ZSTD_versionNumber','ZSTD_decompressStream'):
        symbol = getattr(library,name)
        info = DlInfo()
        if (not locate(ctypes.cast(symbol,ctypes.c_void_p),ctypes.byref(info))
                or not info.filename or not os.path.samefile(os.fsdecode(info.filename),path)):
            raise ValueError('Native symbol is not owned by the imported curl-cffi extension')
    version = library.ZSTD_versionNumber
    version.argtypes = []
    version.restype = ctypes.c_uint
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0<before.st_size<=64*1024**2:
            raise ValueError('Unexpected curl-cffi extension size or type')
        hashed=hashlib.sha256()
        remaining=before.st_size
        while remaining:
            block=stream.read(min(remaining,1024*1024))
            if not block:
                raise ValueError('Incomplete curl-cffi extension')
            hashed.update(block)
            remaining-=len(block)
        if stream.read(1):
            raise ValueError('curl-cffi extension grew during native observation')
        binary=hashed.hexdigest()
        after = os.fstat(stream.fileno())
        identity = lambda st:(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        if identity(before)!=identity(after) or identity(after)!=identity(path.stat()):
            raise ValueError('curl-cffi extension changed during native observation')
    return {'schema':1,'version_number':version(),'extension_sha256':binary,
            'symbol_owner':'curl_cffi_extension','impersonation_exported':True}


def transform(raw):
    if digest(raw) != UPSTREAM_SHA256:
        raise ValueError('Unexpected curl-cffi source; review mitigation against new dependency')
    for before, after in ANCHORS:
        if raw.count(before) != 1:
            raise ValueError('Unexpected curl-cffi patch anchor')
        raw = raw.replace(before, after, 1)
    if digest(raw) != PATCHED_SHA256:
        raise ValueError('Patched curl-cffi source digest differs from review')
    compile(raw, MODULE, 'exec')
    return raw


def apply_to_distribution(dist):
    if dist.version != '0.17.0':
        raise ValueError('Unexpected curl-cffi version')
    files = {str(p):p for p in dist.files or ()}
    if MODULE not in files:
        raise ValueError('Missing locked curl-cffi module')
    path = Path(dist.locate_file(files[MODULE]))
    records = [p for p in files if p.endswith('.dist-info/RECORD')]
    if len(records) != 1 or path.is_symlink() or not path.is_file():
        raise ValueError('Unexpected installed wheel layout')
    record = Path(dist.locate_file(files[records[0]]))
    if record.is_symlink() or not record.is_file():
        raise ValueError('Missing wheel RECORD')
    raw = path.read_bytes(); patched = transform(raw)
    rows = list(csv.reader(io.StringIO(record.read_text(encoding='utf-8'))))
    matches = [row for row in rows if row and row[0] == MODULE]
    def record_hash(value):
        return 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(value).digest()).decode().rstrip('=')
    if len(matches) != 1 or matches[0] != [MODULE, record_hash(raw), str(len(raw))]:
        raise ValueError('Wheel RECORD does not bind original source')
    # Build must have installed without bytecode compilation; never let a
    # stale .pyc survive a source transformation.
    if list(path.parent.glob('__pycache__/utils.*.pyc')):
        raise ValueError('Unexpected compiled curl-cffi source')
    matches[0][1:] = [record_hash(patched), str(len(patched))]
    out = io.StringIO(newline=''); csv.writer(out).writerows(rows)
    path.write_bytes(patched)
    record.write_text(out.getvalue(), encoding='utf-8', newline='')
    return path


def probe(yt_dlp='/usr/local/bin/yt-dlp'):
    """Benign isolated HTTP fixture; require exact patched imported module.

    Called only in a network-disabled candidate container. No external URLs,
    provider data, secrets, or malformed compressed frames.
    """
    import asyncio
    import ctypes
    import gzip
    import http.server
    import logging
    import threading
    from curl_cffi import CurlOpt, requests
    from curl_cffi.requests import utils
    if digest(Path(utils.__file__).read_bytes()) != PATCHED_SHA256:
        raise ValueError('Unpatched curl-cffi request setup')
    payload = b'valid synthetic compressed response only' * 20
    zstd = ctypes.CDLL('libzstd.so.1')
    zstd.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
    zstd.ZSTD_compressBound.restype = ctypes.c_size_t
    zstd.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    zstd.ZSTD_compress.restype = ctypes.c_size_t
    target = ctypes.create_string_buffer(zstd.ZSTD_compressBound(len(payload)))
    size = zstd.ZSTD_compress(target, len(target), payload, len(payload), 1)
    if not 0 < size <= len(target):
        raise ValueError('Could not generate synthetic compressed response')
    compressed = target.raw[:size]
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get_all('Accept-Encoding'), self.headers.get('X-Fixture')))
            from urllib.parse import urlsplit
            route = urlsplit(self.path).path
            body = payload
            self.send_response(403 if route == '/ws-refuse' else 302 if route in ('/redirect', '/redirect-zstd') else 206 if route == '/range' else 200)
            if route == '/redirect':
                self.send_header('Location', '/plain'); body = b''
            if route == '/redirect-zstd':
                self.send_header('Location', '/zstd'); body = b''
            if route == '/range':
                self.send_header('Content-Range', f'bytes 0-7/{len(payload)}'); body = payload[:8]
            if route in ('/zstd', '/mixed', '/duplicate', '/transfer'):
                body = compressed
                if route == '/duplicate':
                    self.send_header('Content-Encoding', 'identity')
                if route == '/transfer':
                    self.send_header('Transfer-Encoding', 'zstd, chunked')
                else:
                    self.send_header('Content-Encoding', 'identity, zstd' if route == '/mixed' else 'ZsTd')
            if route == '/gzip':
                body = gzip.compress(payload); self.send_header('Content-Encoding', 'gzip')
            if route == '/identity':
                self.send_header('Content-Encoding', 'identity')
            if route == '/chunked':
                self.send_header('Transfer-Encoding', 'chunked')
            elif route != '/transfer':
                self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close'); self.end_headers()
            try:
                if route in ('/chunked', '/transfer'):
                    self.wfile.write(f'{len(body):x}\r\n'.encode() + body + b'\r\n0\r\n\r\n')
                else:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    rejected = ('/zstd', '/mixed', '/duplicate', '/transfer', '/gzip')
    count = 0
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            # Extra user/fingerprint options must not re-enable decoding.
            with requests.Session(trust_env=False, curl_options={CurlOpt.HTTP_CONTENT_DECODING:1}) as session:
                for route in ('/plain', '/identity', '/chunked', '/redirect', '/range'):
                    response = session.get(url+route, impersonate='chrome', headers={'Accept-Encoding':'zstd'}, timeout=3)
                    if response.content != (payload[:8] if route == '/range' else payload):
                        raise ValueError('Identity/streaming compatibility failed')
                    count += 1
                for route in rejected:
                    delivered = []
                    try:
                        session.get(url+route, timeout=3, content_callback=delivered.append)
                    except requests.errors.RequestsError:
                        if delivered: raise ValueError('Encoded response reached caller')
                    else:
                        raise ValueError('Encoded response accepted: '+route)
                    count += 1
            # HTTPHEADER is applied after ordinary Headers and impersonation.
            # Both the conflicting value and curl's empty-header syntax must
            # be neutralized while preserving unrelated caller headers.
            for raw in (b'Accept-Encoding: zstd', b'aCcEpT-EnCoDiNg;'):
                with requests.Session(trust_env=False, curl_options={
                        CurlOpt.HTTPHEADER:[raw,b'X-Fixture: kept']}) as session:
                    if session.get(url+'/plain', impersonate='chrome', timeout=3).content != payload:
                        raise ValueError('Raw header override broke identity response')
                    if seen[-1][2] != 'kept':
                        raise ValueError('Unrelated caller header lost')
                    count += 1
            # Explicit proxy header list, separate native WS handshake list,
            # and raw transfer options must not bypass the final policy.
            with requests.Session(trust_env=False, curl_options={
                    CurlOpt.PROXYHEADER:[b'Accept-Encoding: zstd',b'X-Fixture: kept']}) as session:
                response=session.get('http://fixture.invalid/plain',proxy=url,timeout=3)
                if response.content!=payload or seen[-1][1:]!=(['identity'],'kept'):
                    raise ValueError('Proxy header bypassed identity policy')
                count+=1
            raw_options={CurlOpt.HTTP_TRANSFER_DECODING:0,CurlOpt.HTTP_CONTENT_DECODING:1,
                         CurlOpt.ACCEPT_ENCODING:b'zstd',CurlOpt.TRANSFER_ENCODING:1,CurlOpt.HEADER:1}
            with requests.Session(trust_env=False,curl_options=raw_options) as session:
                if session.get(url+'/chunked',timeout=3).content!=payload:
                    raise ValueError('Raw options broke chunk framing')
                count+=1
                try:
                    session.get(url+'/transfer',timeout=3)
                except requests.errors.RequestsError:
                    count+=1
                else:raise ValueError('Raw transfer coding override accepted compressed body')
            from curl_cffi import CurlError
            with requests.Session(trust_env=False) as session:
                for options in ({}, {CurlOpt.WS_HTTPHEADER:[b'Accept-Encoding: zstd',b'X-Fixture: kept']}):
                    before=len(seen)
                    try:
                        session.ws_connect(url.replace('http:','ws:')+'/ws-refuse',timeout=3,curl_options=options)
                    except CurlError:
                        if len(seen)!=before+1 or seen[-1][1]!=['identity'] or (options and seen[-1][2]!='kept'):
                            raise ValueError('WS handshake bypassed identity policy')
                    else:raise ValueError('Refused synthetic WS handshake accepted')
                    count+=1
            with requests.Session(trust_env=False,curl_options={CurlOpt.HTTPBASEHEADER:b'fixture'}) as session:
                before=len(seen)
                try:
                    session.get(url+'/plain',timeout=3)
                except ValueError:
                    if len(seen)!=before:raise ValueError('Raw base header sent before rejection')
                    count+=1
                else:raise ValueError('Raw base header accepted')
            with requests.Session(trust_env=False) as session:
                try:
                    session.get(url+'/redirect-zstd', timeout=3)
                except requests.errors.RequestsError:
                    count += 1
                else:
                    raise ValueError('Compressed redirect target accepted')

            async def async_check():
                async with requests.AsyncSession(trust_env=False,curl_options=raw_options) as session:
                    if (await session.get(url+'/chunked',timeout=3)).content!=payload:
                        raise ValueError('Async raw options broke chunk framing')
                    try:
                        await session.get(url+'/transfer',timeout=3)
                    except requests.errors.RequestsError:pass
                    else:raise ValueError('Async raw transfer override accepted compressed body')
                    if (await session.get(url+'/plain', timeout=3)).content != payload:
                        raise ValueError('Async identity request failed')
                    try:
                        await session.get(url+'/zstd', timeout=3)
                    except requests.errors.RequestsError:
                        pass
                    else:
                        raise ValueError('Async compressed response accepted')
                    try:
                        async with session.stream('GET',url+'/redirect-zstd',timeout=3) as response:
                            async for _ in response.aiter_content():
                                raise ValueError('Async encoded stream delivered data')
                    except requests.errors.RequestsError:
                        return
                    raise ValueError('Async compressed redirect accepted')
            asyncio.run(async_check()); count += 5
            # Exercise the actual pinned executable's request handler, not a
            # substitute Python wrapper, including stream reads and close.
            sys.path.insert(0, yt_dlp)
            from yt_dlp.networking._curlcffi import CurlCFFIRH
            from yt_dlp.networking.common import Request
            from yt_dlp.networking.exceptions import RequestError
            with CurlCFFIRH(logger=logging.getLogger('fixture'), timeout=3) as handler:
                for route in ('/plain', '/chunked', '/range'):
                    with handler.send(Request(url+route)) as response:
                        if response.read() != (payload[:8] if route == '/range' else payload):
                            raise ValueError('yt-dlp identity stream failed')
                    count += 1
                for route in (*rejected, '/redirect-zstd'):
                    try:
                        with handler.send(Request(url+route)) as response:
                            response.read()
                    except RequestError:
                        pass
                    else:
                        raise ValueError('yt-dlp accepted compressed response')
                    count += 1
            if not seen or any(values != ['identity'] for _, values, _ in seen):
                raise ValueError('Unexpected advertised content encoding')
        finally:
            server.shutdown(); thread.join(3)
    if count != POLICY_CHECKS:
        raise ValueError('Incomplete HTTP identity policy probe')
    return {'policy':POLICY_NAME,'checks':count,'source_sha256':PATCHED_SHA256}


if __name__ == '__main__':
    if sys.argv[1:] == ['--native-zstd-probe']:
        import json
        print(json.dumps(native_zstd_identity(),sort_keys=True))
    elif sys.argv[1:] == ['--probe']:
        import json
        print(json.dumps(probe(), sort_keys=True))
    elif sys.argv[1:] == ['--apply-build-only']:
        apply_to_distribution(importlib.metadata.distribution('curl-cffi'))
        print('Applied exact curl-cffi HTTP identity-only response policy')
    else:
        raise SystemExit('Explicit disposable build-only invocation required')
