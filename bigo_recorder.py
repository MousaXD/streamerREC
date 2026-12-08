"""BIGO HLS recorder for StreamRec.

This helper uses Streamlink's stable HLS engine plus BIGO's current web-
protection parser behavior. It is intentionally a separate subprocess so the
existing StreamRec process lifecycle, stop/kill semantics, and yt-dlp flow for
all other platforms stay unchanged.
"""

from __future__ import annotations

import argparse
from http.cookiejar import MozillaCookieJar
import json
import logging
import re
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from typing import TYPE_CHECKING

from bigo import BIGO_USER_AGENT, BigoError, decrypt_web_protection_prefix
from capture_evidence import write_open_evidence
from live_features import extractor_viewer_refusal
from streamlink import Streamlink
from streamlink.exceptions import StreamError
from streamlink.session.http import SSLContextAdapter
from streamlink.stream.hls import (
    HLSSegment,
    HLSStream,
    HLSStreamReader,
    HLSStreamWriter,
    M3U8Parser,
    parse_tag,
)
from streamlink.stream.hls.m3u8 import HLSPlaylist

if TYPE_CHECKING:
    from collections.abc import Iterator
    from requests import Response


class BigoAccessRefused(BigoError):
    """Only a sanitized status survives a provider exception."""


def _raise_if_refused(exc):
    # Streamlink may wrap a requests exception in several layers. Do not
    # continue to another advertised rendition/source after explicit denial.
    seen = set()
    while exc is not None and id(exc) not in seen and len(seen) < 8:
        seen.add(id(exc))
        refusal = extractor_viewer_refusal(str(exc)[:8192])
        if refusal:
            raise BigoAccessRefused(f"HTTP Error {refusal['status']}") from None
        exc = exc.__cause__ or exc.__context__


class TLS12Adapter(SSLContextAdapter):
    """Limit BIGO media requests to TLS 1.2 without affecting other platforms."""

    def get_ssl_context(self) -> ssl.SSLContext:
        context = super().get_ssl_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        return context


class _ProtectedResponse:
    """Wrap a requests response and decrypt BIGO's protected TS packet prefix."""

    def __init__(self, response: Response, seed: int | None):
        self._response = response
        self._seed = seed

    def __getattr__(self, name):
        return getattr(self._response, name)

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        iterator = self._response.iter_content(chunk_size)
        if self._seed is None:
            yield from iterator
            return

        prefix = bytearray()
        remainder = b""

        for chunk in iterator:
            needed = 376 - len(prefix)
            if len(chunk) <= needed:
                prefix.extend(chunk)
                if len(prefix) == 376:
                    break
            else:
                prefix.extend(chunk[:needed])
                remainder = chunk[needed:]
                break

        if len(prefix) < 376:
            # A protected segment without two full TS packets cannot be
            # decrypted correctly. Fail so StreamRec marks the capture as an
            # error and retries instead of silently saving corrupted bytes.
            raise BigoError("truncated protected BIGO HLS segment")

        decrypt_web_protection_prefix(prefix, self._seed)
        yield bytes(prefix)
        if remainder:
            yield remainder
        yield from iterator


@dataclass(kw_only=True)
class BigoHLSSegment(HLSSegment):
    seed: int | None = None


class BigoHLSPlaylist(HLSPlaylist):
    def get_name_pixels(self, with_framerate=None):
        # Quality labels describe the short edge (e.g. 540x960 is 540p),
        # not the long edge of a portrait video.
        resolution = self.stream_info.resolution
        if resolution and resolution.width and resolution.height:
            return f"{min(resolution.width, resolution.height)}p"
        return None


class BigoM3U8Parser(M3U8Parser):
    __segment__ = BigoHLSSegment
    __playlist__ = BigoHLSPlaylist

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.seed: int | None = None

    @parse_tag("EXT-X-BIGO-WEB-PROTECTION")
    def parse_bigo_web_protection(self, value):
        attributes = self.parse_attributes(value)
        raw_seed = attributes.get("SEED")
        try:
            self.seed = int(raw_seed) if raw_seed is not None else None
        except (TypeError, ValueError):
            self.seed = None

    def get_segment(self, uri: str, **data):
        return super().get_segment(uri, seed=self.seed, **data)


