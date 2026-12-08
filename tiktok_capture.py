"""Private, one-use handoff of a resolved Streamlink HTTP FLV.

The parent supplies the already-authorized URL and prepared headers via stdin,
never through argv, logs, persisted state, or an API response. Only use this
path with the recorder's existing isolated public-web egress proxy.
"""
import argparse
import json
import logging
import re
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests

from network_policy import approved_url
from live_features import extractor_viewer_refusal
from capture_evidence import write_open_evidence

_ALLOWED_HEADERS = {"user-agent", "accept", "accept-encoding", "accept-language",
                    "referer", "origin", "cookie", "connection"}
MAX_PAYLOAD = 65536


def validate_stream(value):
    if (not isinstance(value, dict) or value.get("type") != "http"
            or value.get("method") != "GET" or value.get("body") not in (None, "", b"")):
        return None
    url = value.get("url")
    headers = value.get("headers")
    if not isinstance(url, str) or len(url) > 16384 or not isinstance(headers, dict) or len(headers) > 32:
        return None
    try:
        if urlsplit(url).scheme != "https" or approved_url(url) != url:
            return None
        clean = {}
        seen = set()
        for key, val in headers.items():
            if (not isinstance(key, str) or key.lower() not in _ALLOWED_HEADERS
                    or key.lower() in seen
                    or not isinstance(val, str) or len(val) > 16384):
                return None
            requests.utils.check_header_validity((key, val))
            seen.add(key.lower())
            clean[key] = val
        result = {"type": "http", "method": "GET", "url": url, "headers": clean, "body": None}
        return result if len(json.dumps(result).encode()) <= MAX_PAYLOAD else None
    except (ValueError, TypeError, requests.exceptions.InvalidHeader):
        return None


def _write_media(target, chunk):
    remaining = memoryview(chunk)
    while remaining:
        count = target.write(remaining)
        if type(count) is not int or not 0 < count <= len(remaining):
            raise OSError("Incomplete capture media write")
        remaining = remaining[count:]


def capture(stream, output, proxy, *, ownership_nonce=None):
    stream = validate_stream(stream)
    if stream is None or not proxy:
        raise ValueError("Invalid capture handoff")
    with requests.Session() as session:
        session.trust_env = False
        session.proxies.update({"http": proxy, "https": proxy})
        # Do not forward explicitly prepared Cookie/Referer headers to a
        # redirect destination. Unsupported redirects return to normal monitoring.
        with session.get(stream["url"], headers=stream["headers"], stream=True,
                         timeout=(12, 30), allow_redirects=False) as response:
            if 300 <= response.status_code < 400:
                raise ValueError("Unexpected media redirect")
            response.raise_for_status()
            chunks = response.iter_content(chunk_size=8192)
            first = bytearray()
            for chunk in chunks:
                first.extend(chunk)
                if len(first) >= 9:
                    break
            if len(first) < 9 or first[:4] != b"FLV\x01":
                raise ValueError("Unexpected media format")
            with Path(output).open("xb", buffering=0) as target:
                if ownership_nonce is not None:
                    write_open_evidence(Path(output), target.fileno(), ownership_nonce)
                _write_media(target, first)
                print("[StreamRec] Recording resolved TikTok FLV", flush=True)
                for chunk in chunks:
                    if chunk:
                        _write_media(target, chunk)


def probe_streamlink(url, proxy="", cookie_path=""):
    """Use the installed pinned plugin and retain the validated room status.

    The CLI JSON mode suppresses plugin logs and reports both status=4 and
    missing video as "No playable streams". Capture the status directly from
    the plugin's successful schema-validated response, with no extra request.
    """
    from streamlink import Streamlink
    from streamlink.plugins.tiktok import TikTok
    from streamlink_cli.utils import JSONEncoder

    url = approved_url(url)
    if not re.fullmatch(r"https://www\.tiktok\.com/@[A-Za-z0-9_.]+/live", url):
        raise ValueError("Invalid TikTok live URL")
    if os.environ.get("STREAMREC_HARDENED") == "1":
        if not proxy or proxy != os.environ.get("STREAMREC_EGRESS_PROXY"):
            raise ValueError("Invalid probe proxy")

    class StatusTikTok(TikTok):
        # Preserve the original plugin's matching/cache semantics.
        __module__ = TikTok.__module__
        room_status = None

        def _query_api(self, endpoint, **kwargs):
            result = super()._query_api(endpoint, **kwargs)
            # This tuple is produced only by the pinned plugin's success
            # schema (statusCode=0 and liveRoom.status validated).
            if (endpoint == self._URL_API_LIVE and isinstance(result, tuple)
                    and len(result) == 5 and type(result[0]) is int):
                self.room_status = result[0]
            return result

    options = {"no-plugin-cache": True, "http-timeout": 12, "stream-timeout": 30}
    if proxy:
        options.update({"http-proxy": proxy, "http-trust-env": False})
    if cookie_path:
        options["http-cookies-files"] = [cookie_path]
    # Import only the known built-in plugin; never load user-supplied plugins.
    session = Streamlink(options=options, plugins_builtin=False)
    # Do not emit raw provider errors, signed URLs or headers to stderr.
    logging.getLogger("streamlink.plugins.tiktok").disabled = True
    try:
        plugin = StatusTikTok(session, url)
        try:
            streams = plugin.streams()
        except Exception as exc:
            refusal = extractor_viewer_refusal(str(exc))
            if refusal:
                return {"plugin": "tiktok", "refusal": refusal}
            # A validated status can still be useful when video parsing fails,
            # but never after a refusal/challenge.
            if any(word in str(exc).lower() for word in
                   ("captcha", "challenge", "access denied", "login", "sign in")):
                return {"plugin": "tiktok", "refusal": {"origin": "unknown", "stage": "extractor", "status": None}}
            streams = {}
        result = {"plugin": "tiktok", "room_status": plugin.room_status,
                  "streams": streams, "metadata": {"title": getattr(plugin, "title", None)}}
        return json.loads(json.dumps(result, cls=JSONEncoder))
    finally:
        session.http.close()


def probe_main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--proxy", default="")
    parser.add_argument("--cookies-file", default="")
    parser.add_argument("url")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(probe_streamlink(args.url, args.proxy, args.cookies_file)))
        return 0
    except Exception as exc:
        refusal = extractor_viewer_refusal(str(exc))
        print(json.dumps({"plugin": "tiktok", **({"refusal": refusal} if refusal else {})}))
        return 1


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        return probe_main(sys.argv[2:])
    try:
        if (len(sys.argv) != 3 or not re.fullmatch(r"[0-9a-f]{32}", sys.argv[2])
                or os.environ.get("STREAMREC_HARDENED") != "1"):
            raise ValueError("Invalid capture mode")
        raw = sys.stdin.buffer.read(MAX_PAYLOAD + 1)
        if len(raw) > MAX_PAYLOAD:
            raise ValueError("Oversized capture handoff")
        capture(json.loads(raw), sys.argv[1], os.environ.get("STREAMREC_EGRESS_PROXY", ""), ownership_nonce=sys.argv[2])
        return 0
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        print(f"[StreamRec] HTTP Error {status}" if type(status) is int else "[StreamRec] Media HTTP error", flush=True)
    except Exception as exc:
        # Request exception strings may contain signed URLs and credentials.
        print(f"[StreamRec] Resolved media capture failed ({type(exc).__name__})", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