class BigoHLSStreamWriter(HLSStreamWriter):
    def _write(self, segment: BigoHLSSegment, response: Response, is_map: bool):
        wrapped = _ProtectedResponse(response, None if is_map else segment.seed)
        return super()._write(segment, wrapped, is_map)


class BigoHLSStreamReader(HLSStreamReader):
    __writer__ = BigoHLSStreamWriter


class BigoHLSStream(HLSStream):
    __reader__ = BigoHLSStreamReader
    __parser__ = BigoM3U8Parser


def _rank_variants(streams: dict, quality: str) -> list[str]:
    """Rank advertised renditions by short-edge resolution, then bitrate."""
    def score(name):
        pixels, _, bitrate = name.partition("|")
        height_match = re.fullmatch(r"(\d+)p", pixels)
        bitrate_match = re.match(r"([\d.]+)k", bitrate)
        return (
            int(height_match[1]) if height_match else 0,
            float(bitrate_match[1]) if bitrate_match else 0,
        )

    ranked = sorted(streams, key=score, reverse=True)
    if quality == "worst":
        return list(reversed(ranked))
    cap = re.fullmatch(r"(\d+)p?", quality)
    if cap:
        allowed = [name for name in ranked if 0 < score(name)[0] <= int(cap[1])]
        if allowed:
            return allowed
        known = [name for name in ranked if score(name)[0]]
        if known:
            return list(reversed(known))
    return ranked


def _open_stream(session: Streamlink, url: str, quality: str):
    # Use Streamlink's master-playlist implementation, including external
    # audio handling. Keep our BIGO parser for the actual media segments.
    variants = BigoHLSStream.parse_variant_playlist(
        session, url, name_fmt="{pixels}|{bitrate}",
    )
    if not variants:
        print("[BIGO] Single source supplied; no selectable quality renditions", flush=True)
        return BigoHLSStream(session, url).open()
    error = None
    for selected in _rank_variants(variants, quality):
        try:
            reader = variants[selected].open()
        except (StreamError, OSError) as exc:
            _raise_if_refused(exc)
            error = exc
            print(f"[BIGO] Advertised rendition {selected} unavailable; trying next", flush=True)
            continue
        print(f"[BIGO] Selected advertised rendition {selected} ({len(variants)} available)", flush=True)
        return reader
    raise BigoError("No advertised BIGO rendition could be opened") from error


@dataclass
class _SourceSample:
    reader: object
    prefix: bytes
    width: int = 0
    height: int = 0
    bitrate: int = 0

    @property
    def resolution(self):
        return min(self.width, self.height)

    def read(self, size):
        # Do not discard the initial media bytes used for quality detection.
        if self.prefix:
            chunk, self.prefix = self.prefix[:size], self.prefix[size:]
            return chunk
        return self.reader.read(size)

    def close(self):
        self.reader.close()


def _sample_source(reader) -> _SourceSample:
    prefix = reader.read(512 * 1024)
    if not prefix:
        raise BigoError("BIGO source returned no media")
    sample = _SourceSample(reader, prefix)
    try:
        # Inspect only the buffered media. No URL, cookies or additional
        # input protocols are passed to ffprobe.
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "pipe",
             "-probesize", "524288", "-analyzeduration", "2000000",
             "-select_streams", "v:0", "-show_entries",
             "stream=width,height,bit_rate:format=bit_rate", "-of", "json", "pipe:0"],
            input=prefix, capture_output=True, timeout=5, check=True,
        )
        info = json.loads(result.stdout)
        video = (info.get("streams") or [{}])[0]
        sample.width = max(0, int(video.get("width") or 0))
        sample.height = max(0, int(video.get("height") or 0))
        for value in (video.get("bit_rate"), info.get("format", {}).get("bit_rate")):
            try:
                sample.bitrate = max(0, int(value))
            except (TypeError, ValueError):
                continue
            if sample.bitrate:
                break
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        # Keep an otherwise playable source as a fallback if the short
        # sample does not establish its dimensions.
        pass
    return sample


def _select_sample(samples: list[_SourceSample], quality: str) -> _SourceSample:
    known = [s for s in samples if s.resolution]
    if not known:
        return samples[0]
    if quality == "worst":
        return min(known, key=lambda s: (s.resolution, s.bitrate))
    cap = re.fullmatch(r"(\d+)p?", quality)
    if cap:
        allowed = [s for s in known if s.resolution <= int(cap[1])]
        if not allowed:
            return min(known, key=lambda s: (s.resolution, -s.bitrate))
        known = allowed
    return max(known, key=lambda s: (s.resolution, s.bitrate))


def _open_best_source(session: Streamlink, urls: list[str], quality: str):
    urls = list(dict.fromkeys(urls))[:3]
    if len(urls) == 1:
        return _open_stream(session, urls[0], quality)
    samples = []
    selected = None
    try:
        for index, url in enumerate(urls, 1):
            reader = None
            try:
                reader = _open_stream(session, url, quality)
                sample = _sample_source(reader)
                samples.append(sample)
                reader = None  # the sample now owns it
                label = f"{sample.width}x{sample.height}" if sample.resolution else "resolution unverified"
                print(f"[BIGO] Advertised source {index}/{len(urls)}: {label}", flush=True)
            except Exception as exc:
                _raise_if_refused(exc)
                # URLs can contain playback credentials. Never log exceptions
                # from alternate sources verbatim.
                print(f"[BIGO] Advertised source {index} unavailable ({type(exc).__name__})", flush=True)
            finally:
                if reader is not None:
                    try:
                        reader.close()
                    except Exception:
                        pass
        if not samples:
            raise BigoError("No advertised BIGO HLS source could be opened")
        selected = _select_sample(samples, quality)
        label = f"{selected.width}x{selected.height}" if selected.resolution else "resolution unverified"
        print(f"[BIGO] Selected source: {label} ({len(samples)} playable sources sampled)", flush=True)
        return selected
    finally:
        for sample in samples:
            if sample is not selected:
                try:
                    sample.close()
                except Exception:
                    pass


def _write_chunk(destination, chunk: bytes) -> None:
    """Handle short writes without counting unwritten bytes as captured media."""
    remaining = memoryview(chunk)
    while remaining:
        written = destination.write(remaining)
        if not isinstance(written, int) or written <= 0 or written > len(remaining):
            raise OSError("Could not complete recording write")
        remaining = remaining[written:]


def record(url: str, output: Path, proxy: str = "", cookies_file: str = "", quality: str = "best",
           alternate_urls: tuple[str, ...] = (), ownership_nonce: str = "") -> int:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise BigoError("BIGO media URL must be a valid HTTP or HTTPS URL")

    if output.exists() or output.is_symlink():
        raise FileExistsError("Capture destination already exists")
    output.parent.mkdir(parents=True, exist_ok=True)

    session = Streamlink()
    try:
        if cookies_file:
            jar = MozillaCookieJar(cookies_file)
            jar.load(ignore_discard=True, ignore_expires=True)
            # Netscape 0 denotes a session cookie; MozillaCookieJar otherwise
            # interprets it as an expired Unix timestamp.
            for cookie in list(jar):
                if cookie.expires == 0:
                    cookie.expires = None
                    cookie.discard = True
                elif cookie.is_expired():
                    jar.clear(cookie.domain, cookie.path, cookie.name)
            session.http.cookies.update(jar)
        session.http.mount("https://", TLS12Adapter())
        session.set_option("http-headers", {
            "User-Agent": BIGO_USER_AGENT,
            "Referer": "https://www.bigo.tv/",
            "Origin": "https://www.bigo.tv",
        })
        session.set_option("stream-segment-attempts", 5)
        session.set_option("stream-segment-timeout", 20.0)
        session.set_option("stream-timeout", 45.0)
        session.set_option("hls-live-edge", 3)
        if proxy:
            session.set_option("http-proxy", proxy)

        urls = [url]
        for alternative in alternate_urls[:2]:
            parsed = urlparse(alternative)
            if parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None and parsed.password is None:
                urls.append(alternative)
        reader = _open_best_source(session, urls, quality)

        total = 0
        last_report = time.monotonic()
        try:
            # Exclusive creation also protects against a race after the preflight.
            # Never truncate an existing capture, including a symlink target.
            with output.open("xb", buffering=0) as destination:
                if ownership_nonce:
                    write_open_evidence(output, destination.fileno(), ownership_nonce)
                # The parent accepts this exact marker only after exclusive open.
                # It never contains the path, URL, cookies or other credentials.
                print("[BIGO] capture-opened", flush=True)
                while True:
                    chunk = reader.read(256 * 1024)
                    if not chunk:
                        break
                    _write_chunk(destination, chunk)
                    total += len(chunk)

                    now = time.monotonic()
                    if now - last_report >= 5:
                        print(f"[BIGO] downloaded {total} bytes", flush=True)
                        last_report = now
        finally:
            try:
                reader.close()
            except Exception:
                pass

        print(f"[BIGO] finished with {total} bytes", flush=True)
        return 0 if total > 0 else 1
    finally:
        try:
            session.http.close()
        except Exception:
            pass


class _SafeStreamlinkDiagnostics(logging.Handler):
    """Never forward raw HLS errors, which can contain signed media URLs."""
    def __init__(self, level=logging.NOTSET):
        super().__init__(level)
        self._last_report = {}

    def emit(self, record):
        try:
            refusal = extractor_viewer_refusal(record.getMessage()[:8192])
            # There are only five recognized refusal codes and one generic
            # category. Report the first of each immediately, then limit
            # repeat messages so a noisy HLS reader cannot flood the parent
            # pipe or displace useful diagnostics from its bounded log.
            key = refusal['status'] if refusal else None
            now = time.monotonic()
            previous = self._last_report.get(key)
            if previous is not None and now - previous < 5:
                return
            self._last_report[key] = now
            message = f"HTTP Error {refusal['status']}" if refusal else "HLS request or stream warning (details omitted)"
            print(f"[BIGO] {message}", file=sys.stderr, flush=True)
        except Exception:
            # Logging must not interrupt the recorder or print an unredacted
            # logging traceback containing the original message.
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--proxy", default="")
    parser.add_argument("--cookies-file", default="")
    parser.add_argument("--quality", default="best")
    parser.add_argument("--alternate-url", action="append", default=[])
    parser.add_argument("--ownership-nonce", default="")
    args = parser.parse_args()

    # The child owns Streamlink's log configuration. Its HLS reader may
    # swallow a request failure and log it instead of raising to record().
    # Preserve only sanitized diagnostics, including refusal evidence.
    log = logging.getLogger("streamlink")
    previous = (log.level, log.propagate, list(log.handlers))
    log.handlers[:] = [_SafeStreamlinkDiagnostics(logging.WARNING)]
    log.setLevel(logging.WARNING)
    log.propagate = False
    try:
        return record(args.url, Path(args.output), args.proxy, args.cookies_file, args.quality, tuple(args.alternate_url), args.ownership_nonce)
    except Exception as exc:
        # HTTP/Streamlink errors can include signed media URLs or cookies.
        # Keep diagnostics useful without persisting their raw messages.
        try:
            _raise_if_refused(exc)
        except BigoAccessRefused as refusal:
            print(f"[BIGO] recorder error: {refusal}", file=sys.stderr, flush=True)
            return 1
        if isinstance(exc, FileExistsError):
            reason = "Capture destination already exists; existing media retained"
        elif isinstance(exc, OSError) and exc.errno == 28:
            reason = "Insufficient disk space"
        else:
            reason = type(exc).__name__
        print(f"[BIGO] recorder error: {reason}", file=sys.stderr, flush=True)
        return 1
    finally:
        log.handlers[:] = previous[2]
        log.setLevel(previous[0])
        log.propagate = previous[1]


if __name__ == "__main__":
    raise SystemExit(main())
