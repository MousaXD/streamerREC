import asyncio
import anyio
from dashboard_updates import DashboardEvents
from engagement import viewer_coverage, observed_viewer_peak
import capture_policy
import base64
import hashlib
import hmac
import json
import math
import state_store
from operations_runtime import OperationsRuntime
from recovery import recover_record, publish_recovered_capture
from library_annotations import normalize_labels
from highlight_suggestions import suggestions as suggest_highlights
from transcript_tools import MAX_TRANSCRIPT_BYTES, parse_subtitles, validate_cues, render_vtt
from chat_replay import MAX_CHAT_BYTES, validate_chat
from engagement import MAX_WINDOWS as MAX_ENGAGEMENT_WINDOWS, validate_windows, summarize as summarize_engagement, clip_windows
import euler_events
import local_signer_events
from collections import OrderedDict
import logging
import os
import platform as _platform
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import tempfile
import uuid
import ipaddress
import socket
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from bigo import BigoError, BigoLoginRequired, BigoTransportError, BigoVerificationError, fetch_bigo_info, is_bigo_url
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from network_policy import approved_url
from tiktok_capture import validate_stream as _validate_tiktok_http_stream
from recording_library import broadcast_key, build_library, media_duration, MEDIA_SUFFIXES, FINISHED, query_library, LIBRARY_PAGE_SIZE, MAX_LIBRARY_PAGE_SIZE, valid_mounted_identity, same_persistent_mount
from media_metadata import (MAX_DURATION, ThumbnailBusy, ThumbnailCache, media_identity,
                            flv_avc_chunks, needs_flv_avc_compatibility,
                            probe_media, validate_media_metadata)
from storage_insights import VolumeTelemetry, cleanup_protected, retention_timestamp
from backup_bridge import (call_backup, SOCKET as BACKUP_SOCKET,
                           BackupOperationError, backup_failure_details, backup_retry_state)
from tiktok_viewers import (note_viewer_extractor, note_viewer_observation,
                            probe_tiktok_viewers, probe_tiktok_user_room, viewer_probe_diagnostics)
from live_features import validate_viewer_refusal, extractor_viewer_refusal
from live_features import (PLATFORMS, SAMPLE_INTERVAL, SAMPLE_MAX_AGE, platform_key, channel_url,
    viewer_count, add_viewer_sample, viewer_summary, clip_samples, scoped_cookie_text, parse_netscape_cookies, live_probe_status,
    add_like_sample, like_analytics, MAX_SAMPLES, compare_room_user_totals)
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("streamrec")

# ── Platform detection ────────────────────────────────────────────────────────
IS_WINDOWS = _platform.system() == "Windows"
PI_MODE = os.environ.get("STREAMREC_PI_MODE", "0") == "1"
HARDENED = os.environ.get("STREAMREC_HARDENED", "0") == "1"
EGRESS_PROXY = os.environ.get("STREAMREC_EGRESS_PROXY", "")
if HARDENED and not EGRESS_PROXY:
    raise RuntimeError("Hardened mode requires the isolated egress proxy")

# ── Paths ─────────────────────────────────────────────────────────────────────
# Docker sets RECORDINGS_DIR=/recordings  |  bare metal falls back to ~/StreamRec/recordings
_rec_env = os.environ.get("RECORDINGS_DIR", "")
if _rec_env:
    RECORDINGS_DIR = Path(_rec_env)
else:
    RECORDINGS_DIR = Path.home() / "StreamRec" / "recordings"

RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE   = RECORDINGS_DIR / "state.json"
COOKIES_DIR  = RECORDINGS_DIR / "cookies"
COOKIES_DIR.mkdir(exist_ok=True)
ACCOUNT_FILE = RECORDINGS_DIR / "account.json"
AVATAR_DIR   = RECORDINGS_DIR / "avatars"
AVATAR_DIR.mkdir(exist_ok=True)
ARCHIVE_DIR  = RECORDINGS_DIR / "_archived"
ARCHIVE_DIR.mkdir(exist_ok=True)

# Static files: Docker puts index.html in /app, bare metal uses same dir as main.py
_static_dir = os.environ.get("STATIC_DIR", str(Path(__file__).parent))

# ── Version ───────────────────────────────────────────────────────────────────
VERSION = "2.5.3"
START_TIME = time.time()
_operations = OperationsRuntime()

# ── Login rate limiting ───────────────────────────────────────────────────────
_login_attempts: dict[str, list[float]] = {}  # IP -> [timestamps]
_LOGIN_MAX_ATTEMPTS = 10
_LOGIN_WINDOW = 60  # seconds
_LOGIN_COOLDOWN = 30  # seconds lockout

# ── App ───────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _state_owner_check, _state_removal_checkpoint
    with state_store.application_owner(STATE_FILE) as require_owner:
        _state_owner_check = require_owner
        try:
            _state_removal_checkpoint = state_store.RemovalCheckpoint(STATE_FILE)
            async with _owned_lifespan(app):
                yield
        finally:
            _state_removal_checkpoint = None
            _state_owner_check = None


@asynccontextmanager
async def _owned_lifespan(app: FastAPI):
    global _capture_shutdown
    _capture_shutdown = False
    _load_state()
    _recover_backup_jobs()
    n = _sweep_orphan_recorders()
    if n:
        logger.warning("Capture recovery holds %d channel(s); confirm prior writers stopped before restarting", n)
    logger.info("StreamRec %s starting — %d channels loaded", VERSION, len(channels))
    task = _operations.launch("channel_monitor", monitor_loop)
    viewer_task = _operations.launch("viewer_monitor", _viewer_monitor)
    euler_task = _operations.launch("euler_monitor", _euler_monitor)
    signer_task = _operations.launch("signer_monitor", _local_signer_monitor)
    signer_health_task = _operations.launch("signer_health", _signer_health_monitor)
    duration_task = _operations.launch("media_backfill", _library_duration_worker)
    backup_monitor_task = _operations.launch("backup_monitor", _backup_monitor)
    lag_task = _operations.launch("event_loop", _operations.lag_sampler)
    try:
        yield
    finally:
        # Reject admission before awaiting unrelated background shutdown work.
        _capture_shutdown = True
        lag_task.cancel()
        backup_monitor_task.cancel()
        if _transcription_task and not _transcription_task.done():
            _transcription_task.cancel()
            await asyncio.gather(_transcription_task,return_exceptions=True)
        if _backup_task and not _backup_task.done():
            _backup_task.cancel()
            await asyncio.gather(_backup_task, return_exceptions=True)
        await asyncio.gather(backup_monitor_task, lag_task, return_exceptions=True)
        viewer_task.cancel()
        euler_task.cancel()
        signer_task.cancel()
        signer_health_task.cancel()
        duration_task.cancel()
        await asyncio.gather(viewer_task, euler_task, signer_task, signer_health_task, duration_task, return_exceptions=True)
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        # Drain any active recordings so we don't leave zombie yt-dlp children behind
        for rec in list(recordings.values()):
            if rec.get("status") in ("recording", "starting"):
                # The startup task may be awaiting a provider or process spawn.
                # Mark intent, but only that task may retire its ownership pointer.
                _stop_rec(rec, force=False)
        # Capture status changes before remux and publication finish.
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and (_finalizing_ids or any(
            r.get("status") in ("recording", "starting") for r in recordings.values()
        )):
            await asyncio.sleep(0.25)
        _save_state_sync()
        logger.info("StreamRec shutting down")


app = FastAPI(title="StreamRec API", version=VERSION, lifespan=lifespan,
              docs_url=None if HARDENED else "/docs",
              redoc_url=None if HARDENED else "/redoc",
              openapi_url=None if HARDENED else "/openapi.json")


def _sweep_orphan_recorders() -> int:
    """Compatibility hook: report blocked channels, never signal recovered PIDs.

    A downloader name, a command-line substring or a PID from a previous
    process is not proof of ownership. New Linux journals can identify a
    still-held writer guard. Ordinary stops still use the current task's child.
    """
    return sum(bool(state.get("orphan_writer_hold")) for state in _monitor_runtime.values())


# ── Auth middleware ──────────────────────────────────────────────────────────
# When an account exists, all /api/* endpoints require a valid session cookie
# or Bearer token — except health/version and the account bootstrap endpoints
# (login / create / status).  Without an account the app runs in open guest
# mode.  Cookie-authenticated state-changing requests also get a same-origin
# (CSRF) check on Origin/Referer.
def _is_auth_exempt(method: str, path: str) -> bool:
    """Only bootstrap endpoints are reachable without a session.
    Account PATCH/DELETE (password change, account removal) REQUIRE auth —
    otherwise an attacker could delete the account and reopen guest mode."""
    if path in ("/api/health", "/api/version"):
        return True
    if path == "/api/account" and method == "GET":
        return True
    if path in ("/api/account/login", "/api/account/logout") and method == "POST":
        return True
    return False


def _origin_authority_ok(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    if not origin:
        return True  # non-browser client
    try:
        parsed = urlparse(origin)
        # Keep authority-based compatibility with a trusted TLS terminator,
        # but reject malformed URLs rather than raising from middleware.
        _ = parsed.port  # accessing this validates malformed or out-of-range ports
        return (parsed.scheme in ("http", "https") and parsed.hostname is not None
                and parsed.username is None and parsed.password is None
                and parsed.netloc == request.url.netloc)
    except (ValueError, TypeError):
        return False


def _client_origin_ok(request: Request) -> bool:
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    if not request.cookies.get("streamrec_session"):
        return True  # Bearer-token or guest clients carry no cookie
    return _origin_authority_ok(request)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        method = request.method
        if path.startswith("/api/"):
            # One-time browser pairing is authenticated by a short-lived capability,
            # not by a browser cookie. The endpoint independently checks that capability.
            pairing = path == "/api/platform-accounts/connect" and method == "POST"
            if HARDENED and not pairing and method not in ("GET", "HEAD", "OPTIONS"):
                if not _origin_authority_ok(request) or request.headers.get("sec-fetch-site") == "cross-site":
                    return JSONResponse({"detail": "Cross-origin request rejected"}, status_code=403)
            if not pairing and not _is_auth_exempt(method, path):
                acc = _load_account()
                setup = path == "/api/account" and method == "POST" and not ACCOUNT_FILE.exists()
                if acc or (HARDENED and not setup):
                    if not _client_origin_ok(request):
                        return JSONResponse({"detail": "Cross-origin request rejected"}, status_code=403)
                    token = request.cookies.get("streamrec_session")
                    if not token:
                        auth_header = request.headers.get("authorization", "")
                        if auth_header.lower().startswith("bearer "):
                            token = auth_header[7:].strip()
                    if not acc or not _is_valid_session(token):
                        return JSONResponse({"detail": "Authentication required"}, status_code=401)
        response = await call_next(request)
        if HARDENED:
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
            if path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
        return response


MAX_COOKIES_SIZE = 5 * 1024 * 1024
MAX_AVATAR_SIZE = 2 * 1024 * 1024
MAX_PLATFORM_UPLOAD_SIZE = 1024 * 1024
_MULTIPART_OVERHEAD = 64 * 1024
MAX_API_BODY = 8 * 1024 * 1024
_API_BODY_TIMEOUT = 30


class UploadBodyLimitMiddleware:
    """Bound ordinary API body intake before FastAPI parses it.

    Buffer only admitted, size-limited upload bodies; a complete body is handed
    to the parser or rejected before parsing. This avoids leaking temporary
    files when a streaming limit interrupts a multipart parser mid-file.
    """
    def __init__(self, app, *, slots=4, timeout=_API_BODY_TIMEOUT):
        self.app = app
        self.slots = slots
        self.timeout = timeout
        self.active = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/")
        headers = scope.get("headers", [])
        # These routes reject unsupported content types themselves, and
        # authenticate before any body read. Preserve that ordering.
        if path == "/api/platform-accounts/connect" or re.fullmatch(r"/api/recordings/[^/]+/(?:engagement|audience-observations|chat-replay(?:/events)?)", path):
            return await self.app(scope, receive, send)
        limits = {"/api/cookies/upload": MAX_COOKIES_SIZE, "/api/account/avatar": MAX_AVATAR_SIZE}
        limit = limits.get(path)
        if re.fullmatch(r"/api/platform-accounts/[^/]+/upload", path):
            limit = MAX_PLATFORM_UPLOAD_SIZE
        multipart = any(k.lower() == b"content-type" and v.split(b";", 1)[0].strip().lower() == b"multipart/form-data" for k, v in headers)
        if limit is not None or multipart:
            limit = (limit if limit is not None else MAX_COOKIES_SIZE) + _MULTIPART_OVERHEAD
        else:
            if scope.get("method") not in ("POST", "PUT", "PATCH", "DELETE"):
                return await self.app(scope, receive, send)
            limit = 64 * 1024 if path in ("/api/account", "/api/account/login", "/api/account/logout") else MAX_API_BODY

        async def reject(status, detail):
            # Do not drain arbitrarily large or slow rejected uploads.
            extra = {"Connection": "close"} if scope.get("http_version") in ("1.0", "1.1") else {}
            await JSONResponse({"detail": detail}, status_code=status, headers=extra)(scope, receive, send)

        lengths = [v for k, v in headers if k.lower() == b"content-length"]
        if lengths and (len(lengths) != 1 or not re.fullmatch(rb"[0-9]{1,20}", lengths[0])
                        or any(k.lower() == b"transfer-encoding" for k, _ in headers)):
            return await reject(400, "Invalid upload content length")
        declared = int(lengths[0]) if lengths else None
        if declared is not None and declared > limit:
            return await reject(413, "Request body is too large")
        # Empty control requests must remain available while slow body
        # uploads occupy the intake pool (e.g. stop/kill recording).
        if not multipart and limit == MAX_API_BODY and (declared == 0 or (
                declared is None and scope.get("http_version") in ("1.0", "1.1")
                and not any(k.lower() in (b"transfer-encoding", b"content-type") for k, _ in headers))):
            return await self.app(scope, receive, send)
        if self.active >= self.slots:
            return await reject(429, "Too many concurrent request bodies; retry later")
        self.active += 1
        admitted = True
        try:
            body = bytearray()
            try:
                async with asyncio.timeout(self.timeout):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > limit:
                            return await reject(413, "Request body is too large")
                        body.extend(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                return await reject(408, "Request body timed out")
            if declared is not None and len(body) != declared:
                return await reject(400, "Upload content length mismatch")
            payload = bytes(body)
            del body

            # Ordinary request bodies need not retain an intake slot while
            # their endpoint awaits a provider or other long-running work.
            # Multipart retains its slot through parser/spool cleanup.
            if not multipart and limit in (MAX_API_BODY, 64 * 1024):
                self.active -= 1
                admitted = False

            async def replay():
                nonlocal payload
                if payload is not None:
                    data, payload = payload, None
                    return {"type": "http.request", "body": data, "more_body": False}
                return await receive()

            await self.app(scope, replay, send)
        finally:
            if admitted:
                self.active -= 1


class MediaAdmissionMiddleware:
    """Bound media requests through preflight, streaming and disconnect.

    Slow clients retain file descriptors or prefetched remote range buffers.
    Reserve application capacity for non-media requests even for self-hosted
    ASGI servers without the canonical Uvicorn concurrency setting.
    """
    def __init__(self, app, *, slots=12, send_timeout=30):
        self.app = app
        self.slots = slots
        self.active = 0
        # Bulk downloads must leave room for interactive playback. The
        # overall bound remains unchanged, including tiny test/server pools.
        self.download_slots = max(1, slots - 4)
        self.download_active = 0
        self.send_timeout = send_timeout

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root):]
        if (scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD")
                or not re.fullmatch(r"/api/(?:preview|download)/[^/]+/?", path)):
            return await self.app(scope, receive, send)
        # No suspension between admission and increment: one ASGI event loop.
        download = path.startswith("/api/download/")
        if self.active >= self.slots or (download and self.download_active >= self.download_slots):
            return await JSONResponse({"detail": "Too many concurrent media streams; retry shortly"},
                                      status_code=503, headers={"Retry-After": "2", "Cache-Control": "no-store"})(scope, receive, send)
        self.active += 1
        if download:
            self.download_active += 1
        async def bounded_send(message):
            # Bound only socket backpressure, not media read/verification
            # time or total download length. Never abandon a disk thread.
            with anyio.fail_after(self.send_timeout):
                await send(message)
        try:
            await self.app(scope, receive, bounded_send)
        finally:
            if download:
                self.download_active -= 1
            self.active -= 1


async def _bounded_request_body(request, limit, too_large):
    """Read a capability-authorized stream with absolute time/size limits."""
    body = bytearray()
    try:
        async with asyncio.timeout(_API_BODY_TIMEOUT):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(413, too_large)
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Request body timed out") from None
    return body


# Authentication is outermost (apart from the trusted-host check), so rejected
# sessions cannot occupy the upload/media admission pools or force body buffering.
app.add_middleware(MediaAdmissionMiddleware)
app.add_middleware(UploadBodyLimitMiddleware)
app.add_middleware(AuthMiddleware)
if HARDENED:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])


_proc_semaphore = asyncio.Semaphore(3 if PI_MODE else 6)
# Routine checks must never consume the startup/remux subprocess pool.
_MONITOR_CONCURRENCY = 2 if PI_MODE else 4
# Admission settings are optional. Zero preserves the legacy uncapped capture policy.
_CAPTURE_LIMIT = capture_policy.integer_limit(os.getenv("STREAMREC_MAX_CAPTURES"), 0, 0, 256)
_PROVIDER_PROBE_LIMIT = capture_policy.integer_limit(os.getenv("STREAMREC_PROVIDER_PROBES"),
                                                     1 if PI_MODE else 2, 1, 16)
_capture_admissions: set[str] = set()
_monitor_probe_slots = asyncio.Semaphore(_MONITOR_CONCURRENCY)
_monitor_runtime: dict[str, dict] = {}
# Viewer probes cannot queue behind multi-minute FFmpeg remuxes.
_viewer_slots = asyncio.Semaphore(2 if PI_MODE else 4)
_VIEWER_QUEUE_TIMEOUT = 8

channels:   dict[str, dict] = {}
recordings: dict[str, dict] = {}
_recording_locks: dict[str, asyncio.Lock] = {}
_lock_cleanup_counter = 0


def _get_recording_lock(ch_id: str) -> asyncio.Lock:
    """Return a per-channel lock to prevent double-recording races."""
    global _lock_cleanup_counter
    if ch_id not in _recording_locks:
        _recording_locks[ch_id] = asyncio.Lock()
    # Periodically remove locks for deleted channels
    _lock_cleanup_counter += 1
    if _lock_cleanup_counter % 50 == 0:
        for cid in list(_recording_locks):
            if cid not in channels:
                del _recording_locks[cid]
    return _recording_locks[ch_id]

_volume_telemetry = VolumeTelemetry()

# ── Tuning helpers (Pi vs. normal) ───────────────────────────────────────────
# These read from `settings["pi_mode"]` at call time so the toggle takes
# effect immediately without a restart.

def _is_pi() -> bool:
    """True when Potato / Pi mode is active (env var OR settings toggle)."""
    return settings.get("pi_mode", PI_MODE)

def get_size_poll_interval() -> int:
    return 8 if _is_pi() else 3

def get_log_limits() -> tuple[int, int]:
    """Return (max_lines, trim_to) for the recording log buffer."""
    return (60, 30) if _is_pi() else (100, 50)

def get_frontend_poll_hint() -> int:
    return 10 if _is_pi() else 5

def get_disk_cache_ttl() -> int:
    return 60 if _is_pi() else 30

def get_ffmpeg_threads() -> str:
    return "1" if _is_pi() else "2"

# Streaming / preview constants — large chunks reduce HTTP round-trips and
# I/O syscalls, critical on Raspberry Pi / slow SD cards.
PREVIEW_RANGE_CHUNK  = 10 * 1024 * 1024   # 10 MB per HTTP range response
PREVIEW_READ_CHUNK   = 512 * 1024         # 512 KB per file read()

# Remux timeout — 5 min to handle large files on slow Pi SD cards
REMUX_TIMEOUT        = 300

# ── Debounced state persistence ──────────────────────────────────────────────
_save_state_pending = False
_save_state_task:   Optional[asyncio.Task] = None

def _schedule_save_state():
    """Debounce state saves — collapse rapid writes into one disk write."""
    global _save_state_pending, _save_state_task
    _save_state_pending = True
    if _save_state_task and not _save_state_task.done():
        return  # already scheduled
    _save_state_task = asyncio.get_running_loop().create_task(_debounced_save())

async def _debounced_save():
    """Flush within one coalescing window even during continuous writes."""
    global _save_state_pending
    delay = 2
    failures = 0
    while _save_state_pending:
        await asyncio.sleep(delay)  # new writes do not extend the window
        if _state_load_failed:
            # Never attempt to replace unreadable authoritative state.
            return
        _save_state_pending = False
        committed = _save_state_sync()
        if not committed or not _state_export_current:
            # A transient commit or compatibility-export failure must not
            # silently discard the last pending metadata change. Retry the
            # latest snapshot, not a stale captured copy. Limit each burst
            # to five attempts and leave it dirty for a future update.
            _save_state_pending = True
            failures += 1
            if failures >= 5:
                return
            delay = min(32, delay * 2)
        else:
            failures = 0
            delay = 2

settings: dict = {
    "pi_mode":          PI_MODE,
    "monitor_interval": 120 if PI_MODE else 60,
    "default_quality":  "best",
    "default_format":   "mp4",
    "auto_convert_mp4": False,
    "delete_original":  False,
    "record_on_add":    False,
    "auto_retry":       True,
    "max_retries":      5,
    "retry_delay":      15,
    "proxy":            "",
    "cookies_file":     "",
    "extra_args":       "",
    "retention_days":   0,   # 0 = keep forever
    "max_duration":     0,   # 0 = no limit, in minutes
    "webhook_url":      "",
    "auto_stop_stalled": False,
    "backup_destination": "",
    "backup_destination_identity": None,
    "backup_legacy_nested_destination": None,
    "backup_fast_mounted_checks": False,
    "backup_auto": False,
    "backup_interval_minutes": 30,
    "backup_mirrors": [],
    "backup_destination_kind": None,
    "backup_auto_cleanup": False,
    "backup_keep_local_days": 7,
    "minimum_free_gib": int(os.environ.get("STREAMREC_MIN_FREE_GIB", "0")),
    "engagement_input": False,
    "euler_enabled": False,
    "signer_enabled": False,  # A configured key alone is not consent to collect.
}

# ── Cross-platform process helpers ────────────────────────────────────────────

def _effective_proxy(proxy: str = "") -> str:
    return EGRESS_PROXY if HARDENED else proxy


def _media_path(name: str) -> Path:
    if not name:
        raise ValueError("Missing media path")
    path = Path(name).resolve()
    root = RECORDINGS_DIR.resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError("Path is outside recordings")
    if (path.relative_to(root).parts[0] in {"cookies", "avatars"}
            or any(part.startswith(".streamrec-removal-") for part in path.relative_to(root).parts)):
        raise ValueError("Not a recording")
    if path.suffix.lower() not in MEDIA_SUFFIXES:
        raise ValueError("Not a media file")
    return path


def _cookie_path(name: str) -> Optional[Path]:
    if not name:
        return None
    if Path(name).name != name or name in (".", "..") or not name.lower().endswith(".txt"):
        raise ValueError("Invalid cookies filename")
    path = COOKIES_DIR / name
    if path.is_symlink() or not path.resolve().is_relative_to(COOKIES_DIR.resolve()):
        raise ValueError("Invalid cookies path")
    return path


def _platform_cookie_name(platform: str) -> str:
    if platform not in PLATFORMS:
        raise ValueError("Unsupported platform")
    return f"platform-{platform}.txt"


# Session diagnostics are process-local, revision-bound and contain no credentials.
_platform_probe_evidence = {}


def _cookie_revision(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@contextmanager
def _cookie_snapshot(url: str, name: str = "", *, evidence=None):
    platform = platform_key(url)
    selected = name
    if not selected and platform:
        automatic = _cookie_path(_platform_cookie_name(platform))
        if automatic and automatic.is_file():
            selected = automatic.name
    selected = selected or settings.get("cookies_file", "")
    path = _cookie_path(selected)
    if not path or not path.is_file():
        yield ""
        return
    # Read only the chosen cookie file, never the host browser profile. Each
    # process gets its own private snapshot; downloader writes cannot race.
    with tempfile.TemporaryDirectory(prefix="streamrec-cookies-") as directory:
        snapshot = Path(directory) / "cookies.txt"
        if platform:
            if path.stat().st_size > 1024 * 1024:
                raise ValueError("Cookie file exceeds size limit")
            try:
                with path.open("r", encoding="utf-8-sig") as source:
                    revision = _cookie_revision(os.fstat(source.fileno()))
                    content = scoped_cookie_text(platform, parse_netscape_cookies(source.read(1024 * 1024 + 1)))
                if evidence is not None and path.name == _platform_cookie_name(platform):
                    evidence.update(platform=platform, revision=revision)
            except ValueError:
                # An expired/other-platform session must not break public capture.
                yield ""
                return
            snapshot.write_text(content, encoding="utf-8")
        elif HARDENED:
            yield ""
            return
        else:
            shutil.copyfile(path, snapshot)
        os.chmod(snapshot, 0o600)
        yield str(snapshot)


def _yt_dlp_options(proxy: str = "", cookie_path: str = "") -> list[str]:
    args = ["--ignore-config", "--no-plugin-dirs"]
    if proxy := _effective_proxy(proxy):
        args += ["--proxy", proxy]
    if cookie_path:
        args += ["--cookies", cookie_path]
    return args


def _bigo_check_message(exc: Exception) -> str:
    if isinstance(exc, BigoLoginRequired):
        return "BIGO requires a signed-in session to verify this room. Connect your BIGO account in Settings → Platform Accounts."
    if isinstance(exc, BigoVerificationError):
        return "BIGO rejected public playback verification. Verify the room on the official site, or connect your BIGO account in Settings. Automatic checks will continue."
    if isinstance(exc, BigoTransportError):
        return "BIGO network connection failed. Automatic checks will continue."
    return "BIGO could not verify a playable live stream. Automatic checks will continue."


@dataclass(frozen=True, repr=False)
class _BigoResolution:
    # Ephemeral handoff only; do not put a signed media URL or a session
    # fingerprint in channels, recordings, saved state, or API responses.
    url: str
    proxy: str
    cookie_digest: bytes
    observed_at: float
    info: dict


def _bigo_cookie_digest(cookie_path: str) -> bytes:
    return hashlib.sha256(Path(cookie_path).read_bytes()).digest() if cookie_path else b""


def _bigo_resolution(url: str, proxy: str, cookie_path: str, info: dict) -> _BigoResolution | None:
    if not info.get("alive") or not info.get("hls_src"):
        return None
    return _BigoResolution(url, proxy, _bigo_cookie_digest(cookie_path), time.monotonic(), info)


def _usable_bigo_resolution(resolved: _BigoResolution | None, url: str, proxy: str, cookie_path: str) -> bool:
    return bool(resolved is not None and resolved.url == url and resolved.proxy == proxy
                and 0 <= time.monotonic() - resolved.observed_at <= 20
                and resolved.cookie_digest == _bigo_cookie_digest(cookie_path))


async def _bigo_info(url: str, proxy: str, cookie_path: str = "") -> dict:
    if cookie_path:
        return await fetch_bigo_info(url, proxy=proxy, cookies_file=cookie_path)
    return await fetch_bigo_info(url, proxy=proxy)


def _validate_hardened_options(values: dict) -> None:
    if HARDENED:
        for field in ("proxy", "extra_args", "webhook_url"):
            if values.get(field):
                raise HTTPException(400, f"{field} is disabled in hardened mode")
    if values.get("cookies_file"):
        try:
            _cookie_path(values["cookies_file"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc


def _approved_channel_url(url: str) -> str:
    if not HARDENED:
        return url
    try:
        return approved_url(url)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


def _subprocess_kwargs() -> dict:
    """
    Extra kwargs for asyncio.create_subprocess_exec so we can kill the whole
    process tree later.
    - Windows: CREATE_NEW_PROCESS_GROUP lets us send CTRL_BREAK_EVENT to the group.
    - Unix:    start_new_session creates a new session without preexec_fn.
    """
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_proc(pid: int, force: bool = False) -> None:
    """Terminate or kill a process (and its children) cross-platform."""
    try:
        if IS_WINDOWS:
            # First attempt graceful CTRL_BREAK_EVENT
            try:
                os.kill(pid, signal.CTRL_BREAK_EVENT)
            except Exception:
                pass
            if force:
                # Force kill the entire process tree (/T) on Windows
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
        else:
            sig = signal.SIGKILL if force else signal.SIGTERM
            try:
                os.killpg(os.getpgid(pid), sig)
            except (ProcessLookupError, PermissionError, OSError):
                os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError, AttributeError):
        pass


# ── State persistence ─────────────────────────────────────────────────────────

_state_load_failed = False
_state_owner_check = None
_state_owner_revision = None
_state_removal_checkpoint = None
_maintenance_state = {"enabled": False, "generation": 0}
_MAINTENANCE_KEY = "_maintenance_drain"
_SIGNER_BLOCK_KEY = "_signer_block"
_SIGNER_REFUSALS = ("broker_refused", "broker_rate_limited")
_signer_block = None


def _maintenance_enabled():
    return _maintenance_state["enabled"]


def _require_new_work_allowed():
    if not _metadata_owner_current():
        raise HTTPException(503, "Metadata ownership requires reconciliation")
    if _maintenance_enabled():
        raise HTTPException(409, "Maintenance drain is enabled; new work is paused")
_state_export_current = False
_state_export_proof = None


def _state_export_identity():
    """Local export identity, not an independent integrity attestation."""
    try:
        info = STATE_FILE.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_ino:
            return None
        return (str(STATE_FILE.absolute()), info.st_dev, info.st_ino,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        return None


def _write_state_json(out, data):
    """Stream compact JSON by entity, without a library-sized encoded copy.

    Keep ASCII escaping for legacy readers. Each complete entity is encoded
    using the fast JSON encoder; the outer file remains ordinary JSON.
    """
    out.write("{")
    for section_index, (section, entries) in enumerate(data.items()):
        if section_index:
            out.write(",")
        out.write("\n" + json.dumps(section) + ":{")
        for entry_index, (key, value) in enumerate(entries.items()):
            if entry_index:
                out.write(",")
            out.write("\n" + json.dumps(key) + ":")
            out.write(json.dumps(value, separators=(",", ":")))
        out.write("\n}")
    out.write("\n}\n")


def _export_state_json(data, *, durable, saved=None, previous_export=None):
    # A private, unique temporary file avoids following an existing .tmp
    # symlink and leaves the previous compatibility export intact on failure.
    tmp = None
    created = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE_FILE.parent,
                                         prefix=".state-export-", delete=False) as out:
            tmp = Path(out.name)
            info = os.fstat(out.fileno())
            created = (info.st_dev,info.st_ino)
            if saved is None:
                _write_state_json(out, data)
            else:
                state_store.write_snapshot_json(STATE_FILE, out, saved=saved)
            if durable:
                out.flush()
                os.fsync(out.fileno())
        # Capture the identity of our own completed temporary file, not
        # arbitrary bytes subsequently found at the published pathname.
        written = tmp.lstat()
        if (not stat.S_ISREG(written.st_mode) or (written.st_dev,written.st_ino) != created):
            raise OSError("JSON rollback staging identity changed")
        if _state_owner_check is not None:
            _state_owner_check()
        if previous_export is not None and _state_export_identity()!=previous_export[1]:
            raise state_store.SnapshotConflict("Rollback export changed before completion publication")
        tmp.replace(STATE_FILE)
        if durable and not IS_WINDOWS:
            fd = os.open(str(STATE_FILE.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        identity = _state_export_identity()
        if identity is None or identity[1:5] != (written.st_dev, written.st_ino, written.st_size, written.st_mtime_ns):
            raise OSError("JSON rollback export identity changed")
        if saved is not None:
            state_store.require_snapshot_revision(STATE_FILE,saved=saved)
        return identity
    finally:
        if tmp is not None and created is not None:
            try:
                remaining = tmp.lstat()
                if (remaining.st_dev,remaining.st_ino) == created:
                    tmp.unlink()
            except FileNotFoundError:
                pass

@_operations.track_write
def _save_state_sync(*, durable=False, signer_append=None, backup_policy=None, new_record=None,
                     recording_precondition=None, previous_export=None):
    """Return whether the authoritative SQLite snapshot committed."""
    global _state_export_current, _state_export_proof, _state_owner_revision, _state_load_failed
    # A redundant, non-durable debounce may reuse only the same export
    # produced by this process. Always flush durable callers, and do not
    # infer a clean snapshot merely from the dirty flag or a file timestamp.
    proof = _state_export_proof if _state_export_current and not durable and not IS_WINDOWS and signer_append is None else None
    _state_export_current = False
    _state_export_proof = None
    if _state_load_failed:
        return False
    if previous_export is not None and _state_export_identity()!=previous_export[1]:
        _state_load_failed=True
        logger.warning("Rollback export changed before metadata completion; reconciliation required")
        return False
    saved_channels = {}
    for cid, ch in list(channels.items()):
        c = dict(ch)
        for k in ("recording_id", "is_live", "last_checked", "viewer_count", "viewer_checked_at", "viewer_source", "live_check_status", "live_check_message", "capture_engine", "engine_checked_at"):
            c.pop(k, None)
        # Strip sensitive credentials from disk-persisted state
        for k in ("ch_password",):
            c.pop(k, None)
        saved_channels[cid] = c
    # Persist active recording metadata too, so a crash does not discard
    # viewer samples collected while the file was being written.
    saved_recordings = {}
    for rid, rec in list(recordings.items()):
        if rec.get("status") in ("completed", "error", "archived", "recording", "starting"):
            saved_recordings[rid] = {k: v for k, v in rec.items() if k not in ("pid", "_viewer_probe_at", "_verified_room_observation")}
    checkpoint = _state_removal_checkpoint
    checkpoint_before = len(checkpoint.chain) if checkpoint is not None else None
    try:
        owner_args = {}
        if _state_owner_check is not None:
            _state_owner_check()
            owner_args["expected_revision"] = _state_owner_revision
            owner_args["owner"] = _state_owner_check
        saved_settings = dict(settings)
        if _signer_block is not None:
            saved_settings[_SIGNER_BLOCK_KEY] = _signer_block
        if _maintenance_state["generation"]:
            saved_settings[_MAINTENANCE_KEY] = dict(_maintenance_state)
        data = {"channels": saved_channels, "settings": saved_settings, "recordings": saved_recordings}
        if checkpoint is not None:
            owner_args["checkpoint"] = checkpoint
        if backup_policy is not None:
            owner_args["backup_policy"] = backup_policy
        if new_record is not None:
            owner_args["new_record"] = new_record
        if recording_precondition is not None:
            owner_args["recording_precondition"] = recording_precondition
        if signer_append is None:
            if proof is not None and _state_export_identity() == proof[1]:
                saved = state_store.save(STATE_FILE, data, reuse_revision=proof[0], **owner_args)
            else:
                proof = None
                saved = state_store.save(STATE_FILE, data, **owner_args)
        else:
            saved = state_store.save(STATE_FILE, data, signer_append=signer_append, **owner_args)
        if _state_owner_check is not None:
            _state_owner_revision = saved
    except Exception as e:
        if ((checkpoint is not None and (checkpoint.failed or len(checkpoint.chain)!=checkpoint_before))
                or isinstance(e,(state_store.SnapshotConflict,state_store.OwnerConflict))):
            _state_load_failed = True
        logger.warning("Failed to commit SQLite state: %s", e)
        return False
    try:
        if proof is None or saved != proof[0] or _state_export_identity() != proof[1]:
            export_options={"previous_export":previous_export} if previous_export is not None else {}
            identity = _export_state_json(data, durable=durable, saved=saved,**export_options)
        else:
            # Preserve the export-time revision fence even on a no-op save.
            # As with a new export, another process is not authorized to
            # concurrently own the application's live state.
            state_store.require_snapshot_revision(STATE_FILE, saved=saved)
            identity = proof[1]
        if _state_removal_checkpoint is not None:
            _state_removal_checkpoint.verify(data)
        if identity is None:
            raise OSError("JSON rollback export identity unavailable")
        _state_export_proof = (saved, identity)
        _state_export_current = True
    except Exception as e:
        # SQLite is already committed. Returning False would cause callers to
        # roll back memory only, diverging from the authoritative database.
        if isinstance(e,(state_store.SnapshotConflict,state_store.OwnerConflict)):
            _state_load_failed = True
            logger.error("Metadata ownership changed after commit; further saves disabled pending reconciliation")
        logger.warning("SQLite state committed, but JSON rollback export may be stale; retry on next save: %s", e)
    return True


def _save_state():
    """Save state — debounced in async context, immediate otherwise."""
    try:
        asyncio.get_running_loop()  # check if we're in an async context
        _schedule_save_state()
    except RuntimeError:
        # No running event loop (startup / sync context) — write immediately
        _save_state_sync()


def _load_state():
    global settings, _state_load_failed, _maintenance_state, _signer_block, _state_owner_revision
    try:
        if _state_owner_check is not None:
            data, _state_owner_revision = state_store.load(STATE_FILE,with_revision=True,
                owner=_state_owner_check,verify=_state_removal_checkpoint.verify if _state_removal_checkpoint else None)
        else:
            data = state_store.load(STATE_FILE)
        maintenance = (data or {}).get("settings", {}).get(_MAINTENANCE_KEY, {"enabled": False, "generation": 0})
        if (not isinstance(maintenance, dict) or set(maintenance) != {"enabled", "generation"}
                or type(maintenance["enabled"]) is not bool or type(maintenance["generation"]) is not int
                or not 0 <= maintenance["generation"] < 2**53 or (maintenance["enabled"] and not maintenance["generation"])):
            raise ValueError("Invalid maintenance drain state")
        _maintenance_state = dict(maintenance)
        if data is not None:
            state_store.require_removal_continuity(STATE_FILE,data,checkpoint=_state_removal_checkpoint)
        if _state_removal_checkpoint is not None:
            _state_removal_checkpoint.verify(data)
            # Bind the initial/legacy projection before serving persisted
            # receipts. No standalone append for an empty installation.
            if data is not None and (not _state_removal_checkpoint.chain
                    or (state_store.REMOVAL_CHECKPOINT_KEY not in data["settings"]
                        and any(state_store.has_backup_protection(rec) for rec in data["recordings"].values()))
                    or _state_removal_checkpoint.projection != state_store.removal_projection(data)):
                _state_owner_revision = state_store.save(STATE_FILE,data,
                    expected_revision=_state_owner_revision,owner=_state_owner_check,
                    checkpoint=_state_removal_checkpoint)
        if data is None:
            return
        # Internal admission state is not editable through settings or import.
        # Legacy per-recording refusals also constitute evidence to stop.
        block = data.get("settings", {}).get(_SIGNER_BLOCK_KEY)
        if _SIGNER_BLOCK_KEY in data.get("settings", {}):
            _signer_block = block if block in _SIGNER_REFUSALS else "broker_blocked_unknown"
        elif _signer_block is None:
            _signer_block = next((r["signer_refusal"] for r in data.get("recordings", {}).values()
                                  if r.get("signer_refusal") in _SIGNER_REFUSALS), None)
        for cid, ch in data.get("channels", {}).items():
            ch["recording_id"] = None
            ch["is_live"]      = False
            ch["last_checked"] = None
            ch.pop("viewer_count", None)
            ch.pop("viewer_checked_at", None)
            ch.pop("viewer_source", None)
            ch.pop("live_check_status", None)
            ch.pop("live_check_message", None)
            ch.pop("capture_engine", None)
            ch.pop("engine_checked_at", None)
            # Re-detect platform for any channels saved as Unknown
            if ch.get("platform") in ("Unknown", "", None) and ch.get("url"):
                ch["platform"] = detect_platform(ch["url"])
            # Fill display_name from URL if blank
            if not ch.get("display_name") and ch.get("url"):
                ch["display_name"] = _username_from_url(ch["url"])
            if not ch.get("username") and ch.get("url"):
                ch["username"] = _username_from_url(ch["url"])
            if HARDENED:
                ch["proxy"] = ch["extra_args"] = ""
                try:
                    ch["url"] = approved_url(ch["url"])
                except (ValueError, KeyError, TypeError):
                    ch["monitoring"] = False
            channels[cid] = ch
        for k, v in data.get("settings", {}).items():
            if k in settings:
                settings[k] = v
        if HARDENED:
            for key in ("proxy", "extra_args", "webhook_url"):
                settings[key] = ""
        capture_recovery_changed = False
        recovered_publications = []
        for rid, rec in data.get("recordings", {}).items():
            # Strip any in-progress state fields that no longer apply
            rec.pop("pid", None)
            rec.pop("stopping", None)
            rec.pop("speed", None)
            rec.pop("_viewer_probe_at", None)
            rec.pop("_verified_room_observation", None)
            if rec.get("transcript_status") == "running":
                rec["transcript_status"] = "interrupted"
            interrupted = rec.get("status") in ("recording", "starting")
            if interrupted:
                rec["status"] = "error"
                rec["error"] = "Recording interrupted by server restart"
                rec["capture_outcome"] = "restart_interrupted"
                rec["ended_at"] = rec.get("last_media_at") or rec.get("created_at")
                rec.setdefault("log", []).append("[StreamRec] Interrupted recording recovered from disk index")
                if not rec.get("filepath") and rec.get("capture_path") and "capture_journal" not in rec and "capture_identity" in rec:
                    rec["filepath"] = rec["capture_path"]
                    rec["filename"] = Path(rec["capture_path"]).name
            guard_record = rec.get("capture_journal") or rec.get("capture_recovery_review")
            if isinstance(guard_record, dict) and "writer_guard" in guard_record:
                owned_workspace = _capture_workspace(guard_record, rid)
                guard = capture_policy.writer_condition(owned_workspace, guard_record)
                owner_ch = channels.get(rec.get("channel_id"))
                live_journal = "capture_journal" in rec or rec.get("capture_outcome") == "writer_needs_review"
                if (guard == "writer_present" or (live_journal and guard == "unconfirmed")) and owner_ch is not None:
                    _monitor_state(rec["channel_id"], owner_ch)["orphan_writer_hold"] = True
                    rec["capture_outcome"] = "writer_needs_review"
                elif guard == "released" and rec.get("capture_outcome") == "writer_needs_review":
                    # Pin the historical interruption, not a forever hold. A
                    # subsequent move of a previously reviewed folder is not
                    # evidence that an old live writer reappeared.
                    rec["capture_outcome"] = "restart_interrupted"
                    capture_recovery_changed = True
            if "capture_journal" in rec:
                capture_recovery_changed = True
                # An unfinished capture or remux is recovered solely from
                # the committed workspace and ownership evidence, never from
                # a public destination or a recursive directory search.
                recovered = _recover_capture_journal(rid, rec)
                if recovered:
                    path, size, identity = recovered
                    journal = rec["capture_journal"]
                    rec["capture_stage_review"] = {**journal, "staged_identity": identity}
                    if interrupted:
                        try:
                            target, size = _publish_staged_capture(rid, journal, path, identity, expected_bytes=size)
                            rec.update(filepath=str(target), filename=target.name, bytes=size)
                            recovered_publications.append((rec, path, identity, journal))
                        except (OSError, ValueError):
                            rec.update(filepath=str(path), filename=path.name, bytes=size)
                            rec.setdefault("log", []).append("[StreamRec] Recovered media remains private; publication requires review")
                    else:
                        # A completed historical entry may retain a journal
                        # from a failed final checkpoint. Do not publish or
                        # remove its staging link without explicit review.
                        if not rec.get("filepath") or rec.get("filepath") == str(path):
                            rec.update(filepath=str(path), filename=path.name, bytes=size)
                        rec.setdefault("log", []).append("[StreamRec] Finished capture journal retained for publication review")
                else:
                    if interrupted:
                        rec.pop("filepath", None)
                        rec.pop("filename", None)
                        rec["bytes"] = 0
                    elif _private_capture_indexed(rec):
                        # Keep historical metadata, but never expose an
                        # unverified replacement as the recording's media.
                        rec.pop("filepath", None)
                    rec["capture_recovery_review"] = rec["capture_journal"]
                    rec.setdefault("log", []).append("[StreamRec] Capture ownership could not be verified; staged artifacts retained for manual review")
                rec.pop("capture_journal", None)
                rec.pop("capture_path", None)
                rec.pop("capture_identity", None)
            elif rec.get("capture_path") and "capture_identity" not in rec:
                capture_recovery_changed = True
                # Legacy in-progress entries did not prove file ownership.
                # Keep an existing independent final filepath, but never
                # promote an unverified interrupted capture path.
                if interrupted:
                    if rec.get("filepath") == rec["capture_path"] or not rec.get("filepath"):
                        rec.pop("filepath", None)
                        rec.pop("filename", None)
                        rec["bytes"] = 0
                    rec["capture_recovery_review"] = {"legacy_path": rec["capture_path"]}
                rec.pop("capture_path", None)
            elif rec.get("capture_path") and "capture_identity" in rec:
                capture_recovery_changed = True
                capture = Path(rec["capture_path"])
                recovered_info = _capture_file_info(capture, allow_links=True)
                if recovered_info is None or recovered_info[0] != rec["capture_identity"]:
                    rec["capture_recovery_review"] = {"legacy_path": rec["capture_path"]}
                    if rec.get("filepath") == str(capture):
                        rec.pop("filepath", None)
                        rec.pop("filename", None)
                        rec["bytes"] = 0
                elif rec.get("filepath") == str(capture):
                    # The child may have written more bytes after the last
                    # index checkpoint. Use the verified file's current size.
                    rec["bytes"] = recovered_info[1]
                    rec["filename"] = capture.name
                # The ownership check is only for interrupted capture recovery.
                # A finished recording can be evicted and restored to a new
                # inode; its indexed path and size must survive later startups.
                rec.pop("capture_path", None)
                rec.pop("capture_identity", None)
            if HARDENED and rec.get("filepath"):
                try:
                    _media_path(rec["filepath"])
                except (ValueError, OSError, TypeError):
                    rec["filepath"] = None
                    logger.warning("Ignored invalid media path in recording index")
            recordings[rid] = rec
        # Do not let a later restart re-evaluate an ambiguous workspace that
        # has already been retired to manual review, even if its contents
        # change. Likewise retire verified capture identities before eviction.
        if capture_recovery_changed:
            if not _save_state_sync(durable=True):
                raise OSError("Could not commit interrupted capture recovery")
            if _state_export_current:
                for rec, path, identity, journal in recovered_publications:
                    _cleanup_published_stage(rec, path, identity, journal)
                if recovered_publications:
                    _save_state_sync(durable=True)
    except Exception as e:
        _state_load_failed = True
        logger.error("Metadata load failed; refusing to start with an empty index: %s", e)
        raise RuntimeError("Metadata database could not be loaded; preserve the original files and recover from a known-good copy") from e


# ── Platform detection ────────────────────────────────────────────────────────

PLATFORM_MAP = [
    (r"youtube\.com|youtu\.be",  "YouTube"),
    (r"twitch\.tv",              "Twitch"),
    (r"tiktok\.com",             "TikTok"),
    (r"kick\.com",               "Kick"),
    (r"bilibili\.com",           "Bilibili"),
    (r"douyin\.com",             "Douyin"),
    (r"afreecatv\.com",          "Afreeca"),
    (r"sooplive\.co(?:\.kr)?",            "Sooplive"),
    (r"naver\.com",              "Naver"),
    (r"weibo\.com",              "Weibo"),
    (r"huya\.com",               "Huya"),
    (r"douyu\.com",              "Douyu"),
    (r"nicovideo\.jp",           "Niconico"),
    (r"dailymotion\.com",        "Dailymotion"),
    (r"facebook\.com|fb\.watch", "Facebook"),
    (r"instagram\.com",          "Instagram"),
    (r"twitter\.com|x\.com",     "Twitter/X"),
    (r"vimeo\.com",              "Vimeo"),
    (r"rumble\.com",             "Rumble"),
    (r"stripchat\.com",          "Stripchat"),
    (r"twitcasting\.tv",         "Twitcasting"),
    (r"pandalive\.co(?:\.kr)?",           "Pandalive"),
    (r"bigo\.tv|bigovideo\.tv", "Bigo"),
    (r"chaturbate\.com",         "Chaturbate"),
    (r"cam4\.com",               "Cam4"),
    (r"myfreecams\.com",         "MyFreeCams"),
    (r"camsoda\.com",            "CamSoda"),
    (r"bongacams\.com",          "BongaCams"),
    (r"cammodels\.com",          "CamModels"),
    (r"streamate\.com",          "Streamate"),
    (r"flirt4free\.com",         "Flirt4Free"),
]

def detect_platform(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").rstrip(".")
    except ValueError:
        return "Unknown"
    for pattern, name in PLATFORM_MAP:
        if re.search(r"(?:^|\.)(?:" + pattern + r")$", host, re.I):
            return name
    return "Unknown"


# ── Metadata fetch ────────────────────────────────────────────────────────────

def _username_from_url(url: str) -> str:
    """Best-effort username extraction directly from the URL path."""
    try:
        path = urlparse(url).path.strip("/")
        # Take first non-empty path segment
        part = path.split("/")[0] if path else ""
        # Ignore generic segments
        if part and part not in ("live", "channel", "watch", "user", "c", "videos"):
            return part
    except Exception:
        pass
    return ""


def _streamlink_options(proxy: str, cookie_path: str = "") -> list[str]:
    args = ["streamlink", "--no-config", "--no-plugin-sideloading", "--no-plugin-cache",
            "--http-timeout", "12", "--stream-timeout", "30", "--retry-open", "1", "--retry-streams", "0", "--retry-max", "0"]
    if proxy := _effective_proxy(proxy):
        args += ["--http-proxy", proxy, "--https-proxy", proxy]
    if cookie_path:
        args += ["--http-cookies-file", cookie_path]
    return args


def _streamlink_quality(quality: str) -> str:
    # TikTok's FLV stream names are codec/quality tiers, not exact pixel sizes.
    # Prefer H.264 video (not the audio-only rendition) for browser playback.
    choices = {
        "1080p": "h264_origin,h264_hd,h264_sd,h264_ld,best",
        "720p": "h264_hd,h264_sd,h264_ld,h264_origin,best",
        "480p": "h264_sd,h264_ld,h264_hd,h264_origin,best",
    }
    return choices.get(quality, "h264_origin,h264_uhd,h264_hd,h264_sd,h264_ld,best")


@dataclass(frozen=True, repr=False)
class _StreamlinkResolution:
    url: str
    proxy: str
    cookie_digest: bytes
    observed_at: float
    streams: dict


def _resolved_streamlink_video(resolution, url, proxy, cookie_path, quality):
    if (not HARDENED or not EGRESS_PROXY or resolution is None
            or resolution.url != url or resolution.proxy != _effective_proxy(proxy)
            or not 0 <= time.monotonic() - resolution.observed_at <= 20
            or resolution.cookie_digest != _bigo_cookie_digest(cookie_path)):
        return None
    for name in _streamlink_quality(quality).split(","):
        item = resolution.streams.get(name)
        if item and (name != "best" or any(
                candidate == item and label not in ("best", "worst") and not label.endswith("_ao")
                for label, candidate in resolution.streams.items())):
            return item
    return None


async def _probe_tiktok_streamlink(url: str, proxy: str, cookie_path: str = "", *, monitor: bool = False, handoff: bool = False) -> dict | None:
    if platform_key(url) != "tiktok":
        return None
    proc = None
    try:
        cmd = [sys.executable, str(Path(__file__).with_name("tiktok_capture.py")), "probe"]
        if proxy := _effective_proxy(proxy):
            cmd += ["--proxy", proxy]
        if cookie_path:
            cmd += ["--cookies-file", cookie_path]
        async with (_monitor_probe_slots if monitor else _proc_semaphore):
            proc = await asyncio.create_subprocess_exec(
                *cmd, "--", url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                **_subprocess_kwargs())
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=25)
        try:
            data = json.loads(stdout)
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        refusal = extractor_viewer_refusal(stderr)
        if not refusal and data.get("plugin") == "tiktok" and data.get("refusal"):
            try:
                refusal = validate_viewer_refusal(data["refusal"])
            except ValueError:
                pass
        if not refusal and isinstance(data.get("error"), str):
            refusal = extractor_viewer_refusal(data["error"])
        if refusal:
            return {"is_live": False, "viewer_count": None, "observed_at": time.time(),
                    "live_check_status": "unknown", "live_check_refused": True,
                    "live_check_source": "streamlink-room", "live_check_refusal": refusal,
                    "live_check_message": "TikTok declined the automated live check. Open the official live page to verify availability."}
        if proc.returncode != 0 or data.get("plugin") != "tiktok":
            return None
        room_status = data.get("room_status")
        streams = data.get("streams")
        playable = isinstance(streams, dict) and any(
            isinstance(name, str) and name not in ("best", "worst") and not name.endswith("_ao")
            and isinstance(value, dict) for name, value in streams.items())
        if type(room_status) is int and room_status == 4:
            if playable:  # contradictory evidence is not a verified offline result
                return None
            return {"is_live": False, "viewer_count": None, "observed_at": time.time(),
                    "live_check_status": "offline", "live_check_source": "streamlink-room",
                    "live_check_message": None, "capture_engine": None}
        if not playable:
            if type(room_status) is int and room_status == 2:
                return {"is_live": True, "viewer_count": None, "observed_at": time.time(),
                        "live_check_status": "live", "live_check_source": "streamlink-room",
                        "capture_ready": False, "capture_engine": None,
                        "live_check_message": "TikTok confirms the channel is live, but playable video is not available yet. Monitoring will continue."}
            return None
        if room_status is not None and (type(room_status) is not int or room_status != 2):
            return None
        meta = data.get("metadata") or {}
        if not isinstance(meta, dict):
            meta = {}
        result = {"is_live": True, "viewer_count": None, "observed_at": time.time(),
                  "live_check_status": "live", "live_check_message": None, "capture_engine": "streamlink",
                  "live_check_source": "streamlink-video", "capture_ready": True,
                  "stream_title": str(meta.get("title") or "")[:500]}
        if (monitor or handoff) and HARDENED and EGRESS_PROXY and len(streams) <= 32:
            eligible = {name: checked for name, value in streams.items()
                        if isinstance(name, str) and not name.endswith("_ao")
                        and (checked := _validate_tiktok_http_stream(value)) is not None}
            if eligible:
                result["_streamlink_resolution"] = _StreamlinkResolution(
                    url, _effective_proxy(proxy), _bigo_cookie_digest(cookie_path), time.monotonic(), eligible)
        return result
    except (OSError, ValueError, TypeError, asyncio.TimeoutError):
        return None
    finally:
        if proc is not None and proc.returncode is None:
            _kill_proc(proc.pid, force=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except (asyncio.TimeoutError, OSError):
                pass


async def fetch_metadata(url: str, proxy: str = "", cookies_file: str = "") -> dict:
    with _cookie_snapshot(url, cookies_file) as cookie_path:
        return await _fetch_metadata(url, proxy, cookie_path)


async def _fetch_metadata(url: str, proxy: str, cookie_path: str) -> dict:
    # Always extract a fallback username from the URL itself
    url_username = _username_from_url(url)
    proxy = _effective_proxy(proxy or settings.get("proxy", ""))

    if is_bigo_url(url):
        try:
            info = await _bigo_info(url, proxy or settings.get("proxy", ""), cookie_path)
            if info.get("alive") and not info.get("hls_src"):
                raise BigoError("BIGO live room returned no HLS stream")
            return {
                "display_name": info.get("display_name") or url_username,
                "username": info.get("site_id") or url_username,
                "avatar": "",
                "thumbnail": info.get("thumbnail") or "",
                "is_live": bool(info.get("alive") and info.get("hls_src")),
                "_bigo_resolution": _bigo_resolution(url, proxy, cookie_path, info),
                "viewer_count": viewer_count(info.get("concurrent_view_count")),
                "stream_title": (info.get("stream_title") or "").strip(),
            }
        except Exception as e:
            logger.debug("BIGO metadata lookup failed for %s: %s", url, e)
            if url_username:
                return {
                    "display_name": url_username,
                    "username": url_username,
                    "avatar": "",
                    "thumbnail": "",
                    "stream_title": "",
                    "_lookup_error": True,
                    "live_check_status": "unknown",
                    "live_check_message": _bigo_check_message(e),
                }
            return {"_lookup_error": True, "live_check_status": "unknown",
                    "live_check_message": _bigo_check_message(e)}

    proc = None
    try:
        async with _proc_semaphore:
            proc = await asyncio.create_subprocess_exec(
                "yt-dlp", "--dump-single-json", "--no-download",
                "--playlist-items", "1", "--socket-timeout", "15",
                *_yt_dlp_options(proxy, cookie_path), "--", url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **_subprocess_kwargs(),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)

        # Even if yt-dlp returns non-zero (offline room), stdout may still have data
        if stdout:
            try:
                data = json.loads(stdout)
            except Exception:
                data = {}
        else:
            data = {}

        if not isinstance(data, dict):
            data = {}
        check_status, check_message = live_probe_status(url, data, proc.returncode, stderr)
        if (check_status == "unknown" and platform_key(url) == "tiktok"
                and not extractor_viewer_refusal(stderr)
                and "declined the automated live check" not in (check_message or "")):
            fallback = await _probe_tiktok_streamlink(url, proxy, cookie_path)
            if fallback:
                return {**fallback, "display_name": url_username, "username": url_username,
                        "avatar": "", "thumbnail": "", "_lookup_error": fallback.get("live_check_status") == "unknown"}
        thumbnails = data.get("thumbnails") or []
        thumbnail  = data.get("thumbnail") or (thumbnails[-1]["url"] if thumbnails else "")
        avatar = ""
        for t in reversed(thumbnails):
            tid = (t.get("id") or "").lower()
            if "avatar" in tid or "profile" in tid:
                avatar = t.get("url", "")
                break
        if not avatar and not HARDENED:
            avatar = await _try_scrape_avatar(url)

        # Prefer yt-dlp data, fall back to URL-parsed username
        yt_name = data.get("uploader") or data.get("channel") or data.get("creator") or ""
        yt_user = data.get("uploader_id") or data.get("channel_id") or ""

        display_name = yt_name or url_username
        username     = yt_user or url_username

        return {
            "display_name": display_name,
            "username":     username,
            "avatar":       avatar,
            "thumbnail":    thumbnail,
            "is_live":      check_status == "live",
            "live_check_status": check_status,
            "live_check_message": check_message,
            "live_check_source": "yt-dlp",
            **({"live_check_refused": True, "live_check_refusal": extractor_viewer_refusal(stderr)}
               if check_status == "unknown" and platform_key(url) == "tiktok"
               and "declined the automated live check" in (check_message or "") else {}),
            "capture_engine": "yt-dlp" if check_status == "live" else None,
            "_lookup_error": check_status == "unknown",
            "viewer_count": viewer_count(data.get("concurrent_view_count")),
            "stream_title": (data.get("title") or "").strip(),
        }
    except Exception:
        # Total failure — still return URL-derived name so card isn't blank
        if url_username:
            return {
                "display_name": url_username,
                "username":     url_username,
                "avatar":       "",
                "thumbnail":    "",
                "is_live":      False,
                "_lookup_error": True,
                "live_check_status": "unknown",
                "live_check_message": "Metadata check could not complete. Automatic checks will continue.",
                "stream_title": "",
            }
        return {}
    finally:
        if proc is not None and proc.returncode is None:
            _kill_proc(proc.pid, force=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except (asyncio.TimeoutError, OSError):
                pass


async def _try_scrape_avatar(url: str) -> str:
    try:
        async with _proc_semaphore:
            proc = await asyncio.create_subprocess_exec(
                "curl", "-sL", "--max-time", "10", "-A",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                " (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        if not stdout:
            return ""
        html = stdout.decode("utf-8", errors="replace")
        for pat in (r'"avatarLarger"\s*:\s*"([^"]+)"',
                    r'"avatarMedium"\s*:\s*"([^"]+)"',
                    r'"avatarThumb"\s*:\s*"([^"]+)"'):
            m = re.search(pat, html)
            if m:
                return m.group(1).replace(r'\u002F', '/')
        m = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\'>]+)["\']',
            html, re.I,
        )
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


async def _check_chaturbate_live(url: str, proxy: str = "") -> Optional[bool]:
    """Scrape Chaturbate page directly — returns True/False/None (None = inconclusive)."""
    try:
        curl_cmd = [
            "curl", "-sL", "--max-time", "10", "-A",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        ]
        if proxy:
            curl_cmd += ["--proxy", proxy]
        curl_cmd.append(url)
        async with _proc_semaphore:
            proc = await asyncio.create_subprocess_exec(
                *curl_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        if not stdout:
            return None
        html = stdout.decode("utf-8", errors="replace")
        # Chaturbate embeds room status in the page
        if '"room_status": "public"' in html or '"room_status":"public"' in html:
            return True
        if 'offline' in html.lower() and 'room_status' in html:
            return False
        return None
    except Exception:
        return None


async def check_is_live(url: str, proxy: str = "", cookies_file: str = "") -> bool:
    return (await probe_live(url, proxy, cookies_file))["is_live"]


async def probe_live(url: str, proxy: str = "", cookies_file: str = "", *, allow_fallback: bool = True,
                     viewer_only: bool = False, room_id: str | None = None, monitor: bool = False,
                     handoff: bool = False) -> dict:
    """Use normal supported extractors; distinguish unknown from offline."""
    proxy = _effective_proxy(proxy)
    evidence = {}
    with (_cookie_snapshot(url, cookies_file, evidence=evidence) as cookie_path,
          viewer_probe_diagnostics(viewer_only and platform_key(url) == "tiktok")):
        try:
            result = await _probe_live_with_cookie(url, proxy, cookie_path, allow_fallback=allow_fallback,
                                                   viewer_only=viewer_only, room_id=room_id, monitor=monitor, handoff=handoff)
        except BigoLoginRequired:
            _note_platform_probe(evidence, viewer_only, "login_required")
            raise
        except Exception:
            _note_platform_probe(evidence, viewer_only, "unverified")
            raise
        status = ("access_refused" if result.get("viewer_status") == "access_refused" or result.get("live_check_refused") else
                  "metadata_received" if result.get("is_live") or result.get("live_check_status") == "offline" else
                  "unverified")
        _note_platform_probe(evidence, viewer_only, status, result.get("viewer_refusal") or result.get("live_check_refusal"))
        note_viewer_observation(result)
        return result


def _note_platform_probe(evidence, viewer_only, status, refusal=None):
    if not evidence:
        return
    try:
        path = _cookie_path(_platform_cookie_name(evidence["platform"]))
        if not path or _cookie_revision(path.stat()) != evidence["revision"]:
            return
    except (OSError, ValueError):
        return
    detail = None
    if status == "access_refused":
        try:
            detail = validate_viewer_refusal(refusal)
        except ValueError:
            pass
    _platform_probe_evidence[(evidence["platform"], "viewer" if viewer_only else "monitor")] = {
        "revision": evidence["revision"], "status": status, "checked_at": time.time(), "refusal": detail}


async def _probe_live_with_cookie(url, proxy, cookie_path, *, allow_fallback, viewer_only, room_id, monitor=False, handoff=False):
    request = capture_policy.ProbeRequest(url, proxy, cookie_path, allow_fallback,
        viewer_only, room_id, monitor, handoff)
    return await capture_policy.dispatch_probe(request, is_bigo=is_bigo_url,
        bigo=_probe_bigo_observation, tiktok=_probe_tiktok_observation, other=_probe_other_observation)


async def _probe_bigo_observation(request: capture_policy.ProbeRequest):
    url, proxy, cookie_path, viewer_only = request.url, request.proxy, request.cookie_path, request.viewer_only
    info = await _bigo_info(url, proxy, cookie_path)
    if info.get("alive") and not info.get("hls_src") and not viewer_only:
        raise BigoError("BIGO live room returned no HLS stream")
    live = bool(info.get("alive") and (viewer_only or info.get("hls_src")))
    return {"is_live": live, "viewer_count": viewer_count(info.get("concurrent_view_count")) if live else None, "observed_at": time.time(),
            "viewer_source": "bigo-room", "room_id": str(info.get("room_id") or ""),
            "stream_title": info.get("stream_title"), "_bigo_resolution": None if viewer_only else _bigo_resolution(url, proxy, cookie_path, info)}



async def _probe_other_observation(request: capture_policy.ProbeRequest):
    url, proxy = request.url, request.proxy
    if not HARDENED and re.search(r"chaturbate\.com", url, re.I):
        result = await _check_chaturbate_live(url, proxy=proxy)
        if result is not None:
            return {"is_live": result, "viewer_count": None, "observed_at": time.time()}
    return await _extractor_observation(request, None)


async def _probe_tiktok_observation(request: capture_policy.ProbeRequest):
    url, proxy, cookie_path, room_id = request.url, request.proxy, request.cookie_path, request.room_id
    direct = None
    if request.viewer_only:
        direct = await probe_tiktok_viewers(url, proxy, cookie_path, room_id=room_id, timeout=12)
        # A verified live room is usable for engagement even without a viewer count.
        if (direct.get("viewer_status") == "access_refused"
                or direct.get("viewer_count") is not None
                or direct.get("live_check_status") == "offline"
                or direct.get("verified_room_observed_at") is not None):
            return direct
        alternate = await probe_tiktok_user_room(url, proxy, cookie_path, room_id=room_id or direct.get("room_id"))
        if alternate.get("viewer_status") in ("access_refused", "room_changed"):
            # A confirmed room change must not trigger another extractor for the old recording.
            return alternate
        if alternate.get("viewer_count") is not None or alternate.get("live_check_status") == "offline":
            if (alternate.get("is_live") and direct.get("is_live") and direct.get("room_id") == alternate.get("room_id") and direct.get("like_total") is not None):
                alternate.update(like_total=direct["like_total"],like_field=direct.get("like_field"),like_observed_at=direct.get("like_observed_at"))
            return alternate
        if alternate.get("is_live") and (not direct.get("is_live") or (
                direct.get("room_id") == alternate.get("room_id") and
                alternate.get("verified_room_observed_at") is not None)):
            # Preserve independent room evidence without dropping a measured like total.
            if direct.get("is_live") and direct.get("room_id") == alternate.get("room_id") and direct.get("like_total") is not None:
                alternate.update(like_total=direct["like_total"],like_field=direct.get("like_field"),like_observed_at=direct.get("like_observed_at"))
            direct = alternate
    return await _extractor_observation(request, direct)


async def _extractor_observation(request: capture_policy.ProbeRequest, direct):
    url, proxy, cookie_path, room_id = request.url, request.proxy, request.cookie_path, request.room_id
    allow_fallback, viewer_only, monitor, handoff = request.allow_fallback, request.viewer_only, request.monitor, request.handoff
    cmd = ["yt-dlp", "--dump-single-json", "--skip-download",
           "--socket-timeout", "8" if viewer_only else "20", "--playlist-items", "1"]
    if viewer_only:
        # Obtain metadata even when no video formats can be resolved.
        cmd += ["--ignore-no-formats-error", "--retries", "0", "--extractor-retries", "0"]
    cmd += [*_yt_dlp_options(proxy, cookie_path), "--", url]
    proc = None
    data = None
    status, message = "unknown", "Live check could not complete. Automatic checks will continue."
    tiktok_viewers = viewer_only and platform_key(url) == "tiktok"
    refusal = None
    live_refused = False
    live_refusal = None
    if tiktok_viewers:
        started_at, started = time.time(), time.monotonic()
    try:
        # Viewer-only calls already own a dedicated bounded slot.
        async with (nullcontext() if viewer_only else _monitor_probe_slots if monitor else _proc_semaphore):
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE, **_subprocess_kwargs())
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15 if viewer_only else 35)
        try:
            data = json.loads(stdout) if stdout and proc.returncode == 0 else None
        except (ValueError, TypeError):
            data = None
        status, message = live_probe_status(url, data, proc.returncode, stderr)
        live_refusal = extractor_viewer_refusal(stderr) if proc.returncode != 0 and platform_key(url) == "tiktok" else None
        live_refused = bool(live_refusal) or (proc.returncode != 0 and platform_key(url) == "tiktok"
            and message is not None and "declined the automated live check" in message)
        if tiktok_viewers and live_refused:
            refusal = live_refusal or {"origin": "unknown", "stage": "extractor", "status": None}
            if refusal:
                # An explicit refusal is terminal even if an earlier probe
                # returned usable room identity but no count.
                return {"is_live": False, "viewer_count": None, "observed_at": time.time(),
                        "live_check_status": "unknown", "viewer_status": "access_refused",
                        "viewer_source": "yt-dlp", "viewer_refusal": refusal, "room_id": room_id}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Live probe failed: %s", type(exc).__name__)
    finally:
        if proc is not None and proc.returncode is None:
            _kill_proc(proc.pid, force=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except (asyncio.TimeoutError, OSError):
                pass
        if tiktok_viewers:
            note_viewer_extractor(started_at, started, proc, status, refusal)
    if status == "unknown" and allow_fallback and not live_refused and platform_key(url) == "tiktok":
        fallback = await _probe_tiktok_streamlink(url, proxy, cookie_path, monitor=monitor, handoff=handoff)
        if fallback:
            return fallback
    live = status == "live"
    count = viewer_count(data.get("concurrent_view_count")) if live else None
    if status != "offline" and direct and direct.get("is_live") and (count is None or (direct.get("room_id") and str(data.get("id") or "") != direct["room_id"])):
        return direct
    return {"is_live": live, "viewer_count": count,
            "observed_at": time.time(), "live_check_status": status, "live_check_message": message,
            **({"live_check_refused": True, "live_check_refusal": live_refusal} if live_refused else {}),
            "live_check_source": "yt-dlp",
            "capture_engine": "yt-dlp" if live else None, "viewer_source": "yt-dlp",
            "room_id": str(data.get("id") or "") if live and platform_key(url) == "tiktok" else "",
            "verified_room_observed_at": direct.get("verified_room_observed_at") if direct and live and direct.get("room_id") == str(data.get("id") or "") else None,
            "like_total": direct.get("like_total") if direct and live and direct.get("room_id") == str(data.get("id") or "") else None,
            "like_field": direct.get("like_field") if direct else None,
            "like_observed_at": direct.get("like_observed_at") if direct else None}


def _remember_capture_engine(ch: dict, info: dict):
    engine = info.get("capture_engine")
    if info.get("is_live") and engine in ("yt-dlp", "streamlink"):
        ch["capture_engine"] = engine
        ch["engine_checked_at"] = time.time()
    else:
        ch.pop("capture_engine", None)
        ch.pop("engine_checked_at", None)


def _set_channel_viewers(ch: dict, count, observed_at: float, *, source: str | None = None):
    # Ignore out-of-order observations from concurrent metadata requests.
    if observed_at < (ch.get("viewer_checked_at") or 0):
        return
    ch["viewer_count"] = viewer_count(count)
    ch["viewer_checked_at"] = observed_at
    if ch["viewer_count"] is not None and source:
        ch["viewer_source"] = source
    else:
        ch.pop("viewer_source", None)


def _public_viewer_refusal(rec):
    if not _viewer_access_refused(rec):
        return None
    try:
        return validate_viewer_refusal(rec.get("viewer_refusal"))
    except ValueError:
        return None


def _viewer_access_refused(rec):
    # The refusal diagnostic is also a per-recording latch. A new recording
    # starts with an independent history; don't keep probing a refused one.
    return bool((rec.get("viewer_miss_reasons") or {}).get("access_refused"))


async def _sample_recording_viewers(ch_id: str, rec_id: str):
    ch = channels.get(ch_id)
    rec = recordings.get(rec_id)
    if not ch or not rec or not rec.get("media_started_at"):
        return
    url = rec.get("url") or ch["url"]

    def current():
        return (channels.get(ch_id) is ch and ch.get("url") == url
                and ch.get("recording_id") == rec_id and recordings.get(rec_id) is rec
                and rec.get("status") == "recording" and not rec.get("stopping"))

    def media_fresh():
        last_media = rec.get("last_media_at")
        return not last_media or time.time() - last_media <= max(60, SAMPLE_INTERVAL * 2)

    def record_miss(reason, observed_at=None):
        _set_channel_viewers(ch, None, observed_at if observed_at is not None else time.time())
        rec["viewer_attempts"] = rec.get("viewer_attempts", 0) + 1
        rec["viewer_misses"] = rec.get("viewer_misses", 0) + 1
        reasons = rec.setdefault("viewer_miss_reasons", {})
        reasons[reason] = reasons.get(reason, 0) + 1
        _save_state()

    if not current() or _viewer_access_refused(rec) or (rec.get("viewer_miss_reasons") or {}).get("offline"):
        return
    rec["_viewer_probe_at"] = time.monotonic()
    if not media_fresh():
        record_miss("media_stalled")
        return
    try:
        if HARDENED:
            approved_url(url)
        try:
            await asyncio.wait_for(_viewer_slots.acquire(), timeout=_VIEWER_QUEUE_TIMEOUT)
        except asyncio.TimeoutError:
            if current() and not _viewer_access_refused(rec):
                record_miss("queue_busy")
            return
        try:
            if not current() or _viewer_access_refused(rec) or (rec.get("viewer_miss_reasons") or {}).get("offline"):
                return
            if not media_fresh():
                record_miss("media_stalled")
                return
            info = await probe_live(url, proxy=ch.get("proxy") or settings.get("proxy", ""),
                                    cookies_file=ch.get("cookies_file", ""), allow_fallback=False,
                                    viewer_only=True, room_id=rec.get("viewer_room_id"))
        finally:
            _viewer_slots.release()
    except Exception as exc:
        if current() and not _viewer_access_refused(rec):
            record_miss("provider_error")
        logger.debug("Viewer sample unavailable for channel %s: %s", ch_id, type(exc).__name__)
        return
    # Never attribute an old response to a different recording or room.
    if not current() or _viewer_access_refused(rec):
        return
    observed_at = info["observed_at"]
    if info.get("viewer_status") == "access_refused" or info.get("live_check_refused"):
        try:
            rec["viewer_refusal"] = validate_viewer_refusal(info.get("viewer_refusal") or info.get("live_check_refusal"))
        except ValueError:
            pass
        record_miss("access_refused", observed_at)
        return
    if info.get("viewer_status") == "room_changed":
        # An explicit mismatch is terminal for engagement even without a stored room ID.
        record_miss("room_changed", observed_at)
        return
    if info.get("live_check_status") == "offline":
        # A confirmed ended room supersedes older positive room evidence.
        # Do not stop the media process: buffered video may still be arriving.
        rec.pop("_verified_room_observation",None)
        record_miss("offline",observed_at)
        return
    if not media_fresh():
        record_miss("media_stalled", observed_at)
        return
    count = viewer_count(info.get("viewer_count")) if info.get("is_live") else None
    room = str(info.get("room_id") or "")
    if rec.get("viewer_room_id") and room != rec["viewer_room_id"]:
        record_miss("room_changed" if room else "room_unverified", observed_at)
        return
    if info.get("is_live") and platform_key(url) == "tiktok" and room:
        # A verified live room is not an audience sample; keep evidence separate.
        verified_at = info.get("verified_room_observed_at")
        now = time.time()
        if (re.fullmatch(r"[1-9][0-9]{0,29}", room) and type(verified_at) in (int, float)
                and rec["media_started_at"] <= verified_at <= now and now - verified_at <= 90):
            rec["viewer_room_id"] = room
            rec["_verified_room_observation"] = (room, verified_at)
        if add_like_sample(rec, info.get("like_total"), info.get("like_observed_at"), room, field=info.get("like_field") or "like_count"):
            rec["viewer_room_id"] = room
    if count is None:
        reason = "count_unavailable" if info.get("is_live") else (
            "offline" if info.get("live_check_status") == "offline" else "provider_unverified")
        record_miss(reason, observed_at)
        return
    if not add_viewer_sample(rec, count, observed_at, source=info.get("viewer_source"), room_id=room):
        record_miss("invalid_observation", observed_at)
        return
    if room:
        rec["viewer_room_id"] = room
    rec["viewer_attempts"] = rec.get("viewer_attempts", 0) + 1
    ch["is_live"] = True
    ch["live_check_status"] = "live"
    ch["live_check_message"] = None
    ch["last_checked"] = observed_at
    _set_channel_viewers(ch, count, observed_at, source=info.get("viewer_source"))
    _save_state()


def _viewer_probe_interval(rec):
    """Reduce redundant metadata reads only while an admitted feed is healthy.

    Independent evidence still expires after 90s. Never extend that lease,
    admit another connection, or restart a refused recording.
    """
    base=rec.get("viewer_target_interval_seconds",SAMPLE_INTERVAL)
    if (os.environ.get("STREAMREC_SIGNER_PUSH_FIRST")!="1"
            or os.environ.get("STREAMREC_SIGNER_DETAILS")!="1"
            or not _signer_target(rec)):
        return base
    rid=rec.get("id")
    task=(_signer_slots or {}).get(rid)
    if task is None or task.done() or _signer_states.get(rid)!="receiving":
        return base
    now=time.time()
    accepted=_signer_last_accepted.get(rid)
    if type(accepted) not in (int,float) or not 0<=now-accepted<=30:
        return base
    # Only a persisted, same-room wire measurement justifies reducing
    # independent viewer sampling. It remains provisional, not admission
    # evidence or an actual concurrent viewer observation.
    samples=rec.get("signer_room_user_samples",[])
    if not samples:
        return base
    latest=samples[-1]
    if (latest.get("source")!="local_signer.room_user_total"
            or latest.get("room_id")!=rec.get("viewer_room_id")
            or not 0<=now-(rec["media_started_at"]+latest["seconds"])<=60):
        return base
    return max(base,45)


async def _viewer_monitor():
    # A slow provider must not hold every other channel hostage. Keep at most
    # one outstanding probe per channel, and cancel/drain on shutdown.
    pending = {}
    try:
        while True:
            _operations.pulse("viewer_monitor")
            for cid, task in list(pending.items()):
                if task.done():
                    pending.pop(cid)
                    if not task.cancelled() and task.exception():
                        logger.warning("Viewer probe task failed: %s", type(task.exception()).__name__)
            for cid, ch in list(channels.items()):
                rid = ch.get("recording_id")
                rec = recordings.get(rid, {})
                if (cid not in pending and rec.get("status") == "recording"
                        and not rec.get("stopping") and rec.get("media_started_at")
                        and not _viewer_access_refused(rec)
                        and not (rec.get("viewer_miss_reasons") or {}).get("offline")
                        and time.monotonic() - rec.get("_viewer_probe_at", -SAMPLE_INTERVAL) >= _viewer_probe_interval(rec)):
                    if _viewer_probe_interval(rec)>rec.get("viewer_target_interval_seconds",SAMPLE_INTERVAL):
                        rec["viewer_adaptive_sampling"]=True
                    pending[cid] = asyncio.create_task(_sample_recording_viewers(cid, rid))
            await asyncio.sleep(min(5, SAMPLE_INTERVAL))
    finally:
        for task in pending.values():
            task.cancel()
        await asyncio.gather(*pending.values(), return_exceptions=True)


# ── Recording ─────────────────────────────────────────────────────────────────

def _reserve_bytes():
    return max(0, int(settings.get("minimum_free_gib", 0))) * 1024**3


def _space_available(extra=0):
    reserve = _reserve_bytes()
    try:
        # A zero configured reserve does not authorize starting on a full
        # or inaccessible filesystem.
        return shutil.disk_usage(RECORDINGS_DIR).free >= max(1, reserve + max(0, extra))
    except OSError:
        return False


async def _finish_owned_task(task, *, propagate_cancel=False):
    """Do not abandon an acquisition or reap task on repeated cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled and propagate_cancel:
        raise asyncio.CancelledError
    return result


async def _kill_media_process(proc):
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await _finish_owned_task(asyncio.create_task(proc.wait()), propagate_cancel=True)


async def _spawn_media_process(*args, **kwargs):
    task = asyncio.create_task(asyncio.create_subprocess_exec(*args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            proc = await _finish_owned_task(task)
        except OSError:
            raise asyncio.CancelledError from None
        await _kill_media_process(proc)
        raise


async def _wait_media_process(proc, timeout):
    """Always terminate and reap a timed-out or cancelled FFmpeg child."""
    try:
        return await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await _kill_media_process(proc)
        raise


_CAPTURE_STOP_GRACE = 10.0
_CAPTURE_START_TIMEOUT = 300
_CAPTURE_HANDOFF_TIMEOUT = 15
_CAPTURE_STORAGE_RECHECK = 30
_CAPTURE_DIAGNOSTIC_LIMIT = 8192


async def _capture_output_lines(stdout):
    """Consume CR and LF diagnostics without StreamReader.readline limits.

    FFmpeg emits CR-only progress for long periods. A single malformed or
    oversized diagnostic must not terminate a healthy capture or retain
    unbounded log memory. Discard it until the next delimiter.
    """
    async def chunks():
        if isinstance(stdout, asyncio.StreamReader):
            while data := await stdout.read(8192):
                yield data
        else:
            # Synthetic capture-process adapters may expose an async iterable.
            async for data in stdout:
                for offset in range(0, len(data), 8192):
                    yield data[offset:offset + 8192]

    pending = bytearray()
    dropping = False
    async for data in chunks():
        start = 0
        for marker in re.finditer(rb"[\r\n]", data):
            end = marker.start()
            if not dropping:
                if len(pending) + end - start > _CAPTURE_DIAGNOSTIC_LIMIT:
                    yield "[StreamRec] Oversized recorder diagnostic omitted"
                else:
                    pending.extend(data[start:end])
                    if pending:
                        yield pending.decode("utf-8", errors="replace")
            pending.clear()
            dropping = False
            start = marker.end()
        if not dropping:
            if len(pending) + len(data) - start > _CAPTURE_DIAGNOSTIC_LIMIT:
                pending.clear()
                dropping = True
                yield "[StreamRec] Oversized recorder diagnostic omitted"
            else:
                pending.extend(data[start:])
        # A buffered read (and an async-generator yield) need not suspend.
        # Give the storage, startup and stop watchdogs a turn even if the
        # child continuously supplies diagnostics faster than we drain them.
        await asyncio.sleep(0)
    if pending and not dropping:
        yield pending.decode("utf-8", errors="replace")


def _capture_watchdog_action(idle, seen_media, auto_stop, pi_mode):
    stall = 240 if pi_mode else 120
    # Keep the configured established-stream policy unchanged. A child that
    # has never produced media must eventually release its channel for a
    # fresh live check, even with infinite extractor retries.
    if not seen_media and idle >= _CAPTURE_START_TIMEOUT * (2 if pi_mode else 1):
        return "startup_timeout"
    if auto_stop and idle >= stall:
        return "stalled"
    return None


def _note_storage_block(ch_id, ch):
    if channels.get(ch_id) is not ch:
        return
    state = _monitor_state(ch_id, ch)
    state["storage_blocked"] = True
    state["storage_retry_until"] = time.monotonic() + _CAPTURE_STORAGE_RECHECK
    ch["live_check_message"] = "Recording paused: free disk space below recording reserve or recovery headroom"


def _storage_resume_headroom():
    # Modest hysteresis only after an automatic disk-pressure refusal/stop.
    # Manual admission retains the configured reserve policy.
    return max(64 * 1024**2, min(256 * 1024**2, _reserve_bytes() // 10))

_capture_shutdown = False


async def _reap_capture_process(proc, rec):
    """Do not retire the channel or journal until the child actually exits.

    A process stuck in OS I/O may survive even forced termination. Keep its
    ownership and visible stopping state while waiting without blocking the
    event loop. Application shutdown has its own bounded drain deadline.
    """
    if proc.returncode is not None:
        return
    previous = rec.get("status")
    # A second cancellation during cleanup must leave restart recovery an
    # active capture, not an apparently finished record with a live child.
    rec.update(status="recording", pid=proc.pid)
    _kill_proc(proc.pid, force=False)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        if proc.returncode is None:
            _kill_proc(proc.pid, force=True)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                rec["stopping"] = True
                rec.setdefault("log", []).append("[StreamRec] Recorder has not exited; retaining capture ownership until it is reaped")
                _save_state_sync(durable=True)
                await proc.wait()
    if proc.returncode is None:
        raise RuntimeError("Capture child exit was not confirmed")
    rec["status"] = previous


async def _watch_capture_stop(proc, rec):
    """Escalate a requested stop even if the recorder's stdout is silent.

    Do not release capture ownership here: only the recording task can reap
    its child and publish verified media. No signal after observed exit.
    """
    stop_seen = None
    while proc.returncode is None:
        if rec.get("stopping"):
            if stop_seen is None:
                stop_seen = time.monotonic()
            elif time.monotonic() - stop_seen >= _CAPTURE_STOP_GRACE:
                if proc.returncode is None:
                    rec.setdefault("log", []).append("[StreamRec] Recorder did not stop within grace period; terminating capture process tree")
                    _kill_proc(proc.pid, force=True)
                return
        await asyncio.sleep(0.25)


_finalizing_ids = set()
_clip_busy = set()
_transcription_busy = set()
_transcription_task = None
_metadata_backfill_busy = set()


def _capture_capacity_available():
    if not _CAPTURE_LIMIT:
        return True
    # Count scheduled starts, confirmed active pointers and unreleased finalizers.
    # Do not scan the entire historical recording library to admit one channel.
    owned = _capture_admissions | _finalizing_ids
    active = {rid for ch in channels.values() if (rid := ch.get("recording_id")) and
              recordings.get(rid, {}).get("status") in ("starting", "recording")}
    return len(owned | active) < _CAPTURE_LIMIT


async def _start_recording_for_channel(ch_id: str, *, bigo_resolution: _BigoResolution | None = None,
                                       streamlink_resolution: _StreamlinkResolution | None = None,
                                       automatic: bool = False, expected_channel: dict | None = None,
                                       expected_generation: int | None = None,
                                       expected_capture_attempt: str | None = None,
                                       expected_observation: object | None = None,
                                       retry_attempt: int = 0) -> Optional[str]:
    # Per-channel lock prevents double-recording from concurrent calls
    lock = _get_recording_lock(ch_id)
    async with lock:
        if _maintenance_enabled() or _capture_shutdown or _state_load_failed:
            return None
        ch = channels.get(ch_id)
        if not ch:
            return None
        if automatic and (not _automatic_capture_allowed(ch_id, ch)
                          or (expected_channel is not None and ch is not expected_channel)
                          or (expected_generation is not None and _maintenance_state["generation"] != expected_generation)):
            return None
        if expected_capture_attempt is not None and _monitor_state(ch_id, ch).get("capture_attempt") != expected_capture_attempt:
            return None
        existing = ch.get("recording_id")
        if existing and existing in recordings:
            return None
        state = _monitor_state(ch_id, ch)
        if state.get("orphan_writer_hold") or not _capture_capacity_available():
            return None
        if expected_observation is not None and state["observation_token"] is not expected_observation:
            return None
        extra = _storage_resume_headroom() if automatic and state.get("storage_blocked") else 0
        if not _space_available(extra):
            _note_storage_block(ch_id, ch)
            return None
        state.update(storage_blocked=False, storage_retry_until=0)
        rec_id = str(uuid.uuid4())[:8]
        while rec_id in recordings:
            rec_id = str(uuid.uuid4())[:8]
        recordings[rec_id] = {
            "id": rec_id, "channel_id": ch_id,
            "url": ch["url"], "platform": ch["platform"],
            "account_display_name": ch.get("display_name") or ch.get("username"),
            "account_username": ch.get("username"),
            "quality": ch.get("quality") or settings["default_quality"],
            "format":  ch.get("format")  or settings["default_format"],
            "status": "starting", "created_at": time.time(),
            "started_at": None, "ended_at": None,
            "bytes": 0, "speed": None,
            "filepath": None, "filename": None,
            "log": [], "stopping": False, "auto": automatic,
            "is_favorite": False,
            "viewer_samples": [],
            "viewer_attempts": 0, "viewer_misses": 0,
            "viewer_target_interval_seconds": min(15, SAMPLE_INTERVAL) if platform_key(ch["url"]) == "tiktok" else SAMPLE_INTERVAL,
        }
        channels[ch_id]["recording_id"] = rec_id
        if retry_attempt:
            recordings[rec_id]["_retry_attempt"] = retry_attempt
        state.update(capture_attempt=rec_id, observation_token=object())
        # There is no await between capacity check and registration. A child
        # remains counted if the channel is removed while its process is exiting.
        _capture_admissions.add(rec_id)
        task = asyncio.create_task(run_recording(rec_id, bigo_resolution=bigo_resolution, streamlink_resolution=streamlink_resolution))
        task.add_done_callback(lambda _: _capture_admissions.discard(rec_id))
        return rec_id


async def run_recording(rec_id: str, *, bigo_resolution: _BigoResolution | None = None,
                        streamlink_resolution: _StreamlinkResolution | None = None):
    try:
        rec = recordings[rec_id]
        ch = channels.get(rec["channel_id"], {})
        with _cookie_snapshot(rec["url"], ch.get("cookies_file", "")) as cookie_path:
            await _run_recording(rec_id, cookie_path, bigo_resolution=bigo_resolution, streamlink_resolution=streamlink_resolution)
    except asyncio.CancelledError:
        # Cancellation during provider resolution precedes _run_recording's
        # child/finalizer try block. Retire only a not-yet-spawned attempt.
        rec = recordings.get(rec_id)
        if rec is not None and rec.get("status") in ("starting", "recording") and not rec.get("pid") and not rec.get("capture_journal"):
            rec.update(status="completed" if rec.get("stopping") else "error", ended_at=time.time())
            if not rec.get("stopping"):
                rec["error"] = "Recording startup cancelled"
            ch = channels.get(rec.get("channel_id"), {})
            if ch.get("recording_id") == rec_id:
                ch["recording_id"] = None
            _save_state()
        raise
    except Exception as exc:
        rec = recordings.get(rec_id)
        if rec is None:
            return
        if rec.get("pid") and rec.get("capture_journal"):
            # An exception during reaping is not proof of child exit. Leave
            # the journal and ownership intact for recovery, not a new start.
            rec.update(status="recording", stopping=True)
            _save_state()
            logger.exception("Capture cleanup failed before child exit was confirmed")
            return
        rec["status"] = "error"
        rec["ended_at"] = time.time()
        rec["error"] = str(exc)
        rec.setdefault("log", []).append(f"[StreamRec] Recording failed: {exc}")
        ch = channels.get(rec.get("channel_id"), {})
        if ch.get("recording_id") == rec_id:
            _monitor_note_capture_end(rec.get("channel_id"), ch, rec)
            ch["recording_id"] = None
        _save_state()
        logger.exception("Recording %s failed before cleanup", rec_id)
    finally:
        _finalizing_ids.discard(rec_id)


def _capture_file_info(path, *, allow_links=False):
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and (allow_links or info.st_nlink == 1) and info.st_size > 0:
            return [info.st_dev, info.st_ino], info.st_size
    except OSError:
        pass
    return None


def _capture_file_matches(path, identity, *, allow_links=False):
    info = _capture_file_info(path, allow_links=allow_links)
    return info is not None and info[0] == identity


def _capture_publication_targets(path):
    return (path.parent.parent / path.name,
            path.parent.parent / (path.stem + "-recovered" + path.suffix))


def _capture_recovery_links_ok(path, identity):
    # A second link is admissible only at an exact, deterministic publication
    # target, e.g. after a crash between link creation and SQLite commit.
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and [info.st_dev, info.st_ino] == identity
                and (info.st_nlink == 1 or (info.st_nlink == 2 and any(
            _capture_file_matches(target, identity, allow_links=True)
            for target in _capture_publication_targets(path)))))
    except OSError:
        return False


def _publish_staged_capture(rid, journal, source, identity, *, expected_bytes=None):
    if _capture_workspace(journal, rid) != source.parent:
        raise OSError("Capture workspace changed")
    targets = _capture_publication_targets(source)
    proof = {"workspace_identity": journal["workspace_identity"], "expected_bytes": expected_bytes}
    for target in targets:
        if _capture_file_matches(target, identity, allow_links=True):
            return target, publish_recovered_capture(source, identity, target, **proof)
    for target in targets:
        try:
            return target, publish_recovered_capture(source, identity, target, **proof)
        except FileExistsError:
            continue
    raise FileExistsError("Capture publication names are occupied")


def _cleanup_published_stage(rec, source, identity, journal):
    """Retire only the verified source after both durable index copies exist."""
    try:
        target = Path(rec["filepath"])
        if (_capture_workspace(journal, rec["id"]) != source.parent
                or target not in _capture_publication_targets(source)
                or not _capture_file_matches(target, identity, allow_links=True)
                or not _capture_file_matches(source, identity, allow_links=True)
                or source.lstat().st_nlink != 2):
            return
        from capture_evidence import retire_published_capture
        if not retire_published_capture(source, target, identity, journal["workspace_identity"], evidence_nonce=journal.get("evidence_nonce")):
            return
        source.parent.rmdir()
        rec.pop("capture_stage_review", None)
    except (OSError, ValueError, TypeError, KeyError):
        # Unknown artifacts are never recursively deleted.
        pass


def _capture_workspace(journal, rid):
    """Validate the journal's private namespace without scanning other paths."""
    try:
        if not isinstance(journal, dict) or type(journal.get("version")) is not int or journal["version"] != 1:
            return None
        workspace = Path(journal["workspace"])
        root = RECORDINGS_DIR.resolve()
        if (not workspace.is_absolute() or workspace.resolve(strict=True) != workspace
                or not workspace.is_relative_to(root) or not workspace.name.startswith(".capture-")):
            return None
        relative = workspace.relative_to(root)
        if len(relative.parts) != 4 or relative.parts[0] in ("cookies", "avatars"):
            return None
        stem = journal["stem"]
        if not isinstance(stem, str) or not re.fullmatch(r"[\w-]+", stem) or not stem.endswith("_" + rid):
            return None
        if journal.get("engine") not in ("bigo", "streamlink", "yt-dlp"):
            return None
        info = workspace.lstat()
        if not stat.S_ISDIR(info.st_mode) or [info.st_dev, info.st_ino] != journal["workspace_identity"]:
            return None
        if not IS_WINDOWS and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid()):
            return None
        return workspace
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None


def _recover_capture_journal(rid, rec):
    journal = rec.get("capture_journal")
    workspace = _capture_workspace(journal, rid)
    if workspace is None:
        return None
    if capture_policy.writer_condition(workspace, journal) not in ("legacy", "released"):
        # Never publish a possibly changing file or signal an old/reused PID.
        return None
    stem, engine = journal["stem"], journal["engine"]
    # A previously observed inode is stronger evidence than directory/name
    # alone. If it was replaced, never fall back to a different candidate.
    observed = rec.get("capture_path")
    identity = rec.get("capture_identity")
    try:
        if observed is not None or identity is not None:
            path = Path(observed)
            if path.parent != workspace or path.stem != stem or path.suffix.lower() not in MEDIA_SUFFIXES:
                return None
            info = _capture_file_info(path, allow_links=True)
            if not info or info[0] != identity:
                return None
        else:
            # Before first size poll, require an unambiguous exact-stem file.
            # Format fragments, directories, symlinks, hardlinks and empty
            # files are not sufficient ownership evidence.
            candidates = []
            for index, path in enumerate(workspace.iterdir()):
                if index >= _CAPTURE_REVIEW_MAX_ENTRIES:
                    return None
                if path.stem == stem and path.suffix.lower() in MEDIA_SUFFIXES:
                    candidates.append(path)
                    if len(candidates) > 1:
                        return None
            if len(candidates) != 1:
                return None
            path = candidates[0]
            info = _capture_file_info(path, allow_links=True)
            if not info:
                return None
        if not _capture_recovery_links_ok(path, info[0]):
            return None
        if engine in ("bigo", "streamlink") and path.name != stem + (".ts" if engine == "bigo" else ".flv"):
            return None
        if engine == "bigo" or "evidence_nonce" in journal:
            if "evidence_nonce" in journal:
                from capture_evidence import read_open_evidence
                opened = read_open_evidence(path, journal["evidence_nonce"], journal["workspace_identity"], allow_links=True)
            else:
                # Cycle 4 journals predate the child-written evidence.
                opened = journal.get("opened_identity")
            if opened != info[0] or (journal.get("opened_identity") is not None and journal["opened_identity"] != opened):
                return None
        return path, info[1], info[0]
    except (OSError, ValueError, TypeError):
        return None


def _persist_capture_journal(rec, workspace, stem, engine, *, require_evidence=False, writer_fd=None):
    info = workspace.lstat()
    journal = {"version": 1, "workspace": str(workspace),
               "workspace_identity": [info.st_dev, info.st_ino],
               "stem": stem, "engine": engine, "opened_identity": None}
    if writer_fd is not None:
        locked = os.fstat(writer_fd)
        if [locked.st_dev, locked.st_ino] != journal["workspace_identity"]:
            raise OSError("Capture guard no longer identifies its workspace")
        journal["writer_guard"] = capture_policy.WRITER_GUARD
    if engine == "bigo" or require_evidence:
        journal["evidence_nonce"] = secrets.token_hex(16)
    if _capture_workspace(journal, rec["id"]) != workspace:
        raise OSError("Invalid private capture workspace")
    # Make the directory entries durable before committing a journal that
    # refers to them. All ancestors within the recording root may be new.
    if not IS_WINDOWS:
        root = RECORDINGS_DIR.resolve()
        for directory in (workspace, *workspace.parents):
            fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            if directory == root:
                break
    rec["capture_journal"] = journal
    if not _save_state_sync(durable=True):
        rec.pop("capture_journal", None)
        raise OSError("Could not commit capture journal; recorder not started")
    return journal


def _capture_candidate(workspace, stem, preferred, *, exact=False):
    """Only consider regular media files in the private capture workspace."""
    if workspace.is_symlink() or not workspace.is_dir():
        return None
    if f".{preferred}" in MEDIA_SUFFIXES:
        preferred_path = workspace / f"{stem}.{preferred}"
        if _capture_file_info(preferred_path):
            return preferred_path
    if exact:
        return None
    try:
        candidates = [p for p in workspace.iterdir() if p.stem == stem and p.suffix.lower() in MEDIA_SUFFIXES and _capture_file_info(p)]
    except OSError:
        return None
    return candidates[0] if len(candidates) == 1 else None


def _publish_capture(source, identity, target):
    """Publish atomically without replacing an existing destination."""
    # Windows os.fsync uses _commit/FlushFileBuffers, which requires write access.
    # Open existing media without creating, truncating or writing to it.
    access = os.O_RDWR if IS_WINDOWS else os.O_RDONLY
    fd = os.open(source, access | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    directory_fd = None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size or [info.st_dev, info.st_ino] != identity:
            raise OSError("Capture source changed")
        original = (info.st_size, info.st_mtime_ns)
        if not IS_WINDOWS:
            directory_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            directory = os.fstat(directory_fd)
            if not stat.S_ISDIR(directory.st_mode):
                raise OSError("Capture destination changed")
        os.fsync(fd)
        if not _capture_file_matches(source, identity):
            raise OSError("Capture source changed")
        if not IS_WINDOWS and sys.platform.startswith("linux"):
            # Link the verified open inode, not a replaceable source pathname.
            os.link(f"/proc/self/fd/{fd}", target.name, dst_dir_fd=directory_fd, follow_symlinks=True)
        else:
            os.link(source, target, follow_symlinks=False)
        after = os.fstat(fd)
        if (after.st_nlink != 2 or (after.st_size, after.st_mtime_ns) != original
                or not _capture_file_matches(source, identity, allow_links=True)
                or not _capture_file_matches(target, identity, allow_links=True)):
            raise OSError("Capture source changed during publication")
        if directory_fd is not None:
            os.fsync(directory_fd)
            current = target.parent.lstat()
            if (current.st_dev, current.st_ino) != (directory.st_dev, directory.st_ino):
                raise OSError("Capture destination changed")
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(fd)


def _unlink_owned_capture(path, identity):
    if _capture_file_matches(path, identity, allow_links=True):
        path.unlink()


async def _remux_flv_stream(proc, source, stamp):
    # Keep acquisition and generator close serialized even on repeated cancellation.
    chunks = flv_avc_chunks(source, stamp)
    try:
        async with asyncio.timeout(REMUX_TIMEOUT):
            while True:
                read = asyncio.create_task(asyncio.to_thread(next, chunks, None))
                block = await _finish_owned_task(read, propagate_cancel=True)
                if block is None:
                    break
                proc.stdin.write(block)
                await proc.stdin.drain()
            proc.stdin.close()
            await proc.stdin.wait_closed()
            await proc.wait()
    except BaseException:
        await _kill_media_process(proc)
        raise
    finally:
        chunks.close()


async def _remux_owned_capture(source, identity, workspace, suffix, threads, *,
                               faststart=False, preserve_avc_config=False):
    """Use a fresh private output directory; never overwrite media paths."""
    if not _capture_file_matches(source, identity):
        return None
    try:
        output_dir = Path(tempfile.mkdtemp(prefix=".remux-", dir=workspace))
    except OSError:
        return None
    output = output_dir / (source.stem + suffix)
    try:
        async with _proc_semaphore:
            info = _capture_file_info(source)
            if info is None or info[0] != identity or not _space_available(info[1]):
                raise OSError("Remux source changed or free space is insufficient")
            codec = None
            pipe_avc = False
            if preserve_avc_config:
                codec = (await probe_media(source) or {}).get("video_codec")
                if codec is None:
                    raise OSError("Could not identify Streamlink video codec")
                if _capture_file_info(source) != info or not _space_available(info[1]):
                    raise OSError("Remux source changed or free space is insufficient after probe")
                pipe_avc = (codec == "h264" and source.suffix.lower() == ".flv"
                            and await needs_flv_avc_compatibility())
                if pipe_avc:
                    stamp = media_identity(source)
                # Probes await children. Check ownership and headroom again.
                if _capture_file_info(source) != info or not _space_available(info[1]):
                    raise OSError("Remux source changed or free space is insufficient after probe")
            cmd = ["ffmpeg", "-nostdin", "-n", "-protocol_whitelist", "pipe" if pipe_avc else "file"]
            if preserve_avc_config:
                cmd += ["-fflags", "+genpts+discardcorrupt"]
            cmd += ["-f", "flv", "-i", "pipe:0"] if pipe_avc else ["-i", str(source)]
            cmd += ["-c", "copy"]
            if codec == "h264":
                # Keep mid-stream parameter changes in-band.
                cmd += ["-bsf:v:0", "h264_mp4toannexb"]
                if suffix.lower() == ".mp4":
                    cmd += ["-tag:v:0", "avc3"]
            if faststart:
                cmd += ["-movflags", "+faststart"]
            cmd += ["-threads", threads, str(output)]
            proc = await _spawn_media_process(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                                              **({"stdin": asyncio.subprocess.PIPE} if pipe_avc else {}))
            if pipe_avc:
                await _remux_flv_stream(proc, source, stamp)
            else:
                await _wait_media_process(proc, REMUX_TIMEOUT)
            info = _capture_file_info(output)
            if proc.returncode == 0 and info:
                if preserve_avc_config:
                    # Even a successful FFmpeg exit can leave a container
                    # without usable video. Keep the original in that case.
                    metadata = await probe_media(output)
                    if (not metadata or not metadata.get("video_codec")
                            or media_duration(metadata.get("duration_seconds")) is None):
                        raise OSError("Remux output did not contain measurable video")
                if _capture_file_matches(output, info[0]) and _capture_file_matches(source, identity):
                    return output, info[0]
    except (OSError, ValueError, asyncio.TimeoutError):
        pass
    # A failed FFmpeg command cannot prove it created the output. Preserve
    # any leftover rather than deleting a file that may have caused -n to fail.
    try:
        output_dir.rmdir()
    except OSError:
        pass
    return None


async def _run_recording(rec_id: str, cookie_path: str = "", *, bigo_resolution: _BigoResolution | None = None,
                         streamlink_resolution: _StreamlinkResolution | None = None):
    rec = recordings[rec_id]
    ch  = channels.get(rec["channel_id"], {})
    def defer_start():
        if not (_maintenance_enabled() or _capture_shutdown or _state_load_failed):
            return False
        rec.update(status="error", ended_at=time.time(), error="Recording start deferred by maintenance drain")
        if ch.get("recording_id") == rec_id:
            ch["recording_id"] = None
        _save_state()
        return True

    def start_released():
        if not rec.get("stopping") and channels.get(rec["channel_id"]) is ch and ch.get("recording_id") == rec_id:
            return False
        rec.update(status="completed", ended_at=time.time())
        if ch.get("recording_id") == rec_id:
            ch["recording_id"] = None
        _save_state()
        return True

    if start_released() or defer_start():
        return
    quality      = rec.get("quality") or settings["default_quality"]
    fmt          = rec.get("format")  or settings["default_format"]
    url          = rec["url"]
    if HARDENED:
        url = approved_url(url)
    platform_raw = rec.get("platform") or "Unknown"
    platform     = platform_raw.lower()

    source_url = url
    capture_engine = "yt-dlp"
    resolved_video = None
    if platform_key(url) == "tiktok":
        proxy = _effective_proxy(ch.get("proxy") or settings.get("proxy", ""))
        handoff_allowed = _monitor_state(rec["channel_id"], ch).get("handoff_block_until", 0) <= time.monotonic()
        if handoff_allowed:
            resolved_video = _resolved_streamlink_video(streamlink_resolution, url, proxy, cookie_path, quality)
        if resolved_video is not None:
            capture_engine = "streamlink"
        elif ch.get("capture_engine") in ("yt-dlp", "streamlink") and time.time() - (ch.get("engine_checked_at") or 0) <= 75:
            capture_engine = ch["capture_engine"]
        else:
            result = await probe_live(url, proxy=ch.get("proxy") or settings.get("proxy", ""), cookies_file=ch.get("cookies_file", ""), handoff=True)
            if rec.get("stopping") or channels.get(rec["channel_id"]) is not ch or ch.get("recording_id") != rec_id:
                rec["status"] = "completed"
                rec["ended_at"] = time.time()
                if ch.get("recording_id") == rec_id:
                    ch["recording_id"] = None
                _save_state()
                return
            _remember_capture_engine(ch, result)
            if handoff_allowed:
                resolved_video = _resolved_streamlink_video(result.get("_streamlink_resolution"), url, proxy, cookie_path, quality)
            if not result.get("is_live") or result.get("capture_ready") is False:
                rec["status"] = "error"
                rec["ended_at"] = time.time()
                rec["live_check_status"] = result.get("live_check_status", "unknown")
                rec["capture_outcome"] = ("provider_refused" if result.get("live_check_refused")
                    else "verified_offline" if rec["live_check_status"] == "offline"
                    else "no_playable_media" if result.get("is_live") else "probe_unknown")
                if result.get("live_check_refused"):
                    _monitor_note_refusal(rec["channel_id"], ch)
                rec["error"] = result.get("live_check_message") or "No playable live stream found"
                rec["log"] = ["[StreamRec] " + rec["error"]]
                ch["recording_id"] = None
                ch["live_check_status"] = rec["live_check_status"]
                ch["live_check_message"] = result.get("live_check_message")
                ch["last_checked"] = time.time()
                _set_channel_viewers(ch, None, time.time())
                if not rec.get("stopping"):
                    _monitor_note_capture_end(rec["channel_id"], ch, rec)
                    _monitor_request_recheck(rec["channel_id"], ch)
                _save_state()
                return
            capture_engine = result.get("capture_engine") or "yt-dlp"
        # A successful yt-dlp metadata lookup does not guarantee its second
        # lookup at capture time will work. Prefer the independently available
        # Streamlink video path, while keeping yt-dlp for viewer sampling.
        if capture_engine == "yt-dlp":
            alternate = await _probe_tiktok_streamlink(url, proxy, cookie_path, handoff=True)
            if start_released():
                return
            if alternate and alternate.get("live_check_refused"):
                # A refusal is not a reason to try another engine.
                rec["capture_outcome"] = "provider_refused"
                _monitor_note_refusal(rec["channel_id"], ch)
                rec.update(status="error", ended_at=time.time(), live_check_status="unknown",
                           error=alternate["live_check_message"], log=["[StreamRec] " + alternate["live_check_message"]])
                if ch.get("recording_id") == rec_id:
                    ch.update(recording_id=None, live_check_status="unknown", live_check_message=rec["error"],
                              last_checked=time.time())
                    _remember_capture_engine(ch, alternate)
                _save_state()
                return
            if alternate and alternate.get("is_live") and alternate.get("capture_ready") is not False:
                capture_engine = "streamlink"
                _remember_capture_engine(ch, alternate)
                if handoff_allowed:
                    resolved_video = _resolved_streamlink_video(alternate.get("_streamlink_resolution"), url, proxy, cookie_path, quality)
        if rec.get("stopping") or channels.get(rec["channel_id"]) is not ch or ch.get("recording_id") != rec_id:
            rec["status"] = "completed"
            rec["ended_at"] = time.time()
            if ch.get("recording_id") == rec_id:
                ch["recording_id"] = None
            _save_state()
            return
    rec["capture_engine"] = capture_engine
    if platform == "bigo":
        rec["capture_engine"] = "bigo"
        bigo_proxy = _effective_proxy(ch.get("proxy") or settings.get("proxy", ""))
        status, message = "unknown", None
        probe_outcome = "probe_unknown"
        try:
            if _usable_bigo_resolution(bigo_resolution, url, bigo_proxy, cookie_path):
                bigo_info = bigo_resolution.info
            else:
                bigo_info = await _bigo_info(url, bigo_proxy, cookie_path)
            source_url = bigo_info.get("hls_src") or ""
            if not bigo_info.get("alive"):
                status, message = "offline", "BIGO reports the channel is currently offline."
            elif not source_url:
                raise BigoError("BIGO live room returned no HLS stream")
            else:
                status = "live"
        except Exception as e:
            message = _bigo_check_message(e)
            probe_outcome = ("session_required" if isinstance(e, BigoLoginRequired) else
                             "unavailable" if isinstance(e, BigoTransportError) else
                             "provider_refused" if isinstance(e, BigoVerificationError) else "probe_unknown")
            logger.warning("BIGO recording startup could not verify room %s: %s", rec["channel_id"], type(e).__name__)

        # The lookup can take several seconds. A stop, deletion or new recording
        # during that await must not be overwritten by this old startup task.
        if rec.get("stopping") or channels.get(rec["channel_id"]) is not ch or ch.get("recording_id") != rec_id:
            rec["status"] = "completed"
            rec["ended_at"] = time.time()
            if ch.get("recording_id") == rec_id:
                ch["recording_id"] = None
            _save_state()
            return
        ch["last_checked"] = time.time()
        ch["live_check_status"] = status
        ch["live_check_message"] = message if status == "unknown" else None
        if status != "unknown":
            ch["is_live"] = status == "live"
        if status != "live":
            rec["capture_outcome"] = "verified_offline" if status == "offline" else probe_outcome
            rec["status"] = "error"
            rec["ended_at"] = time.time()
            rec["live_check_status"] = status
            rec["error"] = message
            rec["log"] = [f"[StreamRec] {message}"]
            _monitor_note_capture_end(rec["channel_id"], ch, rec)
            ch["recording_id"] = None
            _set_channel_viewers(ch, None, time.time())
            _save_state()
            return
        if bigo_info.get("room_id"):
            rec["viewer_room_id"] = str(bigo_info["room_id"])
        if bigo_info.get("display_name"):
            ch["display_name"] = bigo_info["display_name"]
        if bigo_info.get("site_id"):
            ch["username"] = bigo_info["site_id"]
        if bigo_info.get("stream_title"):
            rec["stream_title"] = bigo_info["stream_title"]
            ch["stream_title"] = bigo_info["stream_title"]

    # Provider resolution can await. Recheck just before synchronous capture
    # preparation and spawn; once spawn is invoked, let that attempt finish.
    if start_released() or defer_start():
        return
    if not _space_available():
        rec.update(status="error", ended_at=time.time(), error="Free disk space below recording reserve", storage_stop=True)
        if ch.get("recording_id") == rec_id:
            _note_storage_block(rec["channel_id"], ch)
            ch["recording_id"] = None
        _save_state()
        return
    username     = ch.get("display_name") or ch.get("username") or rec_id
    safe_plat    = re.sub(r'[^\w\-]', '_', platform_raw)
    safe_user    = re.sub(r'[^\w\-]', '_', username)
    # Monotonic-safe timestamp: DST fall-back can repeat wall-clock times,
    # which would overwrite earlier recordings.
    now          = datetime.now(timezone.utc)
    date_str     = now.strftime("%Y-%m-%d")
    time_str     = now.strftime("%H-%M-%S")
    rec_dir      = RECORDINGS_DIR / safe_plat / safe_user / date_str
    stem         = f"{safe_user}_{date_str}_{time_str}_{rec_id}"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rec_id):
        raise ValueError("Invalid recording identity")
    if not rec_dir.resolve().is_relative_to(RECORDINGS_DIR.resolve()):
        raise ValueError("Capture directory is outside recordings")
    rec_dir = rec_dir.resolve()
    rec_dir.mkdir(parents=True, exist_ok=True)
    if any(rec_dir.glob(f"{stem}.*")):
        raise FileExistsError("Capture destination already exists")

    _no_live_from_start = (
        "twitch", "tiktok", "kick", "stripchat", "bigo", "pandalive",
        "chaturbate", "cam4", "myfreecams", "camsoda", "bongacams",
        "cammodels", "streamate", "flirt4free",
    )
    _cam_platforms = (
        "tiktok", "kick", "stripchat", "bigo", "pandalive",
        "chaturbate", "cam4", "myfreecams", "camsoda", "bongacams",
        "cammodels", "streamate", "flirt4free",
    )

    # Cam/HLS sites use numeric format IDs — "best" keyword alone fails.
    # Build a fallback chain that works for both cam sites and regular streams.
    _height_re = re.match(r'^(\d+)p?$', quality)
    if quality in ("best", ""):
        if platform in _cam_platforms:
            effective_quality = "bestvideo+bestaudio/best"
        else:
            effective_quality = "bestvideo+bestaudio/bestvideo/best"
    elif quality == "bestvideo+bestaudio":
        effective_quality = "bestvideo+bestaudio/best"
    elif _height_re and platform in _cam_platforms:
        # e.g. "720p" or "720" on cam sites — use height filter with fallback
        h = _height_re.group(1)
        effective_quality = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/bestvideo+bestaudio/best"
    else:
        # User specified explicit quality (1080p, 720p, etc.) for non-cam platforms
        effective_quality = quality

    cmd = ["yt-dlp", "--no-part", "--no-overwrites", "--ignore-config", "--no-plugin-dirs"]
    if platform not in _no_live_from_start:
        cmd += ["--live-from-start", "--hls-use-mpegts"]

    # Limit ffmpeg thread count — critical for Pi / low-power CPUs
    ffmpeg_threads = get_ffmpeg_threads()
    cmd += [
        "--retries", "infinite", "--fragment-retries", "infinite",
        "--retry-sleep", "5", "--socket-timeout", "30",
        "--no-warnings", "--newline",
        "--concurrent-fragments", "1",
        # force-fixup is MP4-specific; for mkv/ts it warns and can abort on
        # recoverable errors.  "warn" is the safe mode for other containers.
        "--fixup", "force" if fmt == "mp4" else "warn",
        # -stats + -loglevel info override yt-dlp's default ffmpeg silence so
        # live HLS recordings produce visible progress in the log viewer.
        "--downloader-args",
        f"ffmpeg:-threads {ffmpeg_threads} -fflags +genpts+discardcorrupt -stats -loglevel info",
        "-f", effective_quality,
        "--merge-output-format", fmt,
        # NOTE: no --print here — it implies --quiet and silences the entire
        # log for live recordings.  The final filepath is resolved via the
        # output glob after the process exits.
        "--progress",
    ]
    # On Pi / low-memory systems, cap the download buffer to reduce RAM usage
    if _is_pi():
        cmd += ["--buffer-size", "32K"]
    # Chaturbate (and similar HLS cam sites) have audio segments that start
    # exactly 1 second ahead of video — delay audio by 1s to compensate.
    if platform in _cam_platforms:
        cmd += ["--postprocessor-args", "ffmpeg:-c:v copy -c:a aac -af adelay=1000|1000"]

    # Proxy (channel > global)
    proxy = _effective_proxy(ch.get("proxy") or settings.get("proxy", ""))
    if proxy:
        cmd += ["--proxy", proxy]

    # Only a file uploaded into the dedicated cookie directory is accepted.
    if cookie_path:
        cmd += ["--cookies", cookie_path]

    # Username / password for age-restricted sites
    ch_user = ch.get("ch_username", "")
    ch_pass = ch.get("ch_password", "")
    if ch_user:
        cmd += ["--username", ch_user]
    if ch_pass:
        cmd += ["--password", ch_pass]

    # Extra yt-dlp args (channel > global) — hardened against injection
    extra = ch.get("extra_args") or settings.get("extra_args", "")
    if extra and HARDENED:
        raise ValueError("Custom downloader arguments are disabled in hardened mode")
    if extra:
        try:
            parts = shlex.split(extra, posix=not IS_WINDOWS)
            # Block dangerous yt-dlp flags that could execute arbitrary commands or manipulate filesystem
            _DANGEROUS_FLAGS = {
                "--exec", "-X", "--exec-before-download", "--config-location", "--config-locations",
                "--print", "--print-to-file", "--output-na-placeholder",
                "--downloader", "--external-downloader", "--downloader-args", "--external-downloader-args",
                "--postprocessor-args", "--ppa", "--exec-after-download",
                "--proxy", "--cookies", "--cookies-from-browser",
                "--ffmpeg-location", "--prefer-ffmpeg", "-P", "--paths",
                "-a", "--batch-file", "--load-info-json", "--plugin-dirs",
                "-o", "--output", "--alias",
            }
            for part in parts:
                flag = part.split("=")[0].strip() if "=" in part else part.strip()
                flag_lower = flag.lower()
                if (
                    flag_lower in _DANGEROUS_FLAGS
                    or flag_lower.startswith("--exec")
                    or flag_lower.startswith("--config")
                    or flag_lower.startswith("--paths")
                    or flag_lower.startswith("-P")
                ):
                    logger.warning("Blocked dangerous extra_args flag: %s", flag)
                    raise ValueError(f"Blocked dangerous yt-dlp flag: {flag}")
            cmd += parts
        except ValueError:
            raise  # re-raise our own validation errors
        except Exception as e:
            logger.warning("Failed to parse extra_args %r: %s", extra, e)

    workspace = Path(tempfile.mkdtemp(prefix=".capture-", dir=rec_dir))
    if platform == "bigo":
        bigo_output = workspace / f"{stem}.ts"
        cmd = [
            sys.executable,
            str(Path(__file__).with_name("bigo_recorder.py")),
            "--url", source_url,
            "--output", str(bigo_output),
            "--quality", quality,
        ]
        for alternative in bigo_info.get("alternate_hls", ())[:2]:
            cmd += ["--alternate-url", alternative]
        if proxy:
            cmd += ["--proxy", proxy]
        if cookie_path:
            cmd += ["--cookies-file", cookie_path]
    elif capture_engine == "streamlink":
        capture_path = workspace / f"{stem}.flv"
        if resolved_video is not None:
            cmd = [sys.executable, str(Path(__file__).with_name("tiktok_capture.py")), str(capture_path)]
        else:
            cmd = [*_streamlink_options(proxy, cookie_path), "--output", str(capture_path),
                   "--", source_url, _streamlink_quality(quality)]
    else:
        cmd += ["-o", str(workspace / f"{stem}.%(ext)s"), "--", source_url]

    rec["status"]     = "recording"
    rec["started_at"] = time.time()
    rec["log"]        = ["[StreamRec] Using Streamlink TikTok fallback; selecting a browser-compatible video rendition when available."] if capture_engine == "streamlink" else []
    used_resolved_video = resolved_video is not None
    size_task         = None
    stop_task         = None
    proc              = None
    duration_task     = None
    file_captured     = False  # pre-init so `finally` can read it even if we fail early
    capture_refusal   = None
    preferred_ext = "ts" if platform == "bigo" else "flv" if capture_engine == "streamlink" else fmt.lower()
    journal = None

    def owned_capture():
        if _capture_workspace(journal, rec_id) != workspace:
            return None
        native = platform == "bigo" or capture_engine == "streamlink"
        path = workspace / f"{stem}.{preferred_ext}" if native else _capture_candidate(workspace, stem, preferred_ext)
        if path is None:
            return None
        opened = None
        if journal.get("evidence_nonce"):
            from capture_evidence import read_open_evidence
            opened = read_open_evidence(path, journal["evidence_nonce"], journal["workspace_identity"])
            if opened is None:
                return None
            if journal["opened_identity"] is not None and journal["opened_identity"] != opened:
                return None
        info = _capture_file_info(path)
        # Return one identity/size observation bound to the proof. A second
        # path stat after this function returned could describe a replacement
        # inode, and duplicate sidecar reads amplified every native size poll.
        if info is None or (opened is not None and info[0] != opened):
            return None
        return path, info

    def progress_bytes(observed):
        if platform == "bigo" or capture_engine == "streamlink":
            return observed[1][1] if observed is not None else 0
        if _capture_workspace(journal, rec_id) != workspace:
            return 0
        # yt-dlp may download separate format streams before merging. Count
        # these for freshness, but never mistake them for final media.
        try:
            return sum(item[1] for p in workspace.iterdir()
                       if p.name.startswith(stem + ".") and p.suffix.lower() in MEDIA_SUFFIXES
                       and (item := _capture_file_info(p)))
        except OSError:
            return 0
    logger.info("Recording started: %s for %s (%s)", rec_id, username, url)

    # If a stop/kill was requested before the task got scheduled, bail out now.
    if rec.get("stopping"):
        workspace.rmdir()
        rec["status"]   = "completed"
        rec["ended_at"] = time.time()
        if (ch_id := rec.get("channel_id")) and channels.get(ch_id) is ch and ch.get("recording_id")==rec_id:
            ch["recording_id"] = None
        _save_state()
        return

    writer_fd = None
    try:
        writer_fd = capture_policy.open_writer_guard(workspace)
        journal = _persist_capture_journal(rec, workspace, stem, "bigo" if platform == "bigo" else capture_engine,
                                           require_evidence=used_resolved_video, writer_fd=writer_fd)
        if platform == "bigo":
            cmd += ["--ownership-nonce", journal["evidence_nonce"]]
        elif used_resolved_video:
            cmd.append(journal["evidence_nonce"])
        if not _space_available():
            rec["storage_stop"] = True
            _note_storage_block(rec["channel_id"], ch)
            raise OSError("Free disk space below recording reserve before recorder spawn")
        spawn_task = asyncio.create_task(asyncio.create_subprocess_exec(
            *cmd,
            **({"stdin": asyncio.subprocess.PIPE} if resolved_video is not None else {}),
            **({"pass_fds": (writer_fd,)} if writer_fd is not None else {}),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **_subprocess_kwargs(),
        ))
        try:
            proc = await asyncio.shield(spawn_task)
        except asyncio.CancelledError:
            # Cancellation must not lose a child that started but whose
            # process handle has not yet been returned. Keep the committed
            # journal and channel until the spawn outcome is known.
            rec["stopping"] = True
            while not spawn_task.done():
                try:
                    await asyncio.shield(spawn_task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not spawn_task.cancelled() and spawn_task.exception() is None:
                proc = spawn_task.result()
                rec["pid"] = proc.pid
                if resolved_video is not None and proc.stdin is not None:
                    proc.stdin.close()
            raise
        rec["pid"] = proc.pid
        stop_task = asyncio.create_task(_watch_capture_stop(proc, rec))
        if resolved_video is not None:
            try:
                proc.stdin.write(json.dumps(resolved_video).encode())
                try:
                    await asyncio.wait_for(proc.stdin.drain(), timeout=_CAPTURE_HANDOFF_TIMEOUT)
                except asyncio.TimeoutError:
                    rec["capture_interruption"] = "startup_timeout"
                    if channels.get(rec["channel_id"]) is ch:
                        _monitor_state(rec["channel_id"], ch)["handoff_block_until"] = time.monotonic() + 300
                    raise OSError("Recording startup timed out delivering private stream handoff") from None
            finally:
                proc.stdin.close()
                resolved_video = None
        # Race: stop was requested between starting and pid assignment — kill now.
        if rec.get("stopping") and proc.returncode is None:
            _kill_proc(proc.pid, force=False)

        async def _poll_size():
            last_bytes = 0
            growth_peak = 0
            append_only = platform == "bigo" or used_resolved_video
            last_time = time.time()
            last_change = time.monotonic()
            warned_stalled = False
            seen_media = False
            while True:
                await asyncio.sleep(get_size_poll_interval())
                observed = owned_capture()
                sz = progress_bytes(observed)
                if sz > 0:
                    try:
                        if sz > 0:
                            now = time.time()
                            delta_bytes = sz - last_bytes
                            delta_time = now - last_time
                            if delta_time > 0 and last_bytes > 0 and delta_bytes >= 0:
                                bps = delta_bytes / delta_time
                                if bps >= 1024**2:
                                    rec["speed"] = f"{bps/1024**2:.1f}MiB/s"
                                elif bps >= 1024:
                                    rec["speed"] = f"{bps/1024:.1f}KiB/s"
                                else:
                                    rec["speed"] = f"{bps:.0f}B/s"
                            # Exclusive native captures append to one inode.
                            # A transient smaller positive observation must
                            # not let previously observed bytes count as new
                            # growth. yt-dlp aggregate/merge sizes keep their
                            # existing delta semantics.
                            grew = sz > growth_peak if append_only else delta_bytes > 0
                            growth_peak = max(growth_peak, sz)
                            if grew:
                                last_change = time.monotonic()
                                warned_stalled = False
                            seen_media = True
                            last_bytes = sz
                            last_time = now
                            rec["bytes"] = sz
                            if grew or not rec.get("last_media_at"):
                                rec["last_media_at"] = now
                            changed = False
                            if observed is not None:
                                f, info = observed
                                identity = info[0]
                                changed = rec.get("capture_path") != str(f) or rec.get("capture_identity") != identity
                                rec["capture_path"] = str(f)
                                rec["capture_identity"] = identity
                            if not rec.get("media_started_at"):
                                rec["media_started_at"] = now
                                changed = True
                            if changed:
                                _save_state_sync(durable=True)
                    except Exception:
                        pass
                # A missing/unreadable sample is not a new zero-byte stream.
                # Retain the last positive observation so the same bytes
                # reappearing cannot falsely extend the media-growth deadline.
                if not _space_available() and not rec.get("stopping"):
                    rec["log"].append("[StreamRec] Low disk space reserve reached — stopping gracefully")
                    rec["storage_stop"] = True
                    _note_storage_block(rec["channel_id"], ch)
                    _stop_rec(rec, force=False)
                    _save_state()
                # A zero-byte startup has a bounded lifetime independently
                # of the optional established-stream stall policy.
                idle = time.monotonic() - last_change
                stall_timeout = 240 if _is_pi() else 120
                if not warned_stalled and idle >= stall_timeout:
                    warned_stalled = True
                    rec["log"].append(
                        f"[StreamRec] WARNING — no data received for {stall_timeout}s. "
                        "Stream may have ended silently."
                    )
                action = _capture_watchdog_action(idle, seen_media, settings.get("auto_stop_stalled", False), _is_pi())
                if action and not rec.get("stopping"):
                    rec["capture_interruption"] = action
                    rec["log"].append("[StreamRec] No media received during startup — checking source again"
                                      if action == "startup_timeout" else
                                      "[StreamRec] Auto-stop-stalled enabled — stopping recording.")
                    _stop_rec(rec, force=False)
                    _save_state()

        size_task = asyncio.create_task(_poll_size())

        # Max duration enforcement
        max_dur_mins = int(ch.get("max_duration") or settings.get("max_duration", 0))
        if max_dur_mins > 0:
            async def _enforce_duration():
                await asyncio.sleep(max_dur_mins * 60)
                if rec.get("status") == "recording" and not rec.get("stopping"):
                    rec["log"].append(
                        f"[StreamRec] Max recording duration ({max_dur_mins} min) reached — stopping gracefully"
                    )
                    _stop_rec(rec, force=False)
            duration_task = asyncio.create_task(_enforce_duration())

        async for line in _capture_output_lines(proc.stdout):
            line = line.strip()
            if not line:
                continue
            if platform == "bigo" and line == "[BIGO] capture-opened":
                # The marker is a notification, not ownership proof.
                # Durable child evidence also works before stdout arrives.
                if journal["opened_identity"] is None and _capture_workspace(journal, rec_id) == workspace:
                    from capture_evidence import read_open_evidence
                    opened = read_open_evidence(bigo_output, journal["evidence_nonce"], journal["workspace_identity"])
                    if opened is not None:
                        journal["opened_identity"] = opened
                        _save_state_sync(durable=True)
                continue
            # Keep fixed-status evidence separately from the bounded
            # log ring, including after partial media has been written.
            if platform == "bigo" or platform_key(url) == "tiktok":
                refusal = extractor_viewer_refusal(line)
                if refusal:
                    capture_refusal = refusal
            rec["log"].append(line)
            log_max, log_trim = get_log_limits()
            if len(rec["log"]) > log_max:
                rec["log"] = rec["log"][-log_trim:]
            # ffmpeg progress line (HLS via ffmpeg downloader):
            # "frame= 49 fps=0.0 size=  256KiB time=00:00:01 bitrate=1279.8kbits/s speed= 3.2x"
            if "frame=" in line and "bitrate=" in line:
                m_size = re.search(r"size=\s*(\d+\.?\d*)\s*(GiB|MiB|KiB|B)\b", line)
                if m_size:
                    v = float(m_size.group(1))
                    u = {"GiB": 1024**3, "MiB": 1024**2, "KiB": 1024, "B": 1}[m_size.group(2)]
                    reported = v * u
                    if math.isfinite(reported) and 0 <= reported < 2**63:
                        rec["bytes"] = int(reported)
                m_br = re.search(r"bitrate=\s*(\d+\.?\d*\s*\w+bits/s)", line)
                if m_br:
                    rec["speed"] = m_br.group(1)
            # yt-dlp download progress line (HTTP downloads)
            elif "[download]" in line or "[hlsnative]" in line:
                m = re.search(r"(\d+\.?\d*)\s*(GiB|MiB|KiB|B)\b", line)
                if m:
                    v = float(m.group(1))
                    u = {"GiB": 1024**3, "MiB": 1024**2, "KiB": 1024, "B": 1}[m.group(2)]
                    reported = v * u
                    if math.isfinite(reported) and 0 <= reported < 2**63:
                        rec["bytes"] = int(reported)
                m2 = re.search(r"(\d+\.?\d*\s*(?:GiB|MiB|KiB|B)/s)", line)
                if m2:
                    rec["speed"] = m2.group(1)
        await proc.wait()
        rc = proc.returncode
        rec["capture_exit_code"] = rc
        file_captured = owned_capture() is not None
        # yt-dlp can return a nonzero exit at a normal broadcast end. The
        # native BIGO reader and Streamlink use a nonzero exit for failures.
        refused = capture_refusal is not None and (not rec.get("stopping")
                    or rec.get("capture_interruption") in ("stalled", "startup_timeout"))
        source_interrupted = ((rc != 0 or refused) and not rec.get("stopping")
                              and (platform == "bigo" or capture_engine == "streamlink"))
        if source_interrupted and file_captured:
            rec["capture_interruption"] = "source"
        if refused or source_interrupted or rec.get("capture_interruption") in ("stalled", "startup_timeout"):
            rec["status"] = "error"
        else:
            rec["status"] = "completed" if (rec.get("stopping") or file_captured) else "error"
        if refused:
            rec["capture_outcome"] = "provider_refused"
            rec["live_check_status"] = "unknown"
            rec["error"] = "Provider declined the capture request; automatic checks will resume after cooldown"
            _monitor_note_refusal(rec["channel_id"], ch)
            if channels.get(rec["channel_id"]) is ch:
                _monitor_state(rec["channel_id"], ch)["last_refusal"] = capture_refusal
        elif rec.get("capture_interruption") == "startup_timeout":
            rec["error"] = "Recording startup timed out without receiving media"
            if used_resolved_video and channels.get(rec["channel_id"]) is ch:
                _monitor_state(rec["channel_id"], ch)["handoff_block_until"] = time.monotonic() + 300
        elif rec.get("capture_interruption") == "stalled":
            rec["error"] = "Recording stopped after the stream stopped sending data"
        elif rc == 0 and rec["status"] == "error":
            rec["error"] = "Recorder exited without owned media"
        elif rc != 0 and not rec.get("stopping") and rec["status"] == "error":
            rec["error"] = f"Capture source disconnected (exit code {rc})" if file_captured else f"Exit code {rc}"
            if not file_captured and platform_key(url) == "tiktok":
                status, message = live_probe_status(url, None, rc, "\n".join(rec.get("log", [])[-15:]))
                rec["live_check_status"] = status
                if extractor_viewer_refusal("\n".join(rec.get("log", [])[-15:])):
                    _monitor_note_refusal(rec["channel_id"], ch)
                elif used_resolved_video:
                    # Unsupported FLV/redirect/transport error: let a later
                    # normal check use the existing Streamlink CLI path.
                    _monitor_state(rec["channel_id"], ch)["handoff_block_until"] = time.monotonic() + 300
                rec["error"] = message or rec["error"]
                if message:
                    rec["log"].append("[StreamRec] " + message)
            logger.warning("Recording %s failed with exit code %d", rec_id, rc)
        else:
            logger.info("Recording %s completed", rec_id)

    except asyncio.CancelledError:
        rec["status"]   = "completed" if rec.get("stopping") else "error"
        if not rec.get("stopping"):
            rec["error"] = "Cancelled"
        raise
    except Exception as e:
        rec["status"] = "error"
        rec["error"]  = str(e)
        logger.error("Recording %s exception: %s", rec_id, e)

    finally:
        if writer_fd is not None:
            os.close(writer_fd)  # Child's copy, if any, remains locked independently.
        _finalizing_ids.add(rec_id)
        final_status = rec.get("status")
        if proc is not None and proc.returncode is None:
            rec.update(status="recording",pid=proc.pid)
        background = [task for task in (size_task, duration_task, stop_task) if task is not None]
        for task in background:
            task.cancel()
        async def reap_owned_child():
            if background:
                await asyncio.gather(*background, return_exceptions=True)
            if proc is not None and proc.returncode is None:
                await _reap_capture_process(proc, rec)

        # A repeated cancellation while gathering pollers or waiting for
        # SIGTERM/SIGKILL must not abandon the only owned process handle.
        cleanup_task = asyncio.create_task(reap_owned_child())
        cleanup_cancelled = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cleanup_cancelled = True
        cleanup_task.result()
        rec["status"] = final_status
        if cleanup_cancelled:
            rec["stopping"] = True
        rec["ended_at"] = time.time()
        rec.pop("pid", None)

        # A private capture directory is the only source of media. Never
        # accept a path printed by a downloader or glob the public directory.
        captured = owned_capture() if proc is not None and proc.returncode is not None else None
        rec.pop("filepath", None)
        rec.pop("filename", None)
        cleanup = []
        if captured is not None:
            source, info = captured
            identity = info[0]
            # Track the original before any asynchronous remux. The persisted
            # inode allows restart recovery to reject a replaced capture path.
            rec["capture_path"] = str(source)
            rec["capture_identity"] = identity
            rec["filepath"] = str(source)
            rec["filename"] = source.name
            rec["bytes"] = info[1]
            original = (source, identity)
            _save_state_sync(durable=True)

            async def finalize_remux(*args, **kwargs):
                try:
                    return await _remux_owned_capture(*args, **kwargs)
                except asyncio.CancelledError:
                    # Capture child has been reaped; retain the original
                    # private index, journal and any unresolved partial output.
                    rec["stopping"] = True
                    current_channel = channels.get(rec.get("channel_id"), {})
                    if current_channel.get("recording_id") == rec_id:
                        current_channel.update(recording_id=None, is_live=False, viewer_count=None)
                        current_channel.pop("capture_engine", None)
                        current_channel.pop("engine_checked_at", None)
                    _save_state_sync(durable=True)
                    raise

            target_fmt = fmt.lower() if fmt.lower() in ("mp4", "mkv", "ts") else "ts"
            streamlink_capture = capture_engine == "streamlink"
            native = platform == "bigo" or streamlink_capture
            suffix = "." + target_fmt if native else source.suffix
            attempted_mp4 = False
            if (native and (streamlink_capture or rec.get("status") == "completed")
                    and source.suffix.lower() != suffix) or not native:
                if not _space_available(info[1]):
                    if streamlink_capture:
                        rec["log"].append("[StreamRec] Disk reserve prevented remux; keeping original FLV")
                else:
                    attempted_mp4 = suffix.lower() == ".mp4"
                    remuxed = await finalize_remux(
                        source, identity, workspace, suffix, ffmpeg_threads,
                        faststart=attempted_mp4, preserve_avc_config=streamlink_capture)
                    if remuxed:
                        cleanup.append((source, identity))
                        source, identity = remuxed
                    elif streamlink_capture:
                        rec["log"].append("[StreamRec] Remux did not produce verified video; keeping original FLV")
            auto_convert = ch.get("auto_convert_mp4", settings["auto_convert_mp4"])
            delete_orig = ch.get("delete_original", settings["delete_original"])
            retained = None
            info = _capture_file_info(source)
            if auto_convert and not (streamlink_capture and attempted_mp4) and source.suffix.lower() != ".mp4" and info and _space_available(info[1]):
                # Convert Streamlink directly from FLV so an intermediate TS
                # container cannot change the starting video timestamps.
                conversion_source, conversion_identity = original if streamlink_capture else (source, identity)
                converted = await finalize_remux(
                    conversion_source, conversion_identity, workspace, ".mp4", ffmpeg_threads,
                    faststart=True, preserve_avc_config=streamlink_capture)
                if converted:
                    if delete_orig:
                        cleanup.append((source, identity))
                    else:
                        retained = (source, identity)
                    source, identity = converted
            try:
                # Preserve the optional original before publishing a conversion.
                if retained:
                    old, old_identity = retained
                    _publish_capture(old, old_identity, rec_dir / old.name)
                    cleanup.append(retained)
                target = rec_dir / source.name
                _publish_capture(source, identity, target)
                cleanup.append((source, identity))
                rec["filepath"] = str(target)
                rec["filename"] = target.name
                rec["bytes"] = target.stat().st_size
                # Preserve the recorded namespace across a crash between
                # publication and cleanup. It is diagnostic evidence only.
                rec["capture_stage_review"] = journal
                rec.pop("capture_path", None)
                rec.pop("capture_identity", None)
                rec.pop("capture_journal", None)
                # Do not remove the staged copies until the authoritative
                # index names the published media. On failure preserve both.
                if _save_state_sync(durable=True) and _state_export_current:
                    if "evidence_nonce" in journal:
                        from capture_evidence import remove_open_evidence
                        remove_open_evidence(original[0], journal["evidence_nonce"], journal["workspace_identity"], media_identity=original[1])
                    for path, expected in cleanup:
                        try:
                            _unlink_owned_capture(path, expected)
                            if path.parent != workspace:
                                path.parent.rmdir()
                        except OSError:
                            pass
            except OSError:
                # Prefer publishing the original without overwriting either
                # public name. Preserve all unresolved staged artifacts.
                original_path, original_identity = original
                if _capture_file_matches(original_path, original_identity, allow_links=True):
                    rec["filepath"] = str(original_path)
                    rec["filename"] = original_path.name
                    rec["bytes"] = original_path.stat().st_size
                    rec["capture_stage_review"] = {**journal, "staged_identity": original_identity}
                    # This is now the final indexed path, not an interrupted
                    # capture. Backup restore may later legitimately change
                    # its inode, just like any published recording.
                    rec.pop("capture_path", None)
                    rec.pop("capture_identity", None)
                    try:
                        target, size = _publish_staged_capture(rec_id, journal, original_path, original_identity, expected_bytes=rec["bytes"])
                        rec.update(filepath=str(target), filename=target.name, bytes=size)
                        rec.pop("capture_journal", None)
                        if _save_state_sync(durable=True) and _state_export_current:
                            _cleanup_published_stage(rec, original_path, original_identity, journal)
                    except (OSError, ValueError):
                        pass
                else:
                    rec.pop("filepath", None)
                    rec.pop("filename", None)
                    rec.pop("capture_path", None)
                    rec.pop("capture_identity", None)
                    rec["capture_recovery_review"] = journal
                    rec["bytes"] = 0
                    rec["status"] = "error"
                    rec["error"] = "Capture ownership changed before publication"
                rec["log"].append("[StreamRec] Preferred capture publication failed; original media preserved")
        else:
            rec.pop("capture_path", None)
            rec.pop("capture_identity", None)
            rec["bytes"] = 0
            if journal is not None:
                try:
                    if _capture_workspace(journal, rec_id) != workspace or any(workspace.iterdir()):
                        rec["capture_recovery_review"] = journal
                except OSError:
                    rec["capture_recovery_review"] = journal
            if rec.get("status") == "completed" and not rec.get("stopping"):
                rec["status"] = "error"
                rec["error"] = "Recorder exited without owned media"
        if proc is None or proc.returncode is not None:
            rec.pop("capture_journal", None)
        try:
            workspace.rmdir()  # Never recursively remove unknown leftovers.
            rec.pop("capture_stage_review", None)
        except OSError:
            pass

        try:
            await _measure_recording_duration(rec)
        finally:
            # Optional metadata probing must not strand a reaped capture.

            _finalizing_ids.discard(rec_id)
            # Only clear the channel's recording pointer if it still points at US —
            # a subsequent Record click could have already started a new rec_id.
            if ch_id := rec.get("channel_id"):
                ch_entry = channels.get(ch_id)
                if ch_entry and ch_entry.get("recording_id") == rec_id:
                    ch_entry["recording_id"] = None
                    ch_entry["is_live"]      = False
                    ch_entry["viewer_count"] = None
                    ch_entry.pop("capture_engine", None)
                    ch_entry.pop("engine_checked_at", None)
                    if rec.get("live_check_status") == "unknown":
                        ch_entry["live_check_status"] = "unknown"
                        ch_entry["live_check_message"] = rec.get("error")
                    else:
                        ch_entry.pop("live_check_status", None)
                        ch_entry.pop("live_check_message", None)
                    # A completed segment or uncertain startup warrants a prompt status
                    # recheck, not blind capture retry. Explicit refusal takes precedence.
                    if rec.get("storage_stop"):
                        _note_storage_block(ch_id, ch_entry)
                        _monitor_request_recheck(ch_id, ch_entry)
                    elif not rec.get("stopping") or rec.get("capture_interruption") in ("stalled", "startup_timeout"):
                        _monitor_note_capture_end(ch_id, ch_entry, rec)
                        _monitor_request_recheck(ch_id, ch_entry)

            _save_state()

        if cleanup_cancelled:
            raise asyncio.CancelledError

        if ch_id := rec.get("channel_id"):
            await _prune_channel_recordings(ch_id)

        # Webhook notification on recording completion
        if rec.get("status") in ("completed", "error"):
            ch_data = channels.get(rec.get("channel_id", ""), {})
            asyncio.create_task(_send_webhook("recording_complete", {
                "recording_id": rec.get("id"),
                "channel_id": rec.get("channel_id"),
                "name": ch_data.get("display_name") or ch_data.get("username", ""),
                "stream_title": ch_data.get("stream_title", ""),
                "status": rec.get("status"),
                "filename": rec.get("filename", ""),
                "bytes": rec.get("bytes", 0),
                "error": rec.get("error", ""),
                "platform": rec.get("platform", ""),
                "avatar": ch_data.get("avatar", ""),
                "thumbnail": ch_data.get("thumbnail", ""),
                "duration_seconds": media_duration(rec.get("duration_seconds")),
            }))

        # Auto-retry on unexpected disconnect
        retry_ch_id = rec.get("channel_id")
        # A long yt-dlp capture can end naturally with a nonzero exit.
        # Native failures with saved media use the fresh monitor check above.
        run_duration = (rec.get("ended_at") or time.time()) - (rec.get("started_at") or time.time())
        natural_end = run_duration > 30 and file_captured and platform != "bigo"
        should_retry = (
            not rec.get("stopping")
            and not _maintenance_enabled() and not _capture_shutdown
            and not natural_end
            and not rec.get("storage_stop")
            and rec.get("status") == "error"
            and rec.get("live_check_status") != "unknown"
            and not any("not currently live" in line.lower() or "not live" in line.lower() for line in rec.get("log", [])[-15:])
            and settings.get("auto_retry", True)
            and retry_ch_id
            and retry_ch_id in channels
            and channels[retry_ch_id].get("monitoring", True)
        )
        if should_retry:
            attempt    = rec.get("_retry_attempt", 0) + 1
            max_retries = settings.get("max_retries", 5)
            delay      = settings.get("retry_delay", 15)
            if attempt <= max_retries:
                rec["log"].append(
                    f"[StreamRec] Stream disconnected. Retrying in {delay}s "
                    f"(attempt {attempt}/{max_retries})…"
                )
                retry_channel = channels[retry_ch_id]
                retry_generation = _maintenance_state["generation"]
                retry_state = _monitor_state(retry_ch_id, retry_channel)
                retry_observation = retry_state["observation_token"]
                await asyncio.sleep(max(delay, retry_state.get("capture_retry_until", 0) - time.monotonic()))
                if (settings.get("auto_retry", True) and channels.get(retry_ch_id) is retry_channel
                        and retry_channel.get("monitoring", True) and not retry_channel.get("recording_id")
                        and _monitor_runtime.get(retry_ch_id) is retry_state
                        and retry_state.get("capture_attempt") == rec_id
                        and retry_state["observation_token"] is retry_observation
                        and _automatic_capture_allowed(retry_ch_id, retry_channel)
                        and _maintenance_state["generation"] == retry_generation):
                    new_id = await _start_recording_for_channel(retry_ch_id, automatic=True,
                        expected_channel=retry_channel, expected_generation=retry_generation,
                        expected_capture_attempt=rec_id, expected_observation=retry_observation, retry_attempt=attempt)


# ── Monitor loop ──────────────────────────────────────────────────────────────

async def _send_webhook(event: str, payload: dict):
    """Send a JSON POST to the configured webhook URL (with native Discord embeds if Discord)."""
    url = settings.get("webhook_url", "").strip()
    if HARDENED or not url:
        return
    # SSRF guard: only http(s), never internal hosts (webhook URL is set by
    # the admin, but validate anyway since it auto-fires on every recording).
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        logger.warning("Webhook skipped — invalid URL scheme: %r", url[:60])
        return
    hostname = parsed.hostname or ""
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "169.254.169.254"):
        logger.warning("Webhook skipped — internal host: %r", hostname)
        return
    try:
        if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
            # Build clean Discord embed
            color_map = {
                "stream_live": 0x34D399,          # Green
                "recording_complete": 0x818CF8,   # Indigo/Purple
            }
            title_map = {
                "stream_live": f"🔴 Stream Live: {payload.get('name') or 'Channel'}",
                "recording_complete": f"📼 Recording Finished: {payload.get('name') or 'Channel'}",
            }
            embed = {
                "title": title_map.get(event, f"StreamRec: {event}"),
                "color": color_map.get(event, 0x818CF8),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            if payload.get("url"):
                embed["url"] = payload["url"]
            if payload.get("stream_title"):
                embed["description"] = payload["stream_title"]
            fields = []
            if payload.get("platform"):
                fields.append({"name": "Platform", "value": payload["platform"], "inline": True})
            if payload.get("status"):
                fields.append({"name": "Status", "value": payload["status"].capitalize(), "inline": True})
            if payload.get("duration_seconds"):
                mins, secs = divmod(int(payload["duration_seconds"]), 60)
                fields.append({"name": "Duration", "value": f"{mins}m {secs}s", "inline": True})
            if payload.get("bytes"):
                b = payload["bytes"]
                sz = f"{b/(1024**3):.2f} GiB" if b >= 1024**3 else f"{b/(1024**2):.1f} MiB"
                fields.append({"name": "Size", "value": sz, "inline": True})
            if fields:
                embed["fields"] = fields
            if payload.get("thumbnail"):
                embed["image"] = {"url": payload["thumbnail"]}
            elif payload.get("avatar"):
                embed["thumbnail"] = {"url": payload["avatar"]}
            post_data = {"embeds": [embed]}
        else:
            post_data = {"event": event, **payload}

        async with _proc_semaphore:
            proc = await asyncio.create_subprocess_exec(
                "curl", "-s", "-X", "POST", "-H", "Content-Type: application/json",
                "-d", json.dumps(post_data, default=str),
                "--max-time", "10", url,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=12)
    except Exception:
        pass


def _unmanaged_removal_protected(rec):
    return (state_store.has_backup_protection(rec) or "capture_recovery_review" in rec
            or "capture_stage_review" in rec or "capture_journal" in rec
            or _private_capture_indexed(rec))


@contextmanager
def _unmanaged_writer_fence(rec):
    """Protect ordinary deletion against a stale committed ownership view."""
    global _state_load_failed, _state_export_current, _state_export_proof
    if not _metadata_owner_current() or recordings.get(rec.get("id")) is not rec:
        raise RuntimeError("Metadata ownership requires reconciliation")
    if _state_owner_check is None:
        yield
        return
    names=_UNMANAGED_DELETE_FIELDS
    checkpoint=_state_removal_checkpoint
    tip=(checkpoint.tip() if checkpoint is not None and
         (len(checkpoint.chain)>1 or checkpoint.projection!=state_store.removal_projection(None)) else None)
    try:
        if _state_owner_revision is None:
            raise state_store.SnapshotConflict("Uncommitted recording")
        with state_store.recording_snapshot_guard(STATE_FILE,rec["id"],
                 {k:rec[k] for k in names if k in rec},saved=_state_owner_revision,
                 field_names=names,checkpoint_tip=tip,timeout=.25,writer_fence=True,
                 path_key=_removal_path_key() if rec.get("filepath") else None,policy=_removal_policy_snapshot()):
            if not _metadata_owner_current():
                raise RuntimeError("Metadata ownership requires reconciliation")
            yield
    except state_store.SnapshotConflict:
        _state_load_failed=True
        _state_export_current=False
        _state_export_proof=None
        raise RuntimeError("Committed recording evidence differs; reconciliation required") from None


_UNMANAGED_DELETE_FIELDS = ("backup","backup_copies","backup_error","backup_checksum_required","backup_removal",
    "filepath","local_removed_at","bytes","id","status","capture_recovery_review",
    "capture_stage_review","capture_journal","is_favorite","is_pinned","pinned","created_at")
_UNMANAGED_DELETE_PENDING = "Unmanaged local deletion pending or interrupted; manual review required"


def _removal_stage_name(path):
    # Parent-local basename commitment is identical across recorder and
    # worker bind-mount aliases. It is not a secret or a deletion grant.
    return ".streamrec-removal-"+hashlib.sha256(os.fsencode(path.name)).hexdigest()[:32]


def _removal_stage_present(path):
    try:
        (path.parent/_removal_stage_name(path)).lstat()
        return True
    except FileNotFoundError:
        return False


def _move_removal_name(parent_fd,name,stage_fd):
    """Linux atomic no-replace rename; unsupported filesystems fail closed."""
    import ctypes
    import errno
    libc=ctypes.CDLL(None,use_errno=True)
    rename=getattr(libc,"renameat2",None)
    if rename is None:
        raise OSError(errno.ENOSYS,"No-replace local removal unavailable")
    rename.argtypes=(ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint)
    rename.restype=ctypes.c_int
    raw=os.fsencode(name)
    if rename(parent_fd,raw,stage_fd,raw,1)!=0:
        raise OSError(ctypes.get_errno(),"No-replace local removal failed")


def _unlink_verified_name(path,parent_fd,expected,parent_id,require_current):
    """Stage the public name before irreversible unlink on Linux.

    The private directory is fsynced before moving. Never adopt, remove or
    automatically restore an unexpected staged object. A crash/failed check
    leaves a recognizable ambiguous directory. This is not atomic conditional
    unlink against an arbitrary same-UID writer inside the private directory.
    """
    if not sys.platform.startswith("linux"):
        require_current()
        os.unlink(path.name,dir_fd=parent_fd)
        os.fsync(parent_fd)
        return
    def parent_current():
        named=path.parent.lstat();opened=os.fstat(parent_fd)
        if (named.st_dev,named.st_ino)!=parent_id or (opened.st_dev,opened.st_ino)!=parent_id:
            raise RuntimeError("Local removal parent changed")
    stage=_removal_stage_name(path)
    media_fd=os.open(path.name,os.O_PATH|os.O_NOFOLLOW,dir_fd=parent_fd)
    stage_fd=terminal_fd=None
    try:
        original=os.fstat(media_fd)
        if not stat.S_ISREG(original.st_mode) or original.st_nlink!=1 or _restore_file_identity(original)!=expected:
            raise RuntimeError("Local recording changed before removal staging")
        parent_current();require_current()
        os.mkdir(stage,0o700,dir_fd=parent_fd)
        stage_fd=os.open(stage,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent_fd)
        directory=os.fstat(stage_fd)
        directory_id=(directory.st_dev,directory.st_ino)
        def stage_current():
            parent_current()
            named=os.stat(stage,dir_fd=parent_fd,follow_symlinks=False)
            if (not stat.S_ISDIR(named.st_mode) or (named.st_dev,named.st_ino)!=directory_id
                    or named.st_uid!=os.getuid() or named.st_mode&0o077):
                raise RuntimeError("Local removal staging directory changed")
        stage_current()
        os.fsync(stage_fd);os.fsync(parent_fd)
        require_current();stage_current()
        latest=os.stat(path.name,dir_fd=parent_fd,follow_symlinks=False)
        if latest.st_nlink!=1 or _restore_file_identity(latest)!=expected or _restore_file_identity(os.fstat(media_fd))!=expected:
            raise RuntimeError("Local recording changed before removal staging")
        _move_removal_name(parent_fd,path.name,stage_fd)
        # Rename legitimately changes ctime. Require the original open inode,
        # unchanged size/mtime and the exact current descriptor stamp.
        def staged_identity():
            named=os.stat(path.name,dir_fd=stage_fd,follow_symlinks=False)
            opened=os.fstat(media_fd)
            if (not stat.S_ISREG(named.st_mode) or named.st_nlink!=1
                    or _restore_file_identity(named)[:4]!=expected[:4]
                    or _restore_file_identity(named)!=_restore_file_identity(opened)):
                raise RuntimeError("Local removal staged a different inode; reconciliation required")
            return _restore_file_identity(opened)
        stage_current()
        moved=staged_identity()
        os.fsync(stage_fd);os.fsync(parent_fd)
        require_current();stage_current()
        if os.path.lexists(path) or staged_identity()!=moved:
            raise RuntimeError("Local removal pathname changed; reconciliation required")
        # Narrow the remaining predictable staged-name substitution window
        # with a fresh exclusive inner directory. A moved foreign object is
        # retained, not unlinked. This is still sampled, not conditional unlink.
        terminal=".unlink-"+uuid.uuid4().hex
        os.mkdir(terminal,0o700,dir_fd=stage_fd)
        terminal_fd=os.open(terminal,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=stage_fd)
        terminal_info=os.fstat(terminal_fd)
        terminal_id=(terminal_info.st_dev,terminal_info.st_ino)
        def terminal_current():
            stage_current()
            named=os.stat(terminal,dir_fd=stage_fd,follow_symlinks=False)
            if (not stat.S_ISDIR(named.st_mode) or (named.st_dev,named.st_ino)!=terminal_id
                    or named.st_uid!=os.getuid() or named.st_mode&0o077):
                raise RuntimeError("Local final removal directory changed")
        terminal_current()
        os.fsync(terminal_fd);os.fsync(stage_fd)
        require_current();terminal_current()
        if staged_identity()!=moved or os.path.lexists(path):
            raise RuntimeError("Local removal pathname changed; reconciliation required")
        _move_removal_name(stage_fd,path.name,terminal_fd)
        def final_identity():
            named=os.stat(path.name,dir_fd=terminal_fd,follow_symlinks=False)
            opened=os.fstat(media_fd)
            if (not stat.S_ISREG(named.st_mode) or named.st_nlink!=1
                    or _restore_file_identity(named)[:4]!=expected[:4]
                    or _restore_file_identity(named)!=_restore_file_identity(opened)):
                raise RuntimeError("Local removal staged a different inode; reconciliation required")
            return _restore_file_identity(opened)
        terminal_current()
        final=final_identity()
        os.fsync(terminal_fd);os.fsync(stage_fd)
        require_current();terminal_current()
        if (os.path.lexists(path) or os.path.lexists(path.parent/stage/path.name)
                or final_identity()!=final):
            raise RuntimeError("Local removal namespace changed; reconciliation required")
        os.unlink(path.name,dir_fd=terminal_fd)
        if os.fstat(media_fd).st_nlink!=0:
            raise RuntimeError("Local removal inode still linked; reconciliation required")
        os.fsync(terminal_fd)
        terminal_current()
        if os.path.lexists(path):
            raise RuntimeError("Local recording path reappeared; reconciliation required")
        os.rmdir(terminal,dir_fd=stage_fd)
        os.fsync(stage_fd)
        stage_current()
        os.rmdir(stage,dir_fd=parent_fd)
        os.fsync(parent_fd)
        parent_current()
        if os.path.lexists(path) or _removal_stage_present(path):
            raise RuntimeError("Local removal namespace changed; reconciliation required")
    finally:
        if terminal_fd is not None:os.close(terminal_fd)
        if stage_fd is not None:os.close(stage_fd)
        os.close(media_fd)


def _unmanaged_file_observation(rec):
    if not rec.get("filepath"):
        return None
    path=_removal_path(rec)
    _require_exclusive_removal_name(rec)
    if _removal_stage_present(path):
        raise RuntimeError("Local removal stage requires reconciliation")
    try:
        info=path.lstat()
    except FileNotFoundError:
        return (path,None,None)
    parent=path.parent.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or not stat.S_ISDIR(parent.st_mode):
        raise RuntimeError("Recording pathname is not a private regular file")
    return (path,_restore_file_identity(info),(parent.st_dev,parent.st_ino))


def _remove_unmanaged_media(rec):
    """Durably admit ordinary deletion, then remove index only on guarded commit.

    The existing protected backup_error field is an interruption tripwire,
    not a backup receipt or proof of remote durability. Never retry an
    ambiguous admission automatically, including after restart.
    """
    from copy import deepcopy
    rid=rec["id"]
    if _unmanaged_removal_protected(rec):
        raise RuntimeError("Recording requires backup or capture review")
    with _unmanaged_writer_fence(rec):
        observed=_unmanaged_file_observation(rec)
    def precondition():
        return (_state_owner_revision,rid,deepcopy({k:rec[k] for k in _UNMANAGED_DELETE_FIELDS if k in rec}),
                _UNMANAGED_DELETE_FIELDS,_removal_path_key() if rec.get("filepath") else None)
    owned=_state_owner_check is not None
    policy=deepcopy(_removal_policy_snapshot()) if owned else None
    previous=_state_export_proof
    _commit_receipt_state(rec,lambda:rec.update(backup_error=_UNMANAGED_DELETE_PENDING),
        recording_precondition=precondition() if owned else None,backup_policy=policy,previous_export=previous)
    proof=_state_export_proof
    if not _metadata_owner_current() or not _state_export_current or proof is None:
        raise RuntimeError("Deletion admission requires rollback export reconciliation")
    fields={k:rec[k] for k in _UNMANAGED_DELETE_FIELDS if k in rec}
    state_store.require_export_recording(STATE_FILE,rid,fields,field_names=_UNMANAGED_DELETE_FIELDS,
        checkpoint=_state_removal_checkpoint,path_key=_removal_path_key() if rec.get("filepath") else None,policy=policy)
    completion=precondition() if owned else None
    _unlink_admitted_unmanaged_media(rec,observed,proof)
    if not _metadata_owner_current() or recordings.get(rid) is not rec:
        raise RuntimeError("Deletion requires reconciliation")
    recordings.pop(rid)
    if not _save_state_sync(durable=True,recording_precondition=completion,backup_policy=policy,previous_export=proof):
        recordings[rid]=rec
        raise RuntimeError("Deletion completion requires reconciliation")
    if not _metadata_owner_current() or not _state_export_current:
        raise RuntimeError("Deletion committed; rollback export requires reconciliation")


def _unlink_admitted_unmanaged_media(rec,observed,proof):
    """Remove only the admitted regular name, never a resolved descendant alias.

    Preserve the legacy missing-file behavior. Sample the pathname and inode
    before unlink, with no await. A hostile same-UID rename still cannot be
    excluded atomically by these filesystem primitives.
    """
    if rec.get("backup_error")!=_UNMANAGED_DELETE_PENDING:
        raise RuntimeError("Deletion admission unavailable")
    with _unmanaged_writer_fence(rec):
        if (_state_export_proof!=proof or _state_export_identity()!=proof[1]
                or _unmanaged_file_observation(rec)!=observed):
            raise RuntimeError("Deletion admission changed; manual review required")
        if not rec.get("filepath"):
            return
        path=_removal_path(rec)
        # An indexed shared name is not an independently owned recording.
        _require_exclusive_removal_name(rec)
        try:
            info=path.lstat()
        except FileNotFoundError:
            if observed[1] is not None:
                raise RuntimeError("Admitted recording disappeared; manual review required")
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
            raise RuntimeError("Recording pathname is not a private regular file")
        expected=observed[1]
        parent=path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode):
            raise RuntimeError("Recording parent changed")
        parent_id=observed[2]
        if (parent.st_dev,parent.st_ino)!=parent_id:
            raise RuntimeError("Deletion parent changed")
        if os.name=="posix" and hasattr(os,"O_DIRECTORY") and hasattr(os,"O_NOFOLLOW"):
            fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                named=path.parent.lstat()
                opened=os.fstat(fd)
                latest=os.stat(path.name,dir_fd=fd,follow_symlinks=False)
                if ((named.st_dev,named.st_ino)!=parent_id or (opened.st_dev,opened.st_ino)!=parent_id
                        or _removal_path(rec)!=path or not stat.S_ISREG(latest.st_mode)
                        or latest.st_nlink!=1 or _restore_file_identity(latest)!=expected
                        or not _metadata_owner_current()):
                    raise RuntimeError("Recording pathname or ownership changed")
                named=path.parent.lstat()
                latest=os.stat(path.name,dir_fd=fd,follow_symlinks=False)
                if ((named.st_dev,named.st_ino)!=parent_id or latest.st_nlink!=1
                        or _restore_file_identity(latest)!=expected or not stat.S_ISREG(latest.st_mode)):
                    raise RuntimeError("Recording pathname changed")
                def require_current():
                    if not _metadata_owner_current() or _state_export_identity()!=proof[1]:
                        raise RuntimeError("Deletion evidence changed; reconciliation required")
                _unlink_verified_name(path,fd,expected,parent_id,require_current)
                named=path.parent.lstat()
                if (named.st_dev,named.st_ino)!=parent_id or os.path.lexists(path):
                    raise RuntimeError("Recording removal requires reconciliation")
            finally:
                os.close(fd)
        else:
            latest=path.lstat()
            if (_removal_path(rec)!=path or not stat.S_ISREG(latest.st_mode)
                    or latest.st_nlink!=1 or _restore_file_identity(latest)!=expected
                    or not _metadata_owner_current()):
                raise RuntimeError("Recording pathname or ownership changed")
            path.unlink()


_channel_pruning=set()


async def _prune_channel_recordings(ch_id: str):
    """Cooperative channel pruning, recomputing eligibility after each yield."""
    if ch_id in _channel_pruning:
        return
    ch=channels.get(ch_id)
    if ch is None:
        return
    max_s=int(ch.get("max_streams",0) or 0)
    if max_s<=0:
        return
    _channel_pruning.add(ch_id)
    try:
        attempted=set()
        # No new capture can make this invocation run without bound.
        remaining=len(recordings)
        while remaining>0:
            if (not _metadata_owner_current() or _maintenance_enabled() or channels.get(ch_id) is not ch
                    or int(ch.get("max_streams",0) or 0)!=max_s or settings.get("backup_destination")):
                return
            eligible=[(rid,r) for rid,r in recordings.items()
                if r.get("channel_id")==ch_id and r.get("status") in ("completed","error","archived")
                and not cleanup_protected(r) and not _unmanaged_removal_protected(r)
                and rid not in _backup_busy and not _recording_finalizing(rid,r)]
            eligible.sort(key=lambda item:item[1].get("created_at",0),reverse=True)
            candidate=next(((rid,r) for rid,r in eligible[max_s:] if rid not in attempted),None)
            if candidate is None:
                return
            rid,r=candidate
            attempted.add(rid);remaining-=1
            try:
                _remove_unmanaged_media(r)
            except (OSError,ValueError,RuntimeError,TypeError,sqlite3.Error):
                pass
            await asyncio.sleep(.01 if len(attempted)%8==0 else 0)
    finally:
        _channel_pruning.discard(ch_id)


_RETENTION_SLICE_ATTEMPTS = 8
_RETENTION_SLICE_SECONDS = 1.0


async def _run_retention_cleanup():
    """Run a cooperative retention slice; True means eligible work remains."""
    if not _metadata_owner_current() or _maintenance_enabled():
        return
    days = int(settings.get("retention_days", 0))
    if days <= 0:
        return
    cutoff = time.time() - (days * 86400)
    started = time.monotonic()
    attempts = 0
    for rec_id, rec in list(recordings.items()):
        if recordings.get(rec_id) is not rec or rec.get("status") not in ("completed", "error"):
            continue
        if cleanup_protected(rec) or _unmanaged_removal_protected(rec) or settings.get("backup_destination") or rec_id in _backup_busy or _recording_finalizing(rec_id, rec):
            continue  # Never prune backup-managed metadata or unsynced media.
        created = retention_timestamp(rec)
        if created is None or created > cutoff:
            continue
        if (not _metadata_owner_current() or _maintenance_enabled()
                or int(settings.get("retention_days", 0)) != days
                or settings.get("backup_destination")):
            return False
        if attempts >= _RETENTION_SLICE_ATTEMPTS or (attempts and time.monotonic()-started >= _RETENTION_SLICE_SECONDS):
            return True
        attempts += 1
        try:
            _remove_unmanaged_media(rec)
        except (OSError,ValueError,RuntimeError,TypeError,sqlite3.Error):
            pass
        # No transaction or deletion lease is held across this yield.
        await asyncio.sleep(0)
    return False

async def _check_one_channel(ch_id: str) -> None:
    """Check a single channel's live state and auto-record if needed.

    Runs per-channel error handling so one bad URL can't take down the tick.
    """
    if _maintenance_enabled():
        return
    ch = channels.get(ch_id)
    if not ch:
        return
    # Global "auto-record when live" (record_on_add) forces monitoring even
    # when the per-channel toggle is paused.
    if not ch.get("monitoring", True) and not settings.get("record_on_add", False):
        return
    existing = ch.get("recording_id")
    if existing and existing in recordings:
        r = recordings[existing]
        if r.get("status") in ("recording", "starting"):
            # Still recording — no need to re-check, just mark live
            if ch_id in channels:
                channels[ch_id]["is_live"]      = True
            return

    proxy = ch.get("proxy") or settings.get("proxy", "")
    started_at = time.time()
    generation = _maintenance_state["generation"]
    observation = _monitor_state(ch_id, ch)["observation_token"]
    try:
        if HARDENED:
            approved_url(ch["url"])
        info = await probe_live(ch["url"], proxy=proxy, cookies_file=ch.get("cookies_file", ""), monitor=True)
        is_live = info["is_live"]
    except Exception as e:
        logger.warning("Live check failed for %s: %s", ch_id, type(e).__name__)
        if (channels.get(ch_id) is ch and not ch.get("recording_id")
                and _monitor_state(ch_id, ch)["observation_token"] is observation
                and (ch.get("last_checked") or 0) <= started_at):
            ch["live_check_status"] = "unknown"
            ch["live_check_message"] = _bigo_check_message(e) if is_bigo_url(ch["url"]) else "Live check could not complete. Automatic checks will continue."
            ch["last_checked"] = time.time()
            condition = ("session_required" if isinstance(e, BigoLoginRequired) else
                         "unavailable" if isinstance(e, (BigoTransportError, TimeoutError)) else
                         "refused" if isinstance(e, BigoVerificationError) else "unknown")
            _note_live_evidence(ch_id, ch, {"provider_condition": condition}, "unknown")
            if condition in ("refused", "session_required"):
                _monitor_note_refusal(ch_id, ch)
            _set_channel_viewers(ch, None, time.time())
        return

    # Channel could have been deleted while we were awaiting
    if (channels.get(ch_id) is not ch or ch.get("recording_id")
            or _monitor_state(ch_id, ch)["observation_token"] is not observation
            or (ch.get("last_checked") or 0) > started_at):
        return
    check_status = info.get("live_check_status", "live" if is_live else "offline")
    ch["live_check_status"] = check_status
    ch["live_check_message"] = info.get("live_check_message")
    _note_live_evidence(ch_id, ch, info, check_status)
    if info.get("live_check_refused"):
        _monitor_note_refusal(ch_id, ch)
    _remember_capture_engine(ch, info)
    if info.get("stream_title"):
        ch["stream_title"] = info["stream_title"]
    if check_status != "unknown":
        ch["is_live"] = is_live
    ch["last_checked"] = time.time()
    _set_channel_viewers(channels[ch_id], info["viewer_count"], info["observed_at"], source=info.get("viewer_source"))
    if (check_status == "live" and is_live and info.get("capture_ready") is not False
            and not ch.get("recording_id") and _automatic_capture_allowed(ch_id, ch)
            and generation == _maintenance_state["generation"]):
        logger.info("Channel %s is live — starting auto-record", ch_id)
        try:
            resolution = info.get("_bigo_resolution")
            streamlink_resolution = info.get("_streamlink_resolution")
            options = dict(automatic=True, expected_channel=ch, expected_generation=generation,
                           expected_observation=_monitor_state(ch_id, ch)["observation_token"])
            if resolution is not None:
                options["bigo_resolution"] = resolution
            elif streamlink_resolution is not None:
                options["streamlink_resolution"] = streamlink_resolution
            rec_id = await _start_recording_for_channel(ch_id, **options)
        except Exception as e:
            logger.exception("Failed to start auto-record for %s: %s", ch_id, e)
            return
        if rec_id and rec_id in recordings:
            recordings[rec_id]["auto"] = True
            asyncio.create_task(_send_webhook("stream_live", {
                "channel_id": ch_id,
                "name": ch.get("display_name", ""),
                "url": ch.get("url", ""),
                "platform": ch.get("platform", ""),
                "recording_id": rec_id,
            }))


def _automatic_capture_allowed(ch_id, ch):
    if (_maintenance_enabled() or _capture_shutdown or _state_load_failed or channels.get(ch_id) is not ch
            or not (ch.get("monitoring", True) or settings.get("record_on_add", False))):
        return False
    state = _monitor_runtime.get(ch_id)
    return not state or state["channel"] is not ch or _monitor_retry_deadline(state) <= time.monotonic()


def _monitor_retry_deadline(state):
    return max(state["refusal_until"], state.get("capture_retry_until", 0),
               state.get("storage_retry_until", 0), state.get("probe_retry_until", 0))


def _monitor_state(ch_id, ch):
    state = _monitor_runtime.get(ch_id)
    if state is None or state["channel"] is not ch:
        state = {"channel": ch, "due": time.monotonic(), "refusal_until": 0.0,
                 "refusals": 0, "in_flight": False, "observation_token": object()}
        _monitor_runtime[ch_id] = state
    return state


def _note_live_evidence(ch_id, ch, info, status):
    state = _monitor_state(ch_id, ch)
    # An accepted observation invalidates older probes and delayed blind
    # reconnects. Capture admission also rotates this token, including a
    # short attempt that has already ended when an older probe returns.
    state["observation_token"] = object()
    source = info.get("live_check_source") or info.get("viewer_source") or platform_key(ch.get("url", ""))
    state["provider_state"] = capture_policy.observation(status, info)
    state["check_source"] = source if source in ("yt-dlp", "streamlink-room", "streamlink-video", "bigo-room", "bigo", "tiktok-room-info", "tiktok-user-room") else "extractor"
    state["capture_ready"] = info.get("capture_ready")
    state["last_refusal"] = None
    if info.get("live_check_refused"):
        try:
            state["last_refusal"] = validate_viewer_refusal(info.get("live_check_refusal"))
        except ValueError:
            pass
    if status in ("live", "offline"):
        state["last_verified_status"] = status
        state["last_verified_at"] = time.time()
    if status == "offline":
        state.update(capture_failures=0, capture_retry_until=0)
    # A provider outage can fail before a recorder ever starts, so the
    # short-capture reconnect cooldown alone cannot bound these requests.
    # Keep this streak independent of refusal and capture failures: verified
    # room metadata without playable video is not a recovered capture path.
    if platform_key(ch.get("url", "")) in ("bigo", "tiktok") and not info.get("live_check_refused"):
        if status == "unknown" or (status == "live" and info.get("capture_ready") is False):
            failures = min(8, state.get("probe_failures", 0) + 1)
            interval = _monitor_interval()
            delay = min(max(interval, 900), interval * 2 ** failures)
            state.update(probe_failures=failures, probe_retry_until=time.monotonic() + delay)
            state["due"] = max(state["due"], _monitor_retry_deadline(state))
        elif status in ("live", "offline"):
            was_backed_off = state.get("probe_retry_until", 0) > 0
            state.update(probe_failures=0, probe_retry_until=0)
            if was_backed_off:
                # A fresh explicit refresh may recover before the automatic
                # deadline. Drop only the outage delay, not other cooldowns.
                state["due"] = max(_monitor_retry_deadline(state), min(state["due"], time.monotonic() + _monitor_interval()))


def _monitor_interval():
    try:
        return max(10, min(3600, int(settings.get("monitor_interval", 60))))
    except (ValueError, TypeError, OverflowError):
        return 60


def _monitor_note_refusal(ch_id, ch):
    if channels.get(ch_id) is not ch:
        return
    state = _monitor_state(ch_id, ch)
    state["refusals"] += 1
    # Respect explicit denial/rate limiting; never immediately switch
    # extractors or retry a refused request.
    delay = min(900, max(120, _monitor_interval()) * 2 ** min(state["refusals"] - 1, 3))
    state["refusal_until"] = max(state["refusal_until"], time.monotonic() + delay)
    state["due"] = max(state["due"], state["refusal_until"])
    logger.info("Monitor %s: access refused; next eligible check in %ds", ch_id, delay)


def _monitor_request_recheck(ch_id, ch):
    state = _monitor_state(ch_id, ch)
    state["due"] = max(_monitor_retry_deadline(state), time.monotonic() + 15)


def _monitor_note_capture_end(ch_id, ch, rec):
    """Share one bounded reconnect cooldown across monitor and delayed retry.

    Repeated short captures (including a clean EOF with only a few bytes)
    must not restart at a fixed tight cadence during a provider outage.
    A longer capture resets the streak; explicit stop/offline is not a failure.
    """
    if channels.get(ch_id) is not ch:
        return
    state = _monitor_state(ch_id, ch)
    now = time.monotonic()
    if rec.get("storage_stop") or (rec.get("stopping") and rec.get("capture_interruption") not in ("stalled", "startup_timeout")):
        return
    if rec.get("live_check_status") == "offline":
        state.update(capture_failures=0, capture_retry_until=0)
        return
    # Time spent retrying or stalled after the last actual media growth
    # must not reset the short-capture failure streak.
    elapsed = (rec.get("last_media_at") or rec.get("ended_at") or time.time()) - (rec.get("media_started_at") or rec.get("started_at") or rec.get("created_at") or time.time())
    if elapsed >= 120 and rec.get("bytes", 0) > 0:
        state.update(capture_failures=0, capture_retry_until=0)
        return
    if rec.get("status") not in ("error", "completed"):
        return
    failures = min(8, state.get("capture_failures", 0) + 1)
    try:
        base = max(15, min(300, int(settings.get("retry_delay", 15))))
    except (ValueError, TypeError, OverflowError):
        base = 15
    delay = min(300, base * 2 ** (failures - 1))
    state.update(capture_failures=failures, capture_retry_until=now + delay)
    state["due"] = max(state["due"], state["refusal_until"], now + delay)


async def _monitor_check(ch_id, ch, state):
    started = time.monotonic()
    state["in_flight"] = True
    try:
        await _check_one_channel(ch_id)
        if ch.get("live_check_status") in ("live", "offline") and state["refusal_until"] <= started:
            state["refusals"] = 0
            state["refusal_until"] = 0.0
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Monitor task failed for %s", ch_id)
    finally:
        finished = time.monotonic()
        state["in_flight"] = False
        state["duration_ms"] = round((finished - started) * 1000)
        interval = _monitor_interval()
        # Start-to-start cadence, without immediate retries after slow checks.
        state["due"] = max(_monitor_retry_deadline(state), started + interval, finished + 5)
        logger.info("Monitor %s: %s via %s in %dms", ch_id, ch.get("live_check_status") or "unknown",
                    state.get("check_source") or "unknown", state["duration_ms"])


async def monitor_loop():
    """Bounded independent channel scheduling; no whole-batch barrier."""
    pending = {}
    owners = {}
    last_retention = 0.0
    try:
        while True:
            now = time.monotonic()
            for cid, task in list(pending.items()):
                if task.done():
                    pending.pop(cid)
                    owners.pop(cid, None)
                    if not task.cancelled():
                        task.result()
            for cid, state in list(_monitor_runtime.items()):
                if channels.get(cid) is not state["channel"]:
                    _monitor_runtime.pop(cid, None)
            if not _maintenance_enabled() and not _capture_shutdown and not _state_load_failed:
                candidates = []
                for cid, ch in list(channels.items()):
                    if not (ch.get("monitoring", True) or settings.get("record_on_add", False)):
                        continue
                    if cid in pending or ch.get("recording_id"):
                        continue
                    state = _monitor_state(cid, ch)
                    if not state.get("orphan_writer_hold") and max(state["due"], _monitor_retry_deadline(state)) <= time.monotonic():
                        candidates.append(capture_policy.DueProbe(cid, capture_policy.provider_group(ch.get("url", "")), state["due"]))
                for cid in capture_policy.select_probes(candidates, owners, _MONITOR_CONCURRENCY, _PROVIDER_PROBE_LIMIT):
                    ch = channels[cid]
                    owners[cid] = capture_policy.provider_group(ch.get("url", ""))
                    pending[cid] = asyncio.create_task(_monitor_check(cid, ch, _monitor_state(cid, ch)))
                if now - last_retention >= 3600:
                    last_retention = now
                    try:
                        if await _run_retention_cleanup() is True:
                            last_retention = now - 3540  # retry bounded work in one minute
                    except Exception:
                        # A retention failure must not terminate live monitoring.
                        logger.exception("Retention cleanup failed")
            _operations.pulse("channel_monitor")
            await asyncio.sleep(1)
    finally:
        for task in pending.values():
            task.cancel()
        await asyncio.gather(*pending.values(), return_exceptions=True)


# ── Request models ────────────────────────────────────────────────────────────

class AddChannelRequest(BaseModel):
    url:              str = ""
    platform:         str = ""
    handle:           str = ""
    quality:          str  = ""
    format:           str  = ""
    monitoring:       bool = True
    auto_convert_mp4: bool = False
    delete_original:  bool = False
    record_now:       bool = False
    proxy:            str  = ""
    cookies_file:     str  = ""
    username:         str  = ""
    password:         str  = ""
    extra_args:       str  = ""
    max_duration:     int  = 0
    max_streams:      int  = 0
    notes:            str  = ""

class UpdateChannelRequest(BaseModel):
    monitoring:       Optional[bool] = None
    quality:          Optional[str]  = None
    format:           Optional[str]  = None
    auto_convert_mp4: Optional[bool] = None
    delete_original:  Optional[bool] = None
    proxy:            Optional[str]  = None
    cookies_file:     Optional[str]  = None
    username:         Optional[str]  = None
    password:         Optional[str]  = None
    extra_args:       Optional[str]  = None
    max_duration:     Optional[int]  = None
    max_streams:      Optional[int]  = None
    notes:            Optional[str]  = None

class CutRecordingRequest(BaseModel):
    start_time:       float  # in seconds
    end_time:         float  # in seconds
    title:            Optional[str] = None

_SETTINGS_CAS_BOOLS = frozenset({"pi_mode", "record_on_add", "auto_convert_mp4", "delete_original",
                                "auto_retry", "auto_stop_stalled", "engagement_input", "euler_enabled",
                                "signer_enabled"})
_SETTINGS_CAS_RANGES = {"monitor_interval": (10, 3600), "retention_days": (0, 3650),
                        "minimum_free_gib": (0, 1024), "max_duration": (0, 1440),
                        "max_retries": (1, 50), "retry_delay": (5, 300)}
_SETTINGS_CAS_ENUMS = {"default_quality": ("best", "1080p", "720p", "480p", "worst"),
                       "default_format": ("mp4", "mkv", "ts")}


def _valid_settings_cas_value(key, value):
    if key in _SETTINGS_CAS_BOOLS:
        return type(value) is bool
    if key in _SETTINGS_CAS_RANGES:
        low, high = _SETTINGS_CAS_RANGES[key]
        return type(value) is int and low <= value <= high
    if key in _SETTINGS_CAS_ENUMS:
        return type(value) is str and value in _SETTINGS_CAS_ENUMS[key]
    if key == "cookies_file":
        return type(value) is str and len(value) <= 255
    return False


def _settings_cas_matches(saved, expected):
    # JSON has one number type. Legacy import may have stored retry_delay
    # as 15.0, which a browser serializes back as 15. Never equate bools
    # with integers, and do not coerce strings or other malformed values.
    if type(expected) is int:
        return type(saved) in (int, float) and saved == expected
    return type(saved) is type(expected) and saved == expected


class UpdateSettingsRequest(BaseModel):
    pi_mode:          Optional[bool] = None
    monitor_interval: Optional[int]  = None
    default_quality:  Optional[str]  = None
    default_format:   Optional[str]  = None
    auto_convert_mp4: Optional[bool] = None
    delete_original:  Optional[bool] = None
    record_on_add:    Optional[bool] = None
    auto_retry:       Optional[bool] = None
    max_retries:      Optional[int]  = None
    retry_delay:      Optional[int]  = None
    proxy:            Optional[str]  = None
    cookies_file:     Optional[str]  = None
    extra_args:       Optional[str]  = None
    retention_days:   Optional[int]  = None
    max_duration:     Optional[int]  = None
    webhook_url:      Optional[str]  = None
    auto_stop_stalled: Optional[bool] = None
    minimum_free_gib: Optional[int] = None
    engagement_input: Optional[bool] = None
    euler_enabled: Optional[bool] = None
    signer_enabled: Optional[bool] = None
    expected: Optional[dict] = None

    @model_validator(mode="before")
    @classmethod
    def validate_expected_fields(cls, data):
        # Preserve legacy parsing when no CAS was requested. Validate the raw
        # values in CAS mode before Pydantic can coerce bools, numbers or nulls.
        if not isinstance(data, dict) or "expected" not in data:
            return data
        expected = data["expected"]
        updates = {key: value for key, value in data.items() if key != "expected"}
        if (not isinstance(expected, dict) or not updates or set(expected) != set(updates)
                or any(not _valid_settings_cas_value(key, value) for key, value in updates.items())
                or any(not _valid_settings_cas_value(key, value) for key, value in expected.items())):
            # A malformed CAS request may contain secret or unsupported fields;
            # never return their names or submitted values in the error.
            raise HTTPException(400, "Invalid expected settings fields or values")
        return data

class ReorderRequest(BaseModel):
    order: list[str]

class BulkActionRequest(BaseModel):
    ids:    list[str]
    action: str  # "record" | "stop" | "delete"

class BulkEditRequest(BaseModel):
    ids:     list[str]
    quality: Optional[str]  = None
    format:  Optional[str]  = None

class ImportRequest(BaseModel):
    channels: dict = {}
    settings: dict = {}
    merge:    bool = True


# ── Helper: stop a recording by rec dict ─────────────────────────────────────

def _stop_rec(rec: dict, force: bool = False):
    rec["stopping"] = True
    if pid := rec.get("pid"):
        _kill_proc(pid, force=force)


# ── Channel endpoints ─────────────────────────────────────────────────────────

@app.post("/api/channels")
async def add_channel(req: AddChannelRequest):
    if req.record_now:
        _require_new_work_allowed()
    if req.platform or req.handle:
        if req.url:
            raise HTTPException(400, "Use a platform username or a URL, not both")
        try:
            req.url = channel_url(req.platform, req.handle)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    req.url = _approved_channel_url(req.url)
    _validate_hardened_options(req.model_dump())
    # Validate URL — must be http/https to prevent SSRF
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, "Invalid URL — must start with http:// or https://")
    # Block private/internal IPs to prevent SSRF
    _BLOCKED_HOSTS = (
        "localhost", "127.0.0.1", "::1", "0.0.0.0",
        "169.254.169.254",  # AWS metadata
    )
    hostname = parsed.hostname or ""
    if not hostname:
        raise HTTPException(400, "Invalid URL — missing host")
    if hostname in _BLOCKED_HOSTS:
        raise HTTPException(400, "URL rejected: private/internal host")
    
    # Resolve domain names to verify target IPs are not internal / private.
    # getaddrinfo is blocking — run it in a worker thread so the event loop
    # doesn't stall on slow/unresponsive DNS servers.
    if not HARDENED:
        try:
            resolved_addrs = await asyncio.get_running_loop().getaddrinfo(hostname, None)
            for family, _, _, _, sockaddr in resolved_addrs:
                ip_str = sockaddr[0]
                addr = ipaddress.ip_address(ip_str)
                if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
                    raise HTTPException(400, f"URL rejected: host resolves to private/internal IP ({ip_str})")
        except socket.gaierror:
            # DNS resolution failure will be rejected early
            raise HTTPException(400, "URL rejected: unable to resolve host")
    ch_id    = str(uuid.uuid4())[:8]
    platform = detect_platform(req.url)
    ch = {
        "id": ch_id, "url": req.url, "platform": platform,
        "quality": req.quality, "format": req.format,
        "monitoring":       req.monitoring,
        "auto_convert_mp4": req.auto_convert_mp4,
        "delete_original":  req.delete_original,
        "proxy":            req.proxy,
        "cookies_file":     req.cookies_file,
        "ch_username":      req.username,
        "ch_password":      req.password,
        "extra_args":       req.extra_args,
        "max_duration":     req.max_duration,
        "max_streams":      req.max_streams,
        "notes":            req.notes,
        "created_at":  time.time(),
        "display_name": "", "username": "", "avatar": "", "thumbnail": "",
        "stream_title": "",
        "is_live": False, "last_checked": None, "recording_id": None,
    }
    channels[ch_id] = ch

    async def _fetch_and_record():
        metadata_started_at = time.time()
        generation = _maintenance_state["generation"]
        observation = _monitor_state(ch_id, ch)["observation_token"]
        meta = await fetch_metadata(req.url, proxy=req.proxy, cookies_file=req.cookies_file)
        if meta and channels.get(ch_id) is ch:
            updates = {
                "display_name": meta.get("display_name", ""),
                "username":     meta.get("username", ""),
                "avatar":       meta.get("avatar", ""),
                "thumbnail":    meta.get("thumbnail", ""),
                "stream_title": meta.get("stream_title", ""),
                "is_live":      meta.get("is_live", False),
                "live_check_status": meta.get("live_check_status", "unknown" if meta.get("_lookup_error") else "live" if meta.get("is_live") else "offline"),
                "live_check_message": meta.get("live_check_message"),
                "viewer_count": meta.get("viewer_count"),
                "viewer_checked_at": time.time(),
                "last_checked": time.time(),
            }
            current_observation = (not ch.get("recording_id") and (ch.get("last_checked") or 0) <= metadata_started_at
                                   and _monitor_state(ch_id, ch)["observation_token"] is observation)
            if not current_observation:
                for key in ("is_live", "live_check_status", "live_check_message", "viewer_count", "viewer_checked_at", "last_checked", "stream_title"):
                    updates.pop(key, None)
            else:
                _remember_capture_engine(ch, meta)
                _note_live_evidence(ch_id, ch, meta, updates["live_check_status"])
                if meta.get("live_check_refused"):
                    _monitor_note_refusal(ch_id, ch)
            ch.update(updates)
            _save_state()
            if (current_observation and meta.get("is_live") and meta.get("live_check_status", "live") == "live"
                    and meta.get("capture_ready") is not False and _automatic_capture_allowed(ch_id, ch)
                    and generation == _maintenance_state["generation"]):
                options = dict(automatic=True, expected_channel=ch, expected_generation=generation,
                               expected_observation=_monitor_state(ch_id, ch)["observation_token"])
                if (resolution := meta.get("_bigo_resolution")) is not None:
                    options["bigo_resolution"] = resolution
                rid = await _start_recording_for_channel(ch_id, **options)
                if rid and rid in recordings:
                    recordings[rid]["auto"] = True

    asyncio.create_task(_fetch_and_record())
    if req.record_now:
        asyncio.create_task(_start_recording_for_channel(ch_id))
    _save_state()
    logger.info("Channel added: %s (%s) [%s]", ch_id, platform, req.url)
    return {"id": ch_id, "platform": platform}


def _public_channel(ch: dict) -> dict:
    result={k: v for k, v in ch.items() if k != "ch_password"}
    # Runtime observations are intentionally not restored from disk.
    # Missing, old or inconclusive evidence must not appear as offline.
    observed=ch.get("last_checked")
    max_age=max(120,2*_monitor_interval())
    if type(observed) not in (int,float) or not 0<=time.time()-observed<=max_age:
        status="unknown"
    else:
        status=ch.get("live_check_status")
        if status not in ("live","offline"):
            status="unknown"
    result["live_check_status"]=status
    runtime = _monitor_runtime.get(ch.get("id"))
    known = runtime.get("provider_state") if runtime and runtime["channel"] is ch else None
    result["provider_state"] = capture_policy.fresh_observation(
        capture_policy.observation(status, {}) if status in ("live", "offline") else known, observed, time.time(), max_age)
    if runtime and runtime["channel"] is ch:
        result["monitor_diagnostics"] = {
            "in_flight": runtime["in_flight"],
            "last_duration_ms": runtime.get("duration_ms"),
            "next_check_at": (time.time() + max(0, runtime["due"] - time.monotonic())
                              if not ch.get("recording_id") and not runtime["in_flight"] and not runtime.get("orphan_writer_hold")
                              and (ch.get("monitoring", True) or settings.get("record_on_add", False))
                              and not _maintenance_enabled() else None),
            "orphan_writer_hold": bool(runtime.get("orphan_writer_hold")),
            "access_refusals": runtime["refusals"],
            "source": runtime.get("check_source"),
            "capture_ready": runtime.get("capture_ready"),
            "storage_blocked": bool(runtime.get("storage_blocked")),
            "last_refusal": runtime.get("last_refusal"),
            "last_verified_status": runtime.get("last_verified_status"),
            "last_verified_at": runtime.get("last_verified_at"),
        }
    if status=="unknown":
        result["live_check_message"]=(ch.get("live_check_message") if ch.get("live_check_status") == "unknown" else None) or "Live status not recently verified."
        result["viewer_count"]=None
    return result


@app.get("/api/channels")
async def list_channels():
    result = []
    # Look up each idle channel's previous session in ONE pass rather than a
    # full history scan per channel. Skip history if every channel is active.
    idle_ids = {ch.get("id") for ch in channels.values()
                if not ch.get("recording_id") or ch.get("recording_id") not in recordings}
    recent = {}
    if idle_ids:
        for row in recordings.values():
            cid = row.get("channel_id")
            if cid not in idle_ids or row.get("status") not in ("completed", "error"):
                continue
            stamp = row.get("ended_at") or row.get("created_at", 0)
            if cid not in recent or stamp > recent[cid][0]:
                recent[cid] = (stamp, row)
    for ch in channels.values():
        c = _public_channel(ch)
        checked_at = c.get("viewer_checked_at")
        c["viewer_age_seconds"] = max(0, round(time.time() - checked_at)) if checked_at else None
        if not c.get("is_live") or not checked_at or c["viewer_age_seconds"] > SAMPLE_MAX_AGE:
            c["viewer_count"] = None
        rec_id = c.get("recording_id")
        c["viewer_access_refused"] = False
        if rec_id and rec_id in recordings:
            r = recordings[rec_id]
            c["viewer_access_refused"] = _viewer_access_refused(r)
            if c["viewer_access_refused"]:
                c["viewer_refusal"] = _public_viewer_refusal(r)
                c["viewer_count"] = None
            c["rec_status"]  = r["status"]
            c["rec_engine"] = r.get("capture_engine")
            c["rec_bytes"]   = r.get("bytes", 0)
            c["rec_speed"]   = r.get("speed")
            c["rec_started"] = r.get("started_at")
            c["rec_media_started_at"] = r.get("media_started_at")
            c["rec_last_media_at"] = r.get("last_media_at")
            c["rec_stopping"] = bool(r.get("stopping"))
            c["rec_id"]      = rec_id
            c["viewer_peak"] = observed_viewer_peak(r.get("viewer_samples", []))
        else:
            c["rec_status"] = None; c["rec_bytes"] = 0
            c["rec_speed"]  = None; c["rec_started"] = None; c["rec_id"] = None
            c["rec_media_started_at"] = None
            c["rec_last_media_at"] = None
            c["rec_stopping"] = False
            # Expose the most recent finished session so the UI log viewer
            # can show its log after a recording ends.
            if last := recent.get(ch.get("id")):
                c["last_rec_id"] = last[1]["id"]
        result.append(c)
    return sorted(result, key=lambda x: (x.get("sort_order", 9999), -x["created_at"]))


@app.patch("/api/channels/{ch_id}")
async def update_channel(ch_id: str, req: UpdateChannelRequest):
    if ch_id not in channels:
        raise HTTPException(404, "Not found")
    _validate_hardened_options(req.model_dump(exclude_none=True))
    for field, val in req.model_dump(exclude_none=True).items():
        # username/password map to ch_username/ch_password to avoid clash with metadata field
        if field == "username":
            channels[ch_id]["ch_username"] = val
        elif field == "password":
            channels[ch_id]["ch_password"] = val
        else:
            channels[ch_id][field] = val
    _save_state()
    return _public_channel(channels[ch_id])


@app.post("/api/channels/{ch_id}/record")
async def record_channel(ch_id: str):
    _require_new_work_allowed()
    if _capture_shutdown or _state_load_failed:
        raise HTTPException(503, "Recording admission is unavailable during shutdown or state recovery")
    ch = channels.get(ch_id)
    if not ch:
        raise HTTPException(404, "Channel not found")
    existing = ch.get("recording_id")
    if existing and existing in recordings and recordings[existing]["status"] in ("recording", "starting"):
        raise HTTPException(400, "Already recording")
    if _monitor_state(ch_id, ch).get("orphan_writer_hold"):
        raise HTTPException(409, "Previous capture writer needs offline review; do not start a duplicate")
    if not _space_available():
        raise HTTPException(507, "Free disk space below recording reserve")
    rec_id = await _start_recording_for_channel(ch_id)
    if not rec_id:
        _require_new_work_allowed()
        if not _space_available():
            raise HTTPException(507, "Free disk space below recording reserve")
        if not _capture_capacity_available():
            raise HTTPException(409, "Simultaneous capture limit reached")
        raise HTTPException(409, "Already recording or finalizing")
    return {"rec_id": rec_id}


@app.post("/api/channels/{ch_id}/stop")
async def stop_channel(ch_id: str):
    ch = channels.get(ch_id)
    if not ch:
        raise HTTPException(404, "Not found")
    rec_id = ch.get("recording_id")
    if not rec_id or rec_id not in recordings:
        raise HTTPException(400, "Not recording")
    _stop_rec(recordings[rec_id], force=False)
    return {"ok": True}


@app.post("/api/channels/{ch_id}/kill")
async def kill_channel(ch_id: str):
    ch = channels.get(ch_id)
    if not ch:
        raise HTTPException(404, "Not found")
    rec_id = ch.get("recording_id")
    if not rec_id or rec_id not in recordings:
        raise HTTPException(400, "Not recording")
    rec = recordings[rec_id]
    _stop_rec(rec, force=True)
    # Give run_recording's finally block a moment to reap the process tree,
    # otherwise a monitor tick can start a new recording while the old
    # yt-dlp/ffmpeg processes are still dying.
    for _ in range(20):
        await asyncio.sleep(0.25)
        if rec.get("status") not in ("recording", "starting"):
            break
    # Only the recording task may release its channel and mark completion.
    return {"ok": True, "stopping": rec.get("status") in ("recording", "starting")}


@app.post("/api/channels/{ch_id}/refresh")
async def refresh_channel(ch_id: str):
    ch = channels.get(ch_id)
    if not ch:
        raise HTTPException(404, "Not found")
    state = _monitor_state(ch_id, ch)
    return await capture_policy.shared_refresh(state, lambda: _refresh_channel_once(ch_id, ch))


async def _refresh_channel_once(ch_id, ch):
    if channels.get(ch_id) is not ch:
        raise HTTPException(404, "Not found")
    metadata_started_at = time.time()
    generation = _maintenance_state["generation"]
    state = _monitor_state(ch_id, ch)
    if state["refusal_until"] > time.monotonic():
        # Do not bypass an explicit provider refusal by manually refreshing.
        return _public_channel(ch)
    observation = state["observation_token"]
    # Re-detect platform in case it was saved as Unknown
    if ch.get("platform") == "Unknown" or not ch.get("platform"):
        channels[ch_id]["platform"] = detect_platform(ch["url"])
    proxy = ch.get("proxy") or settings.get("proxy", "")
    if ch.get("cookies_file"):
        meta = await fetch_metadata(ch["url"], proxy=proxy, cookies_file=ch["cookies_file"])
    else:
        meta = await fetch_metadata(ch["url"], proxy=proxy)
    if meta:
        updates = {
            "display_name": meta.get("display_name") or ch.get("display_name") or "",
            "username":     meta.get("username")     or ch.get("username") or "",
            "avatar":       meta.get("avatar")       or ch.get("avatar", ""),
            "thumbnail":    meta.get("thumbnail")    or ch.get("thumbnail", ""),
            "stream_title": meta.get("stream_title") or ch.get("stream_title", ""),
        }
        updates["live_check_status"] = meta.get("live_check_status", "unknown" if meta.get("_lookup_error") else "live" if meta.get("is_live") else "offline")
        updates["live_check_message"] = meta.get("live_check_message") or ("Live check could not complete. Automatic checks will continue." if meta.get("_lookup_error") else None)
        updates["last_checked"] = time.time()
        if not meta.get("_lookup_error"):
            updates["is_live"] = meta.get("is_live", False)
            updates["viewer_count"] = meta.get("viewer_count")
            updates["viewer_checked_at"] = time.time()
        if channels.get(ch_id) is not ch:
            raise HTTPException(404, "Not found")
        current_observation = (not ch.get("recording_id") and (ch.get("last_checked") or 0) <= metadata_started_at
                               and _monitor_state(ch_id, ch)["observation_token"] is observation)
        if not current_observation:
            for key in ("is_live", "live_check_status", "live_check_message", "viewer_count", "viewer_checked_at", "last_checked", "stream_title"):
                updates.pop(key, None)
        channels[ch_id].update(updates)
        if current_observation:
            _remember_capture_engine(ch, meta)
            _note_live_evidence(ch_id, ch, meta, updates["live_check_status"])
            if meta.get("live_check_refused"):
                _monitor_note_refusal(ch_id, ch)
            if (meta.get("is_live") and updates["live_check_status"] == "live"
                    and meta.get("capture_ready") is not False and _automatic_capture_allowed(ch_id, ch)
                    and generation == _maintenance_state["generation"]):
                options = dict(automatic=True, expected_channel=ch, expected_generation=generation,
                               expected_observation=_monitor_state(ch_id, ch)["observation_token"])
                if (resolution := meta.get("_bigo_resolution")) is not None:
                    options["bigo_resolution"] = resolution
                rid = await _start_recording_for_channel(ch_id, **options)
                if rid and rid in recordings:
                    recordings[rid]["auto"] = True
    if channels.get(ch_id) is not ch:
        raise HTTPException(404, "Not found")
    _save_state()
    return _public_channel(ch)


@app.delete("/api/channels/{ch_id}")
async def delete_channel(ch_id: str):
    ch = channels.pop(ch_id, None)
    if not ch:
        raise HTTPException(404, "Not found")
    rec_id = ch.get("recording_id")
    if rec_id and rec_id in recordings:
        _stop_rec(recordings[rec_id], force=False)
        # Brief wait for recording cleanup so the finally block in run_recording
        # can still find the channel entry to clear recording_id
        await asyncio.sleep(0.5)
    _save_state()
    logger.info("Channel deleted: %s", ch_id)
    return {"ok": True}


@app.post("/api/channels/reorder")
async def reorder_channels(req: ReorderRequest):
    for i, ch_id in enumerate(req.order):
        if ch_id in channels:
            channels[ch_id]["sort_order"] = i
    _save_state()
    return {"ok": True}


@app.post("/api/channels/bulk")
async def bulk_action(req: BulkActionRequest):
    if req.action == "record":
        _require_new_work_allowed()
    results = []
    for ch_id in req.ids:
        try:
            if req.action == "record":
                rid = await _start_recording_for_channel(ch_id)
                results.append({"id": ch_id, "ok": bool(rid)})
            elif req.action == "stop":
                ch = channels.get(ch_id)
                if ch and ch.get("recording_id"):
                    rec = recordings.get(ch["recording_id"])
                    if rec:
                        _stop_rec(rec, force=False)
                results.append({"id": ch_id, "ok": True})
            elif req.action == "delete":
                ch = channels.pop(ch_id, None)
                if ch:
                    rec_id = ch.get("recording_id")
                    if rec_id and rec_id in recordings:
                        _stop_rec(recordings[rec_id], force=False)
                results.append({"id": ch_id, "ok": True})
        except Exception:
            results.append({"id": ch_id, "ok": False})
    _save_state()
    return {"results": results}


@app.post("/api/channels/bulk-edit")
async def bulk_edit(req: BulkEditRequest):
    updated = 0
    for ch_id in req.ids:
        if ch_id not in channels:
            continue
        if req.quality is not None:
            channels[ch_id]["quality"] = req.quality
        if req.format is not None:
            channels[ch_id]["format"] = req.format
        updated += 1
    _save_state()
    return {"ok": True, "updated": updated}


# ── Recording endpoints ───────────────────────────────────────────────────────

def _library_media_path(rec: dict) -> Optional[Path]:
    fp = rec.get("filepath")
    if not fp or _local_path_requires_review(rec):
        return None
    try:
        path = _media_path(fp) if HARDENED else Path(fp)
        if _removal_stage_present(path) or any(part.startswith(".streamrec-removal-") for part in path.parts):
            return None
        info = path.stat()
        return path if stat.S_ISREG(info.st_mode) and info.st_size > 0 else None
    except (ValueError, OSError, TypeError):
        return None


async def _measure_recording_duration(rec: dict):
    path = _library_media_path(rec)
    if path is None:
        return
    # Duration and technical metadata come from the same bounded local probe.
    try:
        before = path.stat()
        async with _proc_semaphore:
            metadata = await probe_media(path)
        after = path.stat()
        if rec.get("filepath") and _library_media_path(rec) == path and (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            if metadata:
                rec["media_metadata"] = validate_media_metadata(metadata)
                if media_duration(metadata.get("duration_seconds")) is not None:
                    rec["duration_seconds"] = metadata["duration_seconds"]
            rec["duration_checked"] = True
            rec["media_metadata_checked"] = True
            _save_state()
    except Exception:
        logger.debug("Could not measure recording duration", exc_info=True)


async def _library_duration_worker():
    # Bound both row visits and subprocess work per tick. A dictionary
    # mutation invalidates the iterator; retry next tick, never walk every
    # recording or stat thousands of files in one turn.
    scan = None
    owner = None
    while True:
        _operations.pulse("media_backfill")
        await asyncio.sleep(5)
        if _maintenance_enabled():
            continue
        if scan is None or owner is not recordings:
            owner = recordings
            scan = iter(owner.items())
        busy = {c.get("recording_id") for c in channels.values()}
        pending = []
        try:
            for _ in range(256):
                rid, rec = next(scan)
                if (rid not in busy and rid not in _backup_busy and rec.get("status") in FINISHED
                        and not rec.get("media_metadata_checked") and not rec.get("media_metadata")
                        and not _recording_finalizing(rid, rec) and rec.get("filepath")):
                    pending.append((rid, rec))
                    if len(pending) >= 8:
                        break
        except (StopIteration, RuntimeError):
            scan = None
        for rid, rec in pending:
            if _maintenance_enabled():
                break
            if recordings.get(rid) is rec and rid not in _backup_busy and not _recording_finalizing(rid, rec):
                _metadata_backfill_busy.add(rid)
                try:
                    await _measure_recording_duration(rec)
                finally:
                    _metadata_backfill_busy.discard(rid)


def _library_has_media_or_backup(rec: dict) -> bool:
    return bool(_library_media_path(rec) or rec.get("backup"))


def _recording_display_name(rec):
    ch = channels.get(rec.get("channel_id"), {})
    return rec.get("account_display_name") or rec.get("account_username") or ch.get("display_name") or _username_from_url(rec.get("url") or "")


def _public_recording(rec: dict) -> dict:
    r = dict(rec)
    for key in ("log", "pid", "_viewer_probe_at", "_verified_room_observation", "duration_checked", "media_metadata_checked", "capture_identity", "capture_journal", "capture_path", "capture_recovery_review", "capture_stage_review", "backup_checksum_required"):
        r.pop(key, None)
    r.pop("backup_removal",None)
    r["viewer_refusal"] = _public_viewer_refusal(rec)
    if rec.get("storage_stop"):
        r["capture_interruption"] = "storage"
    r["broadcast_key"] = broadcast_key(rec)
    r["viewer_summary"] = viewer_summary(r.pop("viewer_samples", []))
    r.pop("like_samples", None)
    r["signer_room_user_sample_count"] = len(r.pop("signer_room_user_samples", []))
    r["engagement_intervals"] = len(r.pop("engagement_windows", []))
    r["transcript_count"] = len(r.pop("transcript",[]))
    r["chat_replay_count"] = len(r.pop("chat_replay", []))
    r.pop("chat_replay_revision", None)
    r.pop("chat_replay_source", None)
    local = _library_media_path(rec)
    r["local_available"] = bool(local)
    r["capture_health"] = capture_policy.capture_summary(rec, finalizing=rec.get("id") in _finalizing_ids, local=bool(local))
    r["backup_status"] = _backup_record_status(rec, local_path=local)
    r["backup_playback"] = _mounted_backup_available(rec, local_path=local)
    r["duration_seconds"] = media_duration(rec.get("duration_seconds"))
    if ch_id := rec.get("channel_id"):
        ch = channels.get(ch_id, {})
        r["channel_thumbnail"] = ch.get("thumbnail", "")
        r["channel_display_name"] = _recording_display_name(rec)
        r["channel_avatar"] = ch.get("avatar", "")
    return r


@app.get("/api/recordings")
async def list_recordings():
    return sorted((_public_recording(r) for r in recordings.values()), key=lambda x: x["created_at"], reverse=True)


@app.get("/api/library")
async def list_library():
    accounts, _ = build_library(channels, recordings, local_exists=_library_media_path)
    return {"accounts": accounts}


_ACCOUNT_TOTAL_FIELDS = ("recordings", "live_recordings", "clips", "duration_seconds",
                         "unknown_durations", "bytes", "local_bytes", "backup_only")


def _account_totals(accounts):
    totals = dict.fromkeys(_ACCOUNT_TOTAL_FIELDS, 0)
    for account in accounts:
        for field in totals:
            totals[field] += account[field]
    totals["duration_seconds"] = round(totals["duration_seconds"], 3)
    return totals


@app.get("/api/library/accounts/page")
async def library_accounts_page(page: int = 0, page_size: int = LIBRARY_PAGE_SIZE,
                                q: str = "", sort: str = "recent"):
    """Return one account page, with totals across the entire filtered scope."""
    if (type(page) is not int or page < 0 or type(page_size) is not int
            or not 1 <= page_size <= MAX_LIBRARY_PAGE_SIZE):
        raise HTTPException(400, "Invalid library page")
    if not isinstance(q, str) or len(q) > 256:
        raise HTTPException(400, "Invalid library filter")
    if sort not in ("recent", "duration", "count", "name", "peak"):
        raise HTTPException(400, "Invalid account library sort")

    accounts, _ = build_library(channels, recordings, local_exists=_library_media_path)
    needle = q.lower()
    rows = [a for a in accounts if not needle or any(
        needle in str(a.get(field) or "").lower() for field in ("name", "handle", "platform"))]

    def sort_key(a):
        name = a["name"].casefold()
        metric = {"recent": -(a["latest_at"] or 0), "duration": -a["duration_seconds"],
                  "count": -a["recordings"], "name": name,
                  "peak": -(a["peak_viewers"] if a["peak_viewers"] is not None else -1)}[sort]
        # A stable identity breaks ties, including identical display names.
        return (a["platform"].casefold(), a["platform"], metric, name, a["id"])

    rows.sort(key=sort_key)
    by_platform = {}
    for account in rows:
        by_platform.setdefault(account["platform"], []).append(account)
    total = len(rows)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages - 1)
    return {"accounts": rows[page * page_size:(page + 1) * page_size],
            "total": total, "page": page, "page_size": page_size, "pages": pages,
            "totals": _account_totals(rows),
            "platforms": [{"platform": platform, "total": len(group), "totals": _account_totals(group)}
                          for platform, group in by_platform.items()]}


@app.get("/api/library/all")
async def all_library_recordings():
    return {"recordings": sorted((_public_recording(r) for r in recordings.values() if _backup_eligible(r)), key=lambda r:r.get("created_at",0), reverse=True)}


@app.get("/api/library/page")
async def library_page(account_id: str = "all", page: int = 0, page_size: int = LIBRARY_PAGE_SIZE,
                       q: str = "", tag: str = "", collection: str = "", day_start: float | None = None,
                       day_end: float | None = None, sort: str = "recent"):
    """Bounded response; existing complete-library routes remain compatible."""
    account = None
    if account_id == "all":
        rows = (rec for rec in recordings.values() if _backup_eligible(rec))
    else:
        if not re.fullmatch(r"[a-f0-9]{24}", account_id):
            raise HTTPException(400, "Invalid account library identifier")
        accounts, members = build_library(channels, recordings, local_exists=_library_media_path)
        account = next((a for a in accounts if a["id"] == account_id), None)
        if account is None:
            raise HTTPException(404, "Account library not found")
        rows = members[account_id]
    try:
        result = query_library(rows, q=q, tag=tag, collection=collection, day_start=day_start,
                               day_end=day_end, sort=sort, page=page, page_size=page_size,
                               display_name=_recording_display_name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    result["recordings"] = [_public_recording(rec) for rec in result["recordings"]]
    result["account"] = account
    return result


@app.get("/api/library/transcripts")
async def search_library_transcripts(q: str):
    query=q.strip().casefold()
    if not 2<=len(query)<=128:
        raise HTTPException(400,"Enter 2–128 search characters")
    matches=[]
    for rec in sorted(recordings.values(),key=lambda r:r.get("created_at",0),reverse=True):
        if not rec.get("transcript") or not _library_has_media_or_backup(rec):
            continue
        for cue in rec["transcript"]:
            if query in cue["text"].casefold():
                matches.append({"id":rec["id"],"filename":rec.get("filename"),"account":rec.get("account_display_name") or rec.get("account_username"),**cue})
                if len(matches)>=100:
                    return {"matches":matches,"limit":100}
    return {"matches":matches,"limit":100}


@app.get("/api/library/{account_id}/recordings")
async def account_recordings(account_id: str):
    accounts, members = build_library(channels, recordings, local_exists=_library_media_path)
    account = next((a for a in accounts if a["id"] == account_id), None)
    if account is None:
        raise HTTPException(404, "Account library not found")
    return {"account": account, "recordings": sorted((_public_recording(r) for r in members[account_id]), key=lambda r: r.get("created_at", 0), reverse=True)}


def _recording_finalizing(rec_id: str, rec: dict) -> bool:
    return rec_id in _finalizing_ids or rec_id in _clip_busy or rec_id in _transcription_busy or (rec.get("status") not in ("recording", "starting") and any(
        c.get("recording_id") == rec_id for c in channels.values()))


# ── Recording backup management (host rclone bridge) ──────────────────────────
_backup_task = None
_backup_busy = set()
_backup_operations = set()
_EVICTION_PENDING = "Local removal pending or interrupted; check backup again"
_SYNC_PENDING = "Backup synchronization pending or interrupted; check again"
_RECOVERY_PENDING = "Catalog recovery pending or interrupted; check again"


def _local_path_requires_review(rec):
    if rec.get("backup_error") in (_RECOVERY_PENDING,_UNMANAGED_DELETE_PENDING):
        return True
    if "backup_removal" not in rec:
        return False
    review=rec["backup_removal"]
    if not state_store.valid_removal_review(review):
        return True
    if review["phase"]=="restore_prepared":
        return True
    if review["phase"]=="restored":
        if review["schema"]==2:
            return _removal_observation(rec,review,historical=True)=="changed"
        # Legacy restored witnesses retain the old inode. Require the
        # historical receipt's actual post-restore three-field observation.
        try:
            path=_removal_path(rec)
            if _removal_stage_present(path):return True
            parent=path.parent.lstat()
            if str(path)!=review["path"] or [parent.st_dev,parent.st_ino]!=review["parent"]:
                return True
            try:info=path.lstat()
            except FileNotFoundError:return False
            return (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                    or (rec.get("backup") or {}).get("signature")!=_backup_signature(path))
        except (OSError,ValueError,TypeError,RuntimeError,KeyError):
            return True
    observed=_removal_observation(rec,review,historical=review["phase"] in state_store.REMOVAL_TERMINAL)
    if review["phase"] in ("completed","reconciled_absent"):
        return observed!="absent"
    return observed=="changed"


def _require_local_path_reviewed(rec):
    if _local_path_requires_review(rec):
        raise HTTPException(409,"Local pathname requires reconciliation")
    if rec.get("filepath"):
        try:
            path=Path(rec["filepath"]).resolve()
            if _removal_stage_present(path) or any(part.startswith(".streamrec-removal-") for part in path.parts):
                raise HTTPException(409,"Local removal stage requires reconciliation")
        except (OSError,ValueError,TypeError):
            raise HTTPException(409,"Local pathname requires reconciliation") from None
_backup_progress = {"running": False, "action": None, "done": 0, "total": 0, "last_finished": None, "error": None}
_backup_job = None


def _write_backup_job(job):
    if not _metadata_owner_current():
        raise RuntimeError("Metadata ownership requires reconciliation")
    state_store.write_job(STATE_FILE,job,owner=_state_owner_check)


def _journal_backup():
    if _backup_job is not None:
        _write_backup_job(_backup_job)


_RESTART_REVIEW = "Application restarted; review and resume remaining files"


def _sync_retry_scope():
    # The logical vault marker survives an authorized remount. A changed
    # destination, mirror or verification mode starts a new retry generation.
    def stable(identity):
        if valid_mounted_identity(identity) and identity.get("marker"):
            return {"marker": identity["marker"]}
        return identity
    legacy = settings.get("backup_legacy_nested_destination") or {}
    binding = [settings.get("backup_destination"), stable(settings.get("backup_destination_identity")),
               legacy.get("destination"), stable(legacy.get("identity")),
               [(t["destination"], stable(t.get("identity"))) for t in _mirror_targets()],
               _fast_mounted_backup_enabled()]
    return hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _sync_retry_key(rec, scope):
    # Only bind to stable, inexpensive evidence; retries after a corrected
    # policy are isolated from the previous destination. Do not hash local
    # media as part of queue admission or persist paths in the diagnostic.
    ref = rec.get("backup") or {}
    return hashlib.sha256(json.dumps([scope, ref.get("media"), ref.get("md5"), ref.get("metadata_md5")],
                                     separators=(",", ":")).encode()).hexdigest()


def _sync_retry_ready(rec, scope, now):
    retry = rec.get("backup_retry")
    if not isinstance(retry, dict) or retry.get("key") != _sync_retry_key(rec, scope):
        return True
    retry_at = retry.get("retry_at")
    return type(retry_at) in (int, float) and retry_at <= now


def _sync_retry_public(rec, scope):
    retry = rec.get("backup_retry")
    if (not isinstance(retry, dict) or not retry.get("attempts")
            or retry.get("key") != _sync_retry_key(rec, scope)):
        return None
    return {key: retry.get(key) for key in ("attempts", "retry_at", "history")}


def _settle_sync_retry(rec):
    prior = rec.get("backup_retry")
    if isinstance(prior, dict):
        rec["backup_retry"] = {**prior, "attempts": 0, "retry_at": 0}


def _defer_automatic_sync(job):
    # Only explicit worker-wide failures can close the circuit; a per-object
    # timeout, missing file or access problem must not starve other recordings.
    delay = 120
    now = time.time()
    prior = _backup_progress.get("deferred")
    scope = _sync_retry_scope()
    if isinstance(prior, dict) and prior.get("scope") == scope and prior.get("until", 0) >= now - 3600:
        delay = min(1800, max(120, (prior.get("delay") or 120) * 2))
    deferred = {"scope": scope, "until": now + delay, "delay": delay}
    job["deferred"] = deferred
    _backup_progress["deferred"] = deferred


def _sync_destination_deferred():
    deferred = _backup_progress.get("deferred")
    return (isinstance(deferred, dict) and type(deferred.get("until")) in (int, float)
            and deferred["until"] > time.time() and deferred.get("scope") == _sync_retry_scope())


def _replan_sync_after_restart(job):
    if (job.get("action") != "sync" or not settings.get("backup_auto")
            or not job.get("destination") or job["destination"] != settings.get("backup_destination")
            or job.get("mirrors", []) != _mirror_targets()):
        return False
    old = job.get("destination_identity")
    current = settings.get("backup_destination_identity")
    enrolled = same_persistent_mount(old, current)
    if old != current and not enrolled:
        return False
    # Older journals didn't distinguish periodic from manual sync. Limit
    # migration to restart records for the same explicitly enrolled vault.
    if "automatic_sync" not in job:
        return enrolled and job.get("state") == "interrupted" and job.get("error") == _RESTART_REVIEW
    return job["automatic_sync"] is True and (
        job.get("state") == "running" or
        (job.get("state") == "interrupted" and job.get("restart_pending") is True)
    )


def _recover_backup_jobs():
    global _backup_job
    for job in state_store.jobs(STATE_FILE):
        deferred = job.get("deferred")
        if (isinstance(deferred, dict) and "deferred" not in _backup_progress
                and type(deferred.get("until")) in (int, float)
                and deferred["until"] < time.time() + 3600
                and deferred.get("scope") == _sync_retry_scope()):
            _backup_progress["deferred"] = deferred
        if _replan_sync_after_restart(job):
            # Never replay stale IDs or proofs. The monitor checks the live
            # destination and rebuilds the queue from current receipt state.
            job.update(state="cancelled", current=None, current_file=None, finished_at=time.time(),
                       error="Restarted. Automatic sync will recheck eligible recordings.")
            _write_backup_job(job)
            _backup_progress["last_periodic_finished"] = None
            continue
        if job.get("state") in ("running", "pausing", "cancelling"):
            job["state"] = "interrupted"
            job.setdefault("automatic_sync", False)
            job["error"] = _RESTART_REVIEW
            _write_backup_job(job)
        if _backup_job is None and job.get("state") in ("paused", "interrupted"):
            _backup_job = job
            _backup_progress.update(running=False, action=job["action"], done=job["done"], total=len(job["ids"]), error=job.get("error"))


def _job_public(job):
    if not job:
        return None
    return {k: v for k,v in job.items() if k not in ("ids", "destination_identity", "catalog_target")}


class BackupBulkRequest(BaseModel):
    ids: list[str]
    action: str
    confirm_remove: bool = False
    confirm_mounted_remove: bool = False


class BackupJobControl(BaseModel):
    action: str


class BackupCatalogRequest(BaseModel):
    metadata: list[str]
    legacy: bool = Field(default=False, strict=True)
    confirm_mounted_recovery: bool = Field(default=False, strict=True)





class BackupSettingsRequest(BaseModel):
    destination: str
    auto_sync: bool = False
    interval_minutes: int = 30
    mirrors: list[str] | None = None
    auto_cleanup: bool | None = None
    keep_local_days: int | None = None
    confirm_cleanup: bool = False
    fast_mounted_checks: bool | None = None


def _mirror_targets():
    return [m for m in (settings.get("backup_mirrors") or []) if isinstance(m,dict) and m.get("destination")]


def _all_receipts(rec):
    return [ref for ref in [rec.get("backup"), *rec.get("backup_copies", [])] if isinstance(ref,dict)]


def _backup_receipt_location(ref):
    """Only the explicitly approved parent and its historical nested folder."""
    root = settings.get("backup_destination") or ""
    if root and ref.get("destination") == root:
        return {"destination": root, "identity": settings.get("backup_destination_identity")}
    legacy = settings.get("backup_legacy_nested_destination")
    if (root.startswith("/") and isinstance(legacy, dict)
            and legacy.get("destination") == root.rstrip("/") + "/StreamRec"
            and ref.get("destination") == legacy["destination"] and legacy.get("identity") is not None):
        return legacy
    return None


def _fast_mounted_backup_enabled():
    return (settings.get("backup_fast_mounted_checks") is True
            and settings.get("backup_destination_kind") == "mounted_folder"
            and bool(settings.get("backup_destination_identity"))
            and (settings.get("backup_destination") or "").startswith("/")
            and not _mirror_targets() and not settings.get("backup_auto_cleanup"))


def _catalog_location(legacy=False):
    root = settings.get("backup_destination") or ""
    if not root:
        return None
    target = _backup_receipt_location({"destination": root.rstrip("/") + "/StreamRec" if legacy else root})
    if target is None:
        return None
    identity = target["identity"]
    return {"destination": target["destination"], "identity": dict(identity) if isinstance(identity, dict) else identity}


def _catalog_job_location(job):
    quick = job.get("quick_recover", False)
    legacy = job.get("catalog_legacy", False)
    target = _catalog_location(legacy is True)
    # Historical journal jobs are always full-check, primary-destination jobs.
    saved_target = job.get("catalog_target", {"destination": job.get("destination"), "identity": job.get("destination_identity")})
    if (type(quick) is not bool or type(legacy) is not bool or not target or target != saved_target
            or job.get("destination") != settings.get("backup_destination")
            or job.get("destination_identity") != settings.get("backup_destination_identity")
            or job.get("mirrors", []) != _mirror_targets()
            or quick != _fast_mounted_backup_enabled()):
        raise RuntimeError("Catalog destination or verification mode changed; cancel and select recordings again")
    return target


def _catalog_fast_supported(worker):
    version = worker.get("catalog_record_fast_protocol")
    return type(version) is int and version == 1


def _valid_catalog_metadata(relative):
    return (isinstance(relative, str)
            and re.fullmatch(r"StreamRec/[A-Za-z0-9_.-]{1,180}/[A-Za-z0-9_.-]{1,180}/[A-Za-z0-9_-]{1,64}/[0-9a-f]{32}/recording-[0-9a-f]{32}\.json", relative) is not None
            and all(part not in (".", "..") for part in relative.split("/")))


def _store_receipt(rec, ref, primary=False):
    def key(c):
        identity = c.get("destination_identity")
        if valid_mounted_identity(identity) and "marker" in identity:
            return (c.get("destination"), identity["marker"])
        return (c.get("destination"), identity)
    copies=[c for c in _all_receipts(rec) if key(c)!=key(ref)]
    if primary or not rec.get("backup"):
        rec["backup"]=ref
        rec["backup_copies"]=copies
    else:
        old_primary=rec["backup"]
        rec["backup_copies"]=[c for c in copies if key(c)!=key(old_primary)]+[ref]


def _commit_receipt_state(rec, update, *, fields=("backup", "backup_copies", "backup_error", "backup_checksum_required","backup_removal"), backup_policy=None,
                          recording_precondition=None, previous_export=None, exclusive_path=False):
    """Publish only a committed SQLite receipt; preserve missing fields on failure."""
    if not _metadata_owner_current():
        raise RuntimeError("Metadata ownership requires reconciliation")
    if _state_owner_check is not None:
        from copy import deepcopy
        if recordings.get(rec.get("id")) is not rec:
            raise RuntimeError("Recording ownership changed")
        if recording_precondition is None:
            recording_precondition=_publication_precondition(rec,_state_owner_revision,
                exclusive_path=exclusive_path or _removal_unresolved(rec))
        if backup_policy is None:
            backup_policy=deepcopy(_removal_policy_snapshot())
    if previous_export is None and _state_export_current and _state_export_proof is not None:
        previous_export=_state_export_proof
    previous = {key:rec[key] for key in fields if key in rec}
    try:
        update()
        options = {k:v for k,v in (("backup_policy",backup_policy),
            ("recording_precondition",recording_precondition),("previous_export",previous_export)) if v is not None}
        if _save_state_sync(durable=True,**options):
            return
    except BaseException:
        for key in fields:
            if key in previous: rec[key] = previous[key]
            else: rec.pop(key, None)
        raise
    for key in fields:
        if key in previous: rec[key] = previous[key]
        else: rec.pop(key, None)
    raise RuntimeError("Could not persist backup receipt")


def _receipt_metadata_matches(ref, metadata):
    """Reproduce the exact worker sidecar commitment, without reading media."""
    try:
        if not isinstance(ref,dict) or not _valid_catalog_metadata(ref.get("metadata")):
            return False
        parts = ref["metadata"].split("/")
        media = ref["media"].split("/")
        if (parts[3] != metadata["id"] or parts[4] != ref["md5"]
                or parts[5] != "recording-"+ref["metadata_md5"]+".json"
                or media[:-1] != parts[:-1]
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,180}",media[-1])
                or media[-1] in (".","..") or re.fullmatch(r"recording-[0-9a-f]{32}\.json",media[-1])
                or type(ref["bytes"]) is not int or not 0<ref["bytes"]<2**63-1
                or type(ref["metadata_bytes"]) is not int or not 0<ref["metadata_bytes"]<=16*1024**2):
            return False
        payload = json.dumps({"schema":1,"media":ref["media"],"md5":ref["md5"],"bytes":ref["bytes"],
                              "recording":metadata},ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
        return len(payload)==ref["metadata_bytes"] and hashlib.md5(payload,usedforsecurity=False).hexdigest()==ref["metadata_md5"]
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError,RecursionError):
        return False


def _receipt_proof_mode(ref, quick):
    if not isinstance(ref,dict):
        return False
    if quick:
        checked = ref.get("quick_checked_at")
        return (ref.get("verification_method")=="size_and_metadata"
                and type(ref.get("remote_mtime_ns")) is int and ref["remote_mtime_ns"]>=0
                and type(checked) in (int,float) and 0<checked<=time.time())
    checked = ref.get("verified_at")
    # Older checksum workers did not label verification_method.
    return (ref.get("verification_method","checksum")=="checksum"
            and type(checked) in (int,float) and 0<checked<=time.time())


def _mirror_receipt(rec, target):
    return next((r for r in _all_receipts(rec) if r.get("destination")==target["destination"] and r.get("destination_identity")==target.get("identity")),None)


_UNBOUND_SYNC_PROOF = object()


async def _sync_mirrors(rec, primary, *, targets=None, primary_proof=_UNBOUND_SYNC_PROOF, admission_check=None, backup_policy=None):
    from copy import deepcopy
    # Freeze the approved destination list and the exact primary/copy receipts.
    # A worker reply must not overwrite newer state after an awaited operation.
    config = deepcopy(_mirror_targets())
    targets = deepcopy(config if targets is None else targets)
    expected = deepcopy(primary)
    copies = deepcopy(rec.get("backup_copies", []))
    metadata = deepcopy(_backup_metadata(rec))
    review = deepcopy(rec.get("backup_removal"))
    pending = (rec.get("backup_error"), rec.get("backup_checksum_required"))
    policy = deepcopy((settings.get("backup_destination"),settings.get("backup_destination_identity"),
                       settings.get("backup_legacy_nested_destination"),_fast_mounted_backup_enabled()))
    def check_owner():
        if admission_check is not None:
            admission_check()
        if (not _metadata_owner_current() or recordings.get(rec.get("id")) is not rec or not _backup_eligible(rec)
                or rec.get("backup_removal") != review
                or (rec.get("backup_error"),rec.get("backup_checksum_required")) != pending
                or (settings.get("backup_destination"),settings.get("backup_destination_identity"),
                    settings.get("backup_legacy_nested_destination"),_fast_mounted_backup_enabled()) != policy
                or rec.get("backup") is not primary or primary != expected
                or rec.get("backup_copies", []) != copies or _mirror_targets() != config
                or _backup_metadata(rec) != metadata):
            raise RuntimeError("Recording or mirror configuration changed during backup")
    async def check_proof(result):
        identity = _worker_proof_identity(result)
        if primary_proof is not _UNBOUND_SYNC_PROOF and identity != primary_proof:
            raise RuntimeError("Backup worker proof changed during primary and mirror synchronization; check again")
        await _require_worker_proof(identity)
    def matches(candidate, target):
        return (isinstance(candidate, dict) and candidate.get("destination") == target["destination"]
                and candidate.get("destination_identity") == target.get("identity")
                and all(candidate.get(k) == expected.get(k) for k in
                        ("media", "md5", "bytes", "metadata", "metadata_md5", "metadata_bytes")))
    def store_mirror(candidate):
        nonlocal review
        if _removal_unresolved(rec) and _removal_observation(rec,review) != "present":
            raise RuntimeError("Local removal admission changed during mirror synchronization")
        _store_receipt(rec,candidate)
        if _removal_unresolved(rec):
            review = {**review,"receipt_sha256":_removal_digest(rec)}
            rec["backup_removal"] = review
    for target in targets:
        if target["destination"] == expected["destination"]:
            continue
        check_owner()
        ref = _mirror_receipt(rec, target)
        if matches(ref, target):
            result = await call_backup("verify", timeout=240, ref=deepcopy(ref), proof_identity=True)
            check_owner()
            if result.get("verified") is True:
                await check_proof(result)
                check_owner()
                _commit_receipt_state(rec,lambda: store_mirror({**ref, "verified_at":time.time(),
                                                               "verification_method":"checksum"}),backup_policy=backup_policy)
                copies = deepcopy(rec.get("backup_copies", []))
                continue
        result = await call_backup("replicate", timeout=14800, ref=deepcopy(expected),
                                   destination=target["destination"], destination_identity=target.get("identity"),
                                   proof_identity=True)
        check_owner()
        candidate = result.get("ref")
        if not matches(candidate, target):
            raise RuntimeError("Secondary backup identity differs from verified primary")
        if not _receipt_proof_mode(candidate,False):
            raise RuntimeError("Secondary backup did not confirm checksum verification")
        await check_proof(result)
        check_owner()
        _commit_receipt_state(rec,lambda: store_mirror(candidate),backup_policy=backup_policy)
        copies = deepcopy(rec.get("backup_copies", []))
    if primary_proof is not _UNBOUND_SYNC_PROOF:
        # All positive replies must describe a single worker generation.
        # Re-sample after the last durable mirror (or primary) publication.
        check_owner()
        await _require_worker_proof(primary_proof)
        check_owner()


def _private_capture_indexed(rec):
    try:
        return any(part.startswith(".capture-") for part in Path(rec.get("filepath") or "").parts[:-1])
    except (TypeError, ValueError):
        return False


_UNOBSERVED_MEDIA = object()


def _backup_record_status(rec, *, ignore_working=False, local_path=_UNOBSERVED_MEDIA, metadata=None):
    if _private_capture_indexed(rec) or _local_path_requires_review(rec):
        return "unverified"
    ref = rec.get("backup")
    if not ignore_working and rec.get("id") in _backup_busy:
        return "working"
    if rec.get("backup_error") or rec.get("backup_checksum_required") or _removal_unresolved(rec):
        return "unverified"
    local = _library_media_path(rec) if local_path is _UNOBSERVED_MEDIA else local_path
    review = rec.get("backup_removal")
    if local and isinstance(review,dict) and review.get("phase") in ("completed","reconciled_absent"):
        return "unverified"
    if ref:
        if settings.get("backup_destination"):
            location = _backup_receipt_location(ref)
            if not location or ref.get("destination_identity") != location["identity"]:
                return "different_destination"
        try:
            import hashlib
            payload = json.dumps({"schema":1,"media":ref["media"],"md5":ref["md5"],"bytes":ref["bytes"],"recording":_backup_metadata(rec) if metadata is None else metadata}, ensure_ascii=False,sort_keys=True,separators=(",", ":")).encode()
            if hashlib.md5(payload,usedforsecurity=False).hexdigest() != ref["metadata_md5"]:
                return "outdated"
            if local and ref.get("signature") and _backup_signature(local) != ref["signature"]:
                return "outdated"
        except (KeyError, TypeError, OSError):
            return "unverified"
        for target in _mirror_targets():
            other=_mirror_receipt(rec,target)
            if not other or other.get("md5")!=ref.get("md5") or other.get("metadata_md5")!=ref.get("metadata_md5"):
                return "outdated"
        if ref.get("verification_method") == "size_and_metadata":
            return "quick_checked"
        return "verified" if local else "backup_only"
    return "pending" if local else "missing_media"


def _quick_removal_ready(rec, *, pending=False):
    """A current receipt and unchanged local media, not proof of cloud durability."""
    if not _fast_mounted_backup_enabled() or cleanup_protected(rec) or not _backup_eligible(rec):
        return False
    local = _library_media_path(rec)
    # Only the already admitted in-process operation can inspect its own
    # pending receipt. Public selection and playback never bypass this marker.
    if pending:
        if rec.get("backup_error") != _EVICTION_PENDING:
            return False
        rec = dict(rec)
        rec.pop("backup_error")
        rec.pop("backup_removal",None)
    return _quick_removal_evidence(rec, local, _backup_record_status(rec, ignore_working=True, local_path=local))


def _quick_removal_evidence(rec, local, status):
    ref = rec.get("backup") or {}
    try:
        return bool(local and status == "quick_checked"
                    and type(ref.get("remote_mtime_ns")) is int and ref.get("quick_checked_at")
                    and ref.get("signature") == _backup_signature(local)
                    and ref.get("bytes") == local.stat().st_size)
    except (OSError, TypeError, ValueError):
        return False


def _backup_eligible(rec):
    return (rec.get("status") in FINISHED and not _recording_finalizing(rec.get("id"), rec)
            and bool(_library_media_path(rec) or rec.get("backup")))


def _backup_metadata(rec):
    # Explicit whitelist: no logs, tokens, cookies, host paths or account secrets.
    keys = ("id", "channel_id", "platform", "account_display_name", "account_username", "filename", "stream_title",
            "created_at", "started_at", "media_started_at", "ended_at", "last_media_at", "duration_seconds", "bytes",
            "status", "quality", "format", "is_favorite", "is_clip", "clip_duration_seconds", "source_recording_id",
            "viewer_samples", "viewer_attempts", "viewer_misses", "viewer_miss_reasons", "viewer_target_interval_seconds", "like_samples", "tags", "collections", "transcript", "transcript_source", "engagement_windows", "engagement_source")
    out = {k: rec[k] for k in keys if k in rec}
    refusal = _public_viewer_refusal(rec)
    if refusal is not None:
        out["viewer_refusal"] = refusal
    if rec.get("media_metadata"):
        out["media_metadata"] = validate_media_metadata(rec["media_metadata"])
    ch = channels.get(rec.get("channel_id"), {})
    for key, fallback in (("account_display_name", "display_name"), ("account_username", "username")):
        out[key] = out.get(key) or ch.get(fallback) or _username_from_url(rec.get("url") or "") or "unknown"
    # Only retain a public account URL, never query parameters or userinfo.
    try:
        u = urlparse(rec.get("url") or ch.get("url") or "")
        if platform_key(u.geturl()) in ("tiktok", "bigo") and u.hostname:
            out["url"] = f"https://{u.hostname}{u.path}"
    except ValueError:
        pass
    return out


def _backup_playback_policy(rec, *, local_path=_UNOBSERVED_MEDIA):
    if not _metadata_owner_current():
        return None, "Metadata ownership requires reconciliation."
    ref = rec.get("backup") or {}
    local = _library_media_path(rec) if local_path is _UNOBSERVED_MEDIA else local_path
    if _local_path_requires_review(rec):
        return None, "Local pathname requires reconciliation."
    if rec.get("backup_checksum_required"):
        return None, "Full checksum verification required before backup playback or quick removal."
    if _removal_unresolved(rec):
        return None, "Interrupted local removal requires explicit backup check or restore."
    if (local or rec.get("backup_error") or rec.get("id") in _backup_busy or _private_capture_indexed(rec)
            or not isinstance(ref.get("destination"), str)
            or type(ref.get("bytes")) is not int or ref["bytes"] <= 0):
        return None, None
    if ref["destination"].startswith("/"):
        if _fast_mounted_backup_enabled():
            location = _backup_receipt_location(ref)
            stamp = ref.get("remote_mtime_ns")
            checked = ref.get("quick_checked_at")
            if (not location or not location["identity"] or ref.get("destination_identity") != location["identity"]
                    or ref.get("verification_method") != "size_and_metadata"
                    or type(stamp) is not int or stamp < 0
                    or type(checked) not in (int, float) or not 0 < checked <= time.time()):
                return None, "Quick check the backup on the saved mounted destination before playing in bandwidth-saving mode. No full-video check will be started automatically."
            return "mounted_quick", None
        return "mounted_checksum", None
    if re.fullmatch(r"[A-Za-z0-9_. -]+:.*",ref["destination"]):
        return "remote_checksum", None
    return None, None


def _mounted_backup_available(rec, *, local_path=_UNOBSERVED_MEDIA):
    return _backup_playback_policy(rec, local_path=local_path)[0] is not None


class _ClosingMediaResponse(StreamingResponse):
    """Close the owned async iterator even if the client disappears mid-send."""
    async def stream_response(self, send):
        try:
            await super().stream_response(send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()


def _open_local_media(path, expected, stable):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or
                (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino) or
                info.st_size < expected.st_size or
                (stable and ((info.st_size, info.st_mtime_ns) != (expected.st_size, expected.st_mtime_ns)
                             or (not IS_WINDOWS and info.st_ctime_ns != expected.st_ctime_ns)))):
            raise OSError("Recording changed before playback")
        return fd, info
    except BaseException:
        os.close(fd)
        raise


async def _owned_media_io(fn, *args, abandon_result=None):
    """Drain the bounded thread call before relinquishing descriptor ownership.

    AnyIO shields its own cancel scopes, but a raw asyncio Task.cancel can
    otherwise abandon a running open/read. Never close/reuse the descriptor
    while its thread may still be operating on it.
    """
    async def run():
        with anyio.CancelScope(shield=True):
            return await anyio.to_thread.run_sync(fn, *args)
    task = asyncio.create_task(run())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled() and task.exception() is None and abandon_result is not None:
                abandon_result(task.result())
        raise


async def _iter_local_media(path, expected, parts, *, stable, closing=b"", require_current=None):
    # Open in the iterator, not at response construction: a never-started
    # response cannot leak a descriptor. Shield ownership transfer and cleanup.
    fd, opened = await _owned_media_io(_open_local_media, path, expected, stable,
                                       abandon_result=lambda result: os.close(result[0]))
    try:
        if require_current is not None:require_current()
        def read(count):
            data = os.read(fd, count)
            info = os.fstat(fd)
            named = path.lstat()
            if ((named.st_dev,named.st_ino)!=(info.st_dev,info.st_ino)
                    or _removal_stage_present(path)):
                raise OSError("Recording pathname changed during playback")
            # Compare ctime only on the same descriptor (Windows stat/fstat
            # expose different legacy ctime semantics).
            if not data or (stable and (info.st_size, info.st_mtime_ns, info.st_ctime_ns) !=
                            (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)):
                raise OSError("Recording changed or truncated during playback")
            return data
        for start, end, prefix, suffix in parts:
            await _owned_media_io(os.lseek, fd, start, os.SEEK_SET)
            if require_current is not None:require_current()
            if prefix:
                yield prefix
            remaining = end - start + 1
            while remaining:
                data = await _owned_media_io(read, min(PREVIEW_READ_CHUNK, remaining))
                remaining -= len(data)
                if require_current is not None:require_current()
                yield data
            if require_current is not None:require_current()
            if suffix:
                yield suffix
        if require_current is not None:require_current()
        if closing:
            yield closing
    finally:
        with anyio.CancelScope(shield=True):
            await _owned_media_io(os.close, fd)


def _download_ranges(header, size):
    # Preserve resumable and multipart downloads while limiting range
    # parsing and preventing repeated overlapping reads of the same bytes.
    if header is None or "," not in header:
        return [_preview_byte_range(header, size, open_cap=None)]
    header = header.strip()
    if not header.startswith("bytes=") or len(header) > 1024:
        raise HTTPException(416, "Invalid Range header", headers={"Content-Range": f"bytes */{size}"})
    values = header[6:].split(",")
    if len(values) > 16:
        raise HTTPException(416, "Too many ranges", headers={"Content-Range": f"bytes */{size}"})
    ranges = sorted(_preview_byte_range("bytes=" + value.strip(), size, open_cap=None) for value in values)
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _local_delivery_guard(rec):
    rid=rec.get("id")
    pathname=rec.get("filepath")
    from copy import deepcopy
    review=deepcopy(rec.get("backup_removal"))
    error=rec.get("backup_error")
    def current():
        if (recordings.get(rid) is not rec or rec.get("filepath")!=pathname
                or rec.get("backup_removal")!=review or rec.get("backup_error")!=error):
            raise OSError("Recording ownership changed before delivery")
    return current


def _local_media_response(path, info, request, *, filename=None, media_type=None, stable=True, download=False, require_current=None):
    # Use Starlette's metadata/Content-Disposition formatting, not its
    # pathname-based sending implementation.
    metadata = FileResponse(path, stat_result=info, filename=filename, media_type=media_type)
    headers = dict(metadata.headers)
    headers["cache-control"] = "private, no-store" if download else "private, max-age=3600"
    headers["accept-ranges"] = "bytes"
    # A new inode at the same size/mtime must not satisfy an old resume tag.
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    headers["etag"] = '"' + hashlib.sha256(repr(identity).encode()).hexdigest() + '"'
    header = request.headers.get("range")
    if_range = request.headers.get("if-range")
    if if_range and if_range not in (headers.get("etag"), headers.get("last-modified")):
        header = None
    ranges = _download_ranges(header, info.st_size) if download else [_preview_byte_range(header, info.st_size)]
    closing = b""
    if len(ranges) > 1:
        boundary = secrets.token_hex(16)
        parts = [(start, end, (f"--{boundary}\r\nContent-Type: {metadata.media_type}\r\n"
                                f"Content-Range: bytes {start}-{end}/{info.st_size}\r\n\r\n").encode("ascii"), b"\r\n")
                 for start, end in ranges]
        closing = f"--{boundary}--\r\n".encode("ascii")
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
    else:
        start, end = ranges[0]
        parts = [(start, end, b"", b"")]
        if header is not None:
            headers["content-range"] = f"bytes {start}-{end}/{info.st_size}"
    headers["content-length"] = str(sum(end-start+1+len(prefix)+len(suffix) for start,end,prefix,suffix in parts)+len(closing))
    return _ClosingMediaResponse(_iter_local_media(path, info, parts, stable=stable, closing=closing, require_current=require_current),
                                 status_code=206 if header is not None else 200,
                                 media_type=metadata.media_type, headers=headers)


def _preview_byte_range(header, size, *, cap_explicit=False, open_cap=PREVIEW_RANGE_CHUNK):
    """Validate one bounded byte-range expression before any media read."""
    if header is None:
        return 0, size - 1
    headers = {"Content-Range": f"bytes */{size}"}
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header.strip())
    if not match or not any(match.groups()):
        raise HTTPException(416, "Invalid Range header", headers=headers)
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last) if last else (start + open_cap - 1 if open_cap is not None else size - 1), size - 1)
        if cap_explicit:
            end = min(end, start + PREVIEW_RANGE_CHUNK - 1)
    else:
        start, end = max(0, size - int(last)), size - 1
    if start >= size or end < start:
        raise HTTPException(416, "Requested range not satisfiable", headers=headers)
    return start, end


def _worker_proof_identity(result):
    """Absent means a legacy worker; present but malformed is never legacy."""
    if "proof_identity" not in result:
        return None
    value = result["proof_identity"]
    if (not isinstance(value, dict) or set(value) != {"schema", "instance", "epoch"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or not isinstance(value["instance"], str) or len(value["instance"]) != 32
            or any(c not in "0123456789abcdef" for c in value["instance"])
            or type(value["epoch"]) is not int or value["epoch"] < 0):
        raise RuntimeError("Invalid worker proof identity")
    return dict(value)


async def _require_worker_proof(identity):
    if identity is not None:
        current = _worker_proof_identity(await call_backup("ping", timeout=2, proof_identity=True))
        if current != identity:
            raise RuntimeError("Backup worker proof revoked or worker restarted")


async def _require_published_eviction_proof(rec, receipt, expected, identity, *, full):
    """Sample again after durable publication, before destructive local unlink."""
    if identity is None:
        return
    try:
        await _require_worker_proof(identity)
    except BaseException:
        # A failed/cancelled final sample cannot leave the just-published
        # proof looking usable. Do not invalidate a replacement receipt.
        if (recordings.get(rec.get("id")) is rec and rec.get("backup") is receipt
                and receipt == expected):
            def invalidate():
                rec["backup_error"] = "Backup worker proof unavailable after receipt publication; check again"
                if full:
                    rec["backup_checksum_required"] = True
            try:
                _commit_receipt_state(rec,invalidate,exclusive_path=True)
            except RuntimeError:
                # A conflicting committed state must not be overwritten.
                pass
        raise


@contextmanager
def _committed_backup_guard(rec, *, writer_fence=False, exclusive_path=False):
    """Sample committed receipt; optionally fence writers through local publication."""
    global _state_load_failed, _state_export_current, _state_export_proof
    if not _metadata_owner_current():
        raise RuntimeError("Metadata ownership requires reconciliation")
    if _state_owner_check is None:
        yield
        return
    names=(_REMOVAL_RECORD_FIELDS if exclusive_path else ("backup","backup_copies","backup_error",
           "backup_checksum_required","backup_removal","filepath","local_removed_at","bytes","id","status"))
    try:
        if _state_owner_revision is None:
            raise state_store.SnapshotConflict("Backup recording not committed")
        with state_store.recording_snapshot_guard(STATE_FILE,rec["id"],
                {k:rec[k] for k in names if k in rec},saved=_state_owner_revision,field_names=names,timeout=.25,
                checkpoint_tip=(_state_removal_checkpoint.tip() if _state_removal_checkpoint is not None
                    and (len(_state_removal_checkpoint.chain)>1 or _state_removal_checkpoint.projection!=state_store.removal_projection(None)) else None),
                writer_fence=writer_fence,path_key=_removal_path_key() if exclusive_path else None,
                policy=_removal_policy_snapshot() if exclusive_path else None):
            if not _metadata_owner_current():
                raise RuntimeError("Metadata ownership requires reconciliation")
            yield
    except (state_store.SnapshotConflict,sqlite3.Error) as exc:
        if isinstance(exc,state_store.SnapshotConflict):
            _state_load_failed=True
            _state_export_current=False
            _state_export_proof=None
        raise RuntimeError("Committed backup evidence unavailable or changed") from None


def _require_committed_backup_state(rec):
    """Sample before delivery; this is not a provider lease."""
    try:
        with _committed_backup_guard(rec):
            pass
    except (OSError,ValueError):
        raise RuntimeError("Committed backup evidence unavailable or changed") from None


async def _backup_preview(rec, request):
    import copy
    ref = rec.get("backup")
    mode, reason = _backup_playback_policy(rec)
    if mode is None:
        raise HTTPException(409, reason or "Backup playback is unavailable")
    # Receipt objects may be edited in place (e.g. verification timestamps,
    # restored signatures or destination identity). Never splice chunks from
    # different receipt contents into the same advertised response.
    expected_ref = copy.deepcopy(ref)
    size = expected_ref["bytes"]
    read_size = 512*1024 if expected_ref["destination"].startswith("/") else 4*1024*1024
    header = request.headers.get("range")
    start, end = _preview_byte_range(header, size, cap_explicit=True)
    if mode == "mounted_quick":
        try:
            worker = await call_backup("ping", timeout=2)
        except RuntimeError as exc:
            raise HTTPException(503, "Host backup worker is unavailable") from exc
        protocol = worker.get("read_range_fast_protocol")
        if type(protocol) is not int or protocol != 1:
            raise HTTPException(503, "Update the host backup worker for bandwidth-saving playback; no full-video check was started")
    def require_current():
        if (recordings.get(rec.get("id")) is not rec or rec.get("backup") is not ref or ref != expected_ref
                or _recording_finalizing(rec.get("id"), rec) or _backup_playback_policy(rec)[0] != mode):
            raise RuntimeError("Backup playback policy or receipt changed")

    # One small retry budget for the entire response, not every chunk. Only
    # explicit admission refusals are safe to retry: a timeout can leave an
    # operation running in the host worker. Never switch verification modes.
    busy_errors = {"Backup playback busy; retry", "Backup worker busy",
                   "Backup worker busy; retry after current operation"}
    retries = iter((0.5, 1.5))
    identity = None
    identity_seen = False

    async def read(offset, count):
        nonlocal identity, identity_seen
        op = "read_range_fast" if mode == "mounted_quick" else "read_range"
        while True:
            require_current()
            try:
                data = await call_backup(op, timeout=300, ref=expected_ref, offset=offset, count=count, proof_identity=True)
                break
            except RuntimeError as exc:
                if str(exc) not in busy_errors:
                    raise
                delay = next(retries, None)
                if delay is None:
                    raise
                require_current()
                await asyncio.sleep(delay)
        require_current()
        current = _worker_proof_identity(data) if isinstance(data, dict) else None
        if identity_seen and current != identity:
            raise RuntimeError("Backup worker proof changed during playback")
        identity, identity_seen = current, True
        # Reject malformed or oversized replies before allocating decoded media.
        encoded = data.get("data") if isinstance(data, dict) else None
        if not isinstance(encoded, str) or len(encoded) != 4*((count+2)//3) or not encoded.isascii():
            raise RuntimeError("Backup returned invalid data")
        raw = base64.b64decode(encoded,validate=True)
        if len(raw) != count:
            raise RuntimeError("Backup returned incomplete data")
        return raw
    chunk = min(read_size,end-start+1)
    try:
        _require_committed_backup_state(rec)
        first_data = await read(start,chunk)
        first_delivery_deadline = time.monotonic() + 5
    except (RuntimeError,ValueError,KeyError) as exc:
        headers = {"Retry-After": "2", "Cache-Control": "no-store"} if str(exc) in busy_errors else None
        raise HTTPException(503, "Backup is unavailable or could not be verified", headers=headers) from exc
    async def stream():
        require_current()
        if time.monotonic()>=first_delivery_deadline:
            raise RuntimeError("Buffered backup range expired before delivery; retry")
        await _require_worker_proof(identity)
        require_current()
        _require_committed_backup_state(rec)
        if time.monotonic()>=first_delivery_deadline:
            raise RuntimeError("Buffered backup range expired before delivery; retry")
        yield first_data
        offset=start+len(first_data)
        while offset <= end:
            raw=await read(offset,min(read_size,end-offset+1))
            delivery_deadline = time.monotonic() + 5
            await _require_worker_proof(identity)
            require_current()
            _require_committed_backup_state(rec)
            if time.monotonic() >= delivery_deadline:
                raise RuntimeError("Buffered backup range expired before delivery; retry")
            yield raw
            offset+=len(raw)
    suffix=Path(rec.get("filename") or "").suffix.lower()
    mime={".mp4":"video/mp4",".mkv":"video/x-matroska",".webm":"video/webm",".mp3":"audio/mpeg",".m4a":"audio/mp4",".ts":"video/mp2t",".flv":"video/x-flv"}.get(suffix,"application/octet-stream")
    headers={"Accept-Ranges":"bytes","Content-Length":str(end-start+1),"Cache-Control":"private, no-store"}
    if header: headers["Content-Range"]=f"bytes {start}-{end}/{size}"
    return _ClosingMediaResponse(stream(),status_code=206 if header else 200,media_type=mime,headers=headers)


def _backup_signature(path):
    st = path.stat()
    return [st.st_size, st.st_mtime_ns, st.st_ino]


def _local_media_identity(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        raise RuntimeError("Local recording changed")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


async def _check_local_receipt(local, ref, metadata, *, require_metadata=False):
    # Quick mode saves remote bandwidth, not local integrity. The old
    # three-element stat signature cannot prove same-size edits did not occur.
    result = await call_backup("check_local", timeout=7500,
                               source=str(local.resolve().relative_to(RECORDINGS_DIR.resolve())),
                               ref=ref, metadata=metadata)
    if require_metadata or "media_verified" not in result:
        return result.get("verified") is True
    return result.get("media_verified") is True


def _restore_file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _discard_prepared_restore(prepared):
    tmp, identity, parent_identity = prepared
    try:
        parent = tmp.parent.lstat()
        current = tmp.lstat()
        if ((parent.st_dev, parent.st_ino) == parent_identity
                and stat.S_ISREG(current.st_mode)
                and (current.st_dev, current.st_ino) == identity[:2]):
            tmp.unlink()
    except OSError:
        pass  # retain ambiguous output rather than remove an unrelated name


def _prepare_restore_backup_file(staged, target, ref, cancelled=None):
    """Copy and verify into a private name. A worker thread NEVER publishes."""
    import hashlib
    import tempfile
    target.parent.mkdir(parents=True, exist_ok=True)
    parent = target.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or target.parent.resolve() != target.parent:
        raise RuntimeError("Restore parent changed")
    parent_identity = (parent.st_dev, parent.st_ino)
    if target.exists() or target.is_symlink():
        raise RuntimeError("Local file already exists; not overwriting")
    if shutil.disk_usage(target.parent).free < ref["bytes"]:
        raise RuntimeError("Not enough local space to restore")
    fd, name = tempfile.mkstemp(prefix=".streamrec-restore-", dir=target.parent)
    tmp = Path(name)
    created = _restore_file_identity(os.fstat(fd))
    try:
        h = hashlib.md5(usedforsecurity=False)
        size = 0
        with os.fdopen(fd, "wb") as out:
            before = staged.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != ref["bytes"]:
                raise RuntimeError("Invalid restored media stage")
            source_fd = os.open(staged, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(source_fd, "rb") as src:
                opened = os.fstat(src.fileno())
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or _restore_file_identity(opened) != _restore_file_identity(before):
                    raise RuntimeError("Restored media stage changed")
                while True:
                    if cancelled is not None and cancelled.is_set():
                        raise RuntimeError("Restore copy cancelled")
                    block = src.read(1024 * 1024)
                    if not block:
                        break
                    h.update(block); size += len(block)
                    if size > ref["bytes"]:
                        raise RuntimeError("Restored media exceeds expected size")
                    out.write(block)
                if (_restore_file_identity(os.fstat(src.fileno())) != _restore_file_identity(before)
                        or _restore_file_identity(staged.lstat()) != _restore_file_identity(before)):
                    raise RuntimeError("Restored media stage changed")
            out.flush(); os.fsync(out.fileno())
            identity = _restore_file_identity(os.fstat(out.fileno()))
        if size != ref["bytes"] or h.hexdigest() != ref["md5"]:
            raise RuntimeError("Restored media failed local verification")
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError("Restore copy cancelled")
        return tmp, identity, parent_identity
    except BaseException:
        _discard_prepared_restore((tmp, created, parent_identity))
        raise


def _publish_prepared_restore(prepared, target):
    tmp, identity, parent_identity = prepared
    parent = target.parent.lstat()
    if ((parent.st_dev, parent.st_ino) != parent_identity
            or tmp.parent != target.parent or target.parent.resolve() != target.parent
            or _restore_file_identity(tmp.lstat()) != identity):
        raise RuntimeError("Verified restore output changed before publication")
    # Do not overwrite or reopen an unrelated path. Linux links the exact
    # verified descriptor within the pinned parent directory.
    if sys.platform.startswith("linux"):
        dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(dir_fd)
            if (info.st_dev, info.st_ino) != parent_identity:
                raise RuntimeError("Restore parent changed")
            media_fd = os.open(tmp.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            try:
                info = os.fstat(media_fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or _restore_file_identity(info) != identity):
                    raise RuntimeError("Verified restore output changed")
                os.link(f"/proc/self/fd/{media_fd}", target.name, dst_dir_fd=dir_fd, follow_symlinks=True)
                linked = os.stat(target.name, dir_fd=dir_fd, follow_symlinks=False)
                if (_restore_file_identity(linked)[:4] != identity[:4]
                        or linked.st_nlink != 2
                        or _restore_file_identity(linked) != _restore_file_identity(os.fstat(media_fd))):
                    raise RuntimeError("Restore publication changed")
                # Persist the final one-link file, not the intermediate pair.
                # Never remove an unrelated replacement at the temporary name.
                current = os.stat(tmp.name, dir_fd=dir_fd, follow_symlinks=False)
                if _restore_file_identity(current) != _restore_file_identity(linked):
                    raise RuntimeError("Restore temporary output changed")
                os.unlink(tmp.name, dir_fd=dir_fd)
                final = os.fstat(media_fd)
                if (final.st_nlink != 1 or _restore_file_identity(final)[:4] != identity[:4]
                        or _restore_file_identity(os.stat(target.name, dir_fd=dir_fd, follow_symlinks=False)) != _restore_file_identity(final)):
                    raise RuntimeError("Restore final output changed")
                os.fsync(media_fd)
                os.fsync(dir_fd)
                parent = target.parent.lstat()
                if ((parent.st_dev, parent.st_ino) != parent_identity
                        or _restore_file_identity(target.lstat()) != _restore_file_identity(final)
                        or _restore_file_identity(os.fstat(media_fd)) != _restore_file_identity(final)):
                    raise RuntimeError("Restore parent or output changed")
                return _restore_file_identity(final)
            finally:
                os.close(media_fd)
        finally:
            os.close(dir_fd)
    else:
        os.link(tmp, target)  # never overwrites an existing file
        linked = target.lstat()
        if (_restore_file_identity(linked)[:4] != identity[:4] or linked.st_nlink != 2
                or _restore_file_identity(tmp.lstat()) != _restore_file_identity(linked)):
            raise RuntimeError("Restore publication changed")
        tmp.unlink()
        final = target.lstat()
        if final.st_nlink != 1 or _restore_file_identity(final)[:4] != identity[:4]:
            raise RuntimeError("Restore final output changed")
        if not IS_WINDOWS:
            dir_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        if (_restore_file_identity(target.lstat())!=_restore_file_identity(final)
                or (target.parent.lstat().st_dev,target.parent.lstat().st_ino)!=parent_identity):
            raise RuntimeError("Restore parent or output changed")
        return _restore_file_identity(final)


def _restore_backup_file(staged, target, ref):
    prepared = _prepare_restore_backup_file(staged, target, ref)
    try:
        _publish_prepared_restore(prepared, target)
    finally:
        _discard_prepared_restore(prepared)


async def _prepare_restore_async(staged, target, ref):
    # Cancellation of to_thread alone does not stop its OS thread. Hold
    # staging ownership and the caller's busy slot until the copy exits.
    import threading
    cancelled = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(_prepare_restore_backup_file, staged, target, ref, cancelled))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and task.exception() is None:
            _discard_prepared_restore(task.result())
        raise


class EvictionPolicyChanged(RuntimeError):
    def __init__(self, message, *, stop=True):
        super().__init__(message)
        self.stop = stop


def _check_eviction_policy(rec, job):
    """Recheck queued eviction authorization immediately before removing media."""
    if job is None:
        return
    if (job.get("state") != "running" or
            job.get("destination") != settings.get("backup_destination") or
            job.get("destination_identity") != settings.get("backup_destination_identity") or
            job.get("mirrors", []) != _mirror_targets()):
        raise EvictionPolicyChanged("Eviction policy changed; local media retained")
    if cleanup_protected(rec):
        raise EvictionPolicyChanged("Favorite protected; local media retained", stop=False)
    if job.get("quick_remove"):
        if (not _fast_mounted_backup_enabled() or job.get("automatic_cleanup")
                or job.get("legacy_nested_destination") != settings.get("backup_legacy_nested_destination")):
            raise EvictionPolicyChanged("Mounted removal policy changed; local media retained")
    if job.get("automatic_cleanup"):
        reserve = _reserve_bytes()
        cutoff = time.time() - max(0, int(settings.get("backup_keep_local_days", 7))) * 86400
        if (not settings.get("backup_auto") or not settings.get("backup_auto_cleanup") or
                settings.get("backup_destination_kind") != "direct_cloud" or not reserve):
            raise EvictionPolicyChanged("Automatic cleanup policy changed; local media retained")
        created = retention_timestamp(rec)
        if created is None:
            raise EvictionPolicyChanged("Recording age is unknown; local media retained", stop=False)
        if created > cutoff:
            raise EvictionPolicyChanged("Recording is within the current retention period; local media retained", stop=False)
        try:
            needs_space = shutil.disk_usage(RECORDINGS_DIR).free < 2 * reserve
        except OSError:
            needs_space = False
        if not needs_space:
            raise EvictionPolicyChanged("Cleanup space target reached or unavailable; local media retained")


def _removal_unresolved(rec):
    review = rec.get("backup_removal")
    return "backup_removal" in rec and (not state_store.valid_removal_review(review)
        or review["phase"] not in state_store.REMOVAL_TERMINAL)


def _removal_path(rec):
    # Allow the configured root's own alias, not symlinked descendants.
    path = Path(rec["filepath"]).absolute()
    root = RECORDINGS_DIR.absolute()
    if HARDENED:
        if path.is_relative_to(root):
            path = root.resolve() / path.relative_to(root)
        if _media_path(str(path)) != path:
            raise RuntimeError("Local removal pathname changed or is not canonical")
    elif path.resolve() != path:
        raise RuntimeError("Local removal pathname changed or is not canonical")
    return path


_REMOVAL_POLICY_FIELDS = ("backup_destination", "backup_destination_identity", "backup_legacy_nested_destination",
    "backup_mirrors", "backup_fast_mounted_checks", "backup_destination_kind", "backup_auto", "backup_auto_cleanup",
    "backup_keep_local_days", "minimum_free_gib", "retention_days")


_REMOVAL_RECORD_FIELDS = ("backup_removal","backup","backup_checksum_required","backup_error","backup_copies",
    "filepath","local_removed_at","bytes","id","status","is_favorite","is_pinned","pinned","created_at")


def _publication_precondition(rec,revision,*,exclusive_path=True):
    from copy import deepcopy
    return (revision,rec["id"],deepcopy({k:rec[k] for k in _REMOVAL_RECORD_FIELDS if k in rec}),
            _REMOVAL_RECORD_FIELDS,_removal_path_key() if exclusive_path else None)


def _removal_policy_snapshot():
    return _REMOVAL_POLICY_FIELDS, {k:settings[k] for k in _REMOVAL_POLICY_FIELDS if k in settings}


def _removal_path_key():
    # Compare lexical aliases, including the configured root's own alias,
    # without performing filesystem reads on every unrelated recording.
    root = Path(os.path.abspath(RECORDINGS_DIR))
    canonical = root.resolve()
    def key(value):
        if not isinstance(value,str) or not value or "\x00" in value:
            raise state_store.SnapshotConflict("Invalid indexed recording pathname")
        path = Path(os.path.abspath(value))
        if path.is_relative_to(root):
            path = canonical / path.relative_to(root)
        return os.path.normcase(str(path))
    return key


def _require_exclusive_removal_name(rec):
    key = _removal_path_key()
    target = key(rec["filepath"])
    for rid, other in recordings.items():
        if rid != rec.get("id") and other.get("filepath") not in (None, "") and key(other["filepath"]) == target:
            raise RuntimeError("Recording pathname is shared")


def _removal_digest(rec):
    import hashlib
    raw = json.dumps([rec.get("backup"),rec.get("backup_copies",[])],
                     sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def _removal_observation(rec, review, *, historical=False):
    """Only observe the exact indexed name; absence is not proof of deletion."""
    try:
        if not state_store.valid_removal_review(review):
            return "changed"
        if not historical and review["phase"] not in state_store.REMOVAL_ACTIVE:
            return "changed"
        path = _removal_path(rec)
        if _removal_stage_present(path):
            return "changed"
        parent = path.parent.lstat()
        if (str(path) != review["path"] or not stat.S_ISDIR(parent.st_mode)
                or [parent.st_dev,parent.st_ino] != review["parent"]
                or (not historical and _removal_digest(rec) != review["receipt_sha256"])):
            return "changed"
        try:
            if path.lstat().st_nlink != 1:
                return "changed"
            current = _local_media_identity(path)
        except FileNotFoundError:
            return "absent"
        return "present" if list(current) == review["file"] else "changed"
    except (OSError,ValueError,TypeError,KeyError,RuntimeError,OverflowError):
        return "changed"


def _removal_status(rec, local):
    review = rec.get("backup_removal")
    if _removal_unresolved(rec):
        return _removal_observation(rec,review)
    if local and isinstance(review,dict) and review.get("phase") in ("completed","reconciled_absent"):
        return "changed"
    return None


def _new_removal_review(rec, local, identity, *, quick):
    import uuid
    path = _removal_path(rec)
    _require_exclusive_removal_name(rec)
    if _removal_stage_present(path):
        raise RuntimeError("Local removal stage requires reconciliation")
    if path.lstat().st_nlink != 1:
        raise RuntimeError("Recording pathname is not a private regular file")
    if path != local.absolute() or _local_media_identity(path) != identity:
        raise RuntimeError("Local recording changed before removal admission")
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode):
        raise RuntimeError("Local removal parent changed")
    return dict(schema=1,attempt=uuid.uuid4().hex,mode="quick" if quick else "full",
                phase="pending",path=str(path),file=list(identity),parent=[parent.st_dev,parent.st_ino],
                receipt_sha256=_removal_digest(rec),worker=None,started=time.time())


def _metadata_owner_current():
    global _state_load_failed, _state_export_current, _state_export_proof
    if _state_load_failed:
        return False
    try:
        if _state_owner_check is not None:
            _state_owner_check()
        if _state_removal_checkpoint is not None:
            _state_removal_checkpoint.check()
        return True
    except (OSError,state_store.OwnerConflict,state_store.SnapshotConflict):
        _state_load_failed = True
        _state_export_current = False
        _state_export_proof = None
        return False


def _require_removal_export(rec, expected_export):
    global _state_load_failed, _state_export_current, _state_export_proof
    if (not _metadata_owner_current() or not _state_export_current or _state_export_proof is None
            or _state_export_proof != expected_export
            or _state_export_identity() != _state_export_proof[1]):
        raise RuntimeError("JSON rollback export unavailable or changed; local media retained")
    if _state_owner_check is not None:
        _state_owner_check()
    names = _REMOVAL_RECORD_FIELDS
    fields = {k:rec[k] for k in names if k in rec}
    proof = _state_export_proof
    try:
        state_store.require_export_recording(STATE_FILE,rec["id"],fields,field_names=names,
                                             checkpoint=_state_removal_checkpoint,path_key=_removal_path_key(),
                                             policy=_removal_policy_snapshot())
    except (OSError,ValueError,TypeError):
        _state_export_current = False
        _state_export_proof = None
        raise RuntimeError("JSON rollback export content differs; local media retained") from None
    try:
        state_store.require_recording_snapshot(STATE_FILE,rec["id"],fields,saved=proof[0],field_names=names,
            checkpoint_tip=_state_removal_checkpoint.tip() if _state_removal_checkpoint is not None else None)
    except (OSError,ValueError,sqlite3.Error) as exc:
        if isinstance(exc,state_store.SnapshotConflict):
            # Do not let job-error cleanup overwrite an independently
            # committed revocation with this process's stale full snapshot.
            _state_load_failed = True
            _state_export_current = False
            _state_export_proof = None
        raise RuntimeError("Committed removal evidence changed; reconciliation required") from None
    if _state_export_identity() != proof[1]:
        raise RuntimeError("JSON rollback export changed; local media retained")
    if not _metadata_owner_current():
        raise RuntimeError("Metadata ownership requires reconciliation")


@contextmanager
def _removal_writer_fence(rec, expected_export):
    """Exclude SQLite writers between the last committed sample and unlink."""
    global _state_load_failed, _state_export_current, _state_export_proof
    names=_REMOVAL_RECORD_FIELDS
    try:
        with state_store.recording_snapshot_guard(STATE_FILE,rec["id"],
                {k:rec[k] for k in names if k in rec},saved=expected_export[0],field_names=names,
                checkpoint_tip=_state_removal_checkpoint.tip() if _state_removal_checkpoint is not None else None,
                timeout=.25,writer_fence=True,path_key=_removal_path_key(),policy=_removal_policy_snapshot()):
            if (_state_export_proof!=expected_export or _state_export_identity()!=expected_export[1]
                    or not _metadata_owner_current()):
                raise RuntimeError("JSON rollback export or metadata ownership changed; local media retained")
            _require_exclusive_removal_name(rec)
            yield
    except (state_store.SnapshotConflict,sqlite3.Error):
        _state_load_failed=True
        _state_export_current=False
        _state_export_proof=None
        raise RuntimeError("Committed removal evidence changed; reconciliation required") from None


def _complete_local_eviction(rec, local, expected_identity, *, deadline, expected_review, expected_export):
    """Keep the committed unresolved marker until the removal is durable.

    POSIX parent pinning narrows pathname replacement races; trusted local
    directory ownership is still required (stat/unlink is not atomic).
    """
    global _state_load_failed, _state_export_current, _state_export_proof
    review = rec.get("backup_removal")
    if (not isinstance(review,dict) or review != expected_review or review.get("phase") != "prepared"
            or _removal_observation(rec,review) != "present"
            or _local_media_identity(local) != expected_identity):
        raise RuntimeError("Local recording changed before removal")
    _require_removal_export(rec,expected_export)
    def require_time():
        if time.monotonic() >= deadline:
            raise RuntimeError("Backup proof expired before local removal")
    from copy import deepcopy
    precondition=_publication_precondition(rec,expected_export[0])
    policy=deepcopy(_removal_policy_snapshot())
    with _removal_writer_fence(rec,expected_export):
        if os.name == "posix" and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
            parent = local.parent.lstat()
            parent_identity = tuple(review["parent"])
            if (parent.st_dev,parent.st_ino) != parent_identity:
                raise RuntimeError("Local removal parent changed")
            fd = os.open(local.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                def parent_current():
                    opened = os.fstat(fd)
                    named = local.parent.lstat()
                    return parent_identity == (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)
                info = os.stat(local.name, dir_fd=fd, follow_symlinks=False)
                if (not parent_current() or not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                        or _restore_file_identity(info) != expected_identity):
                    raise RuntimeError("Local recording changed before removal")
                if not _metadata_owner_current():
                    raise RuntimeError("Metadata ownership requires reconciliation")
                if not parent_current():
                    raise RuntimeError("Local removal parent changed before unlink")
                _require_exclusive_removal_name(rec)
                require_time()
                latest = os.stat(local.name, dir_fd=fd, follow_symlinks=False)
                if (not stat.S_ISREG(latest.st_mode) or latest.st_nlink!=1 or _restore_file_identity(latest) != expected_identity):
                    raise RuntimeError("Local recording changed before removal")
                require_time()
                def require_current():
                    require_time()
                    if not _metadata_owner_current() or _state_export_identity()!=expected_export[1]:
                        raise RuntimeError("Local removal evidence changed; reconciliation required")
                _unlink_verified_name(local,fd,expected_identity,parent_identity,require_current)
                if not parent_current():
                    raise RuntimeError("Local removal parent changed; reconciliation required")
                try:
                    os.stat(local.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError("Local recording path reappeared; reconciliation required")
            finally:
                os.close(fd)
        else:
            # Preserve historical Windows/local path support. No claim of
            # directory fsync durability on platforms without this interface.
            if not _metadata_owner_current() or _removal_observation(rec,review) != "present":
                raise RuntimeError("Local removal ownership changed")
            require_time()
            local.unlink()
    # The physical operation is irreversible; a failed completion must
    # retain the prepared witness, not overwrite competing metadata/export.
    if _state_export_identity()!=expected_export[1]:
        _state_load_failed=True
        _state_export_current=False
        _state_export_proof=None
        raise RuntimeError("Local removal requires reconciliation; rollback export changed")
    def finish():
        rec["local_removed_at"] = time.time()
        rec["backup_removal"] = {**review,"phase":"completed"}
        rec.pop("backup_checksum_required", None)
        rec.pop("backup_error", None)
    _commit_receipt_state(rec, finish, fields=("local_removed_at", "backup_checksum_required", "backup_error","backup_removal"),
                          recording_precondition=precondition,backup_policy=policy,previous_export=expected_export)
    if not _state_export_current:
        raise RuntimeError("Local removal committed; JSON rollback export requires reconciliation")


async def _backup_one(rec, destination, action, *, eviction_job=None, operation_job=None):
    if not _metadata_owner_current():
        raise RuntimeError("Metadata ownership requires reconciliation")
    rid = rec.get("id")
    if _local_path_requires_review(rec) and not (rec.get("backup_error")==_RECOVERY_PENDING and action=="check"):
        raise RuntimeError("Local pathname identity changed or reappeared; reconciliation required")
    if rid in _backup_operations:
        raise RuntimeError("Backup operation already owns this recording")
    _backup_operations.add(rid)
    owns_busy = rid not in _backup_busy
    _backup_busy.add(rid)
    try:
        if action in ("sync","check") and operation_job is not None:
            if recordings.get(rid) is not rec or not _backup_eligible(rec) or _private_capture_indexed(rec):
                raise RuntimeError("Recording is not eligible for backup")
            if action=="sync" or rec.get("backup"):
                # Acquire the per-recording owner before invalidating anything.
                # First uploads also remain pending until all copies settle.
                if rec.get("backup"):
                    _require_committed_backup_state(rec)
                def admit():
                    if rec.get("backup_error")!=_RECOVERY_PENDING:
                        rec["backup_error"] = _SYNC_PENDING if action=="sync" else "Backup verification pending or interrupted; check again"
                    if not _fast_mounted_backup_enabled():
                        rec["backup_checksum_required"] = True
                _commit_receipt_state(rec,admit)
        return await _backup_one_owned(rec, destination, action, eviction_job=eviction_job,
                                       operation_job=operation_job)
    finally:
        _backup_operations.discard(rid)
        if owns_busy:
            _backup_busy.discard(rid)


async def _backup_one_owned(rec, destination, action, *, eviction_job=None, operation_job=None):
    from copy import deepcopy
    rid = rec.get("id")
    if _private_capture_indexed(rec):
        raise RuntimeError("Publish staged capture in Operations first")
    if not _backup_eligible(rec):
        raise RuntimeError("Recording is still active or has no media")
    local = _library_media_path(rec)
    initial_path = rec.get("filepath")
    local_identity = _local_media_identity(local) if local else None
    ref = rec.get("backup")
    recovering = rec.get("backup_error")==_RECOVERY_PENDING
    if recovering:
        if action!="check":
            raise RuntimeError("Interrupted catalog recovery requires an explicit backup check")
        from recovery import require_recovery_path
        require_recovery_path(Path(rec["filepath"]))
    pending_sync = action=="sync" and operation_job is not None
    pending_check = action=="check" and (operation_job is not None or recovering) and bool(ref)
    if pending_sync and rec.get("backup_error")!=_SYNC_PENDING:
        raise RuntimeError("Synchronization admission unavailable")
    sync_pending_fields = (rec.get("backup_error"),rec.get("backup_checksum_required"))
    sync_policy = deepcopy(_removal_policy_snapshot()) if (pending_sync or pending_check) and _state_owner_check is not None else None
    # A finished removal may not be silently repurposed for an externally
    # recreated pathname. A verified restore records a separate outcome.
    historical_review = rec.get("backup_removal")
    if (state_store.valid_removal_review(historical_review)
            and historical_review["phase"] in ("completed","reconciled_absent")
            and _removal_observation(rec,historical_review,historical=True) != "absent"):
        raise RuntimeError("Local recording reappeared or parent changed after removal; manual review required")
    if action == "evict" and local is None:
        raise RuntimeError("No local recording to remove")
    quick_mode = _fast_mounted_backup_enabled()
    if quick_mode and rec.get("backup_checksum_required") and action in ("check","sync","evict"):
        raise RuntimeError("Full checksum verification required; disable bandwidth-saving mode and check again")
    if action == "evict" and (quick_mode or (eviction_job or {}).get("quick_remove")):
        if not quick_mode or not eviction_job or not eviction_job.get("quick_remove"):
            raise RuntimeError("Explicit mounted removal confirmation required; local recording retained")
    initial_ref = deepcopy(ref)
    initial_copies = deepcopy(rec.get("backup_copies", []))
    prior_review = deepcopy(rec.get("backup_removal")) if _removal_unresolved(rec) else None
    review_observation = None
    if _removal_unresolved(rec):
        review_observation = _removal_observation(rec,prior_review)
        if review_observation == "changed":
            raise RuntimeError("Interrupted local removal identity changed; manual review required")
        if quick_mode and prior_review["mode"] == "full" and action in ("check","sync","evict"):
            raise RuntimeError("Full checksum verification required for interrupted full removal")
        if action == "sync" or (action == "evict" and
                (prior_review["phase"] != "pending" or review_observation != "present")):
            raise RuntimeError("Interrupted local removal requires explicit backup check or restore")
        if action == "restore" and review_observation != "absent":
            raise RuntimeError("Interrupted local removal original still present")
    removal_review = None
    if action == "evict" and local:
        _require_exclusive_removal_name(rec)
        if _state_owner_check is not None and _state_owner_revision is None:
            raise RuntimeError("Recording must be committed before removal admission")
        with _committed_backup_guard(rec,exclusive_path=True):
            pass
        if prior_review is not None:
            # Full pause/retry remains supported, but never replaces the
            # original unresolved attempt with a new identity.
            if prior_review["mode"] != "full" or quick_mode:
                raise RuntimeError("Interrupted local removal requires explicit backup check")
            removal_review = prior_review
        else:
            removal_review = _new_removal_review(rec,local,local_identity,quick=quick_mode)

    def check_review():
        if prior_review is not None and (rec.get("backup_removal") != prior_review
                or _removal_observation(rec,prior_review) != review_observation):
            raise RuntimeError("Interrupted local removal evidence changed; manual review required")

    def reconcile_review():
        if prior_review is not None:
            rec["backup_removal"] = {**prior_review,"phase":"reconciled_"+review_observation}

    def prepare_removal(identity):
        if (rec.get("backup_removal") != removal_review
                or _removal_observation(rec,removal_review) != "present"):
            raise RuntimeError("Local removal admission changed")
        rec["backup_removal"] = {**removal_review,"phase":"prepared","worker":identity}
    initial_config = deepcopy((settings.get("backup_destination"),settings.get("backup_destination_identity"),
                               settings.get("backup_legacy_nested_destination"),_mirror_targets(),quick_mode))

    if action in ("sync","evict") and destination != initial_config[0]:
        raise RuntimeError("Backup destination changed; local media retained")

    def config_current():
        return initial_config == (settings.get("backup_destination"),settings.get("backup_destination_identity"),
                                  settings.get("backup_legacy_nested_destination"),_mirror_targets(),
                                  _fast_mounted_backup_enabled())

    def publish(candidate):
        def update():
            _store_receipt(rec,candidate,primary=True)
            if not pending_sync and not pending_check:
                rec.pop("backup_error",None)
                if candidate.get("verification_method","checksum")=="checksum":
                    rec.pop("backup_checksum_required",None)
            if action == "check":
                reconcile_review()
        if action == "check":
            check_review()
        if pending_sync:
            check_sync_admission()
        _commit_receipt_state(rec,update,backup_policy=sync_policy,exclusive_path=recovering)

    def initial_receipts_current():
        return (rec.get("backup") is ref and ref == initial_ref
                and rec.get("backup_copies", []) == initial_copies)

    def same_local():
        try:
            return (rec.get("filepath")==initial_path and _library_media_path(rec) == local and
                    (not local or _local_media_identity(local) == local_identity)) and (
                        removal_review is None or _removal_observation(rec,removal_review) == "present")
        except (OSError, RuntimeError):
            return False

    def check_sync_admission():
        if (not _metadata_owner_current() or recordings.get(rid) is not rec or not _backup_eligible(rec)
                or not same_local() or not config_current()
                or (rec.get("backup_error"),rec.get("backup_checksum_required"))!=sync_pending_fields):
            raise RuntimeError("Synchronization admission, local identity or policy changed; check again")

    async def finish_mirrors(primary, identity):
        if not pending_sync:
            await _sync_mirrors(rec,primary)
            return
        check_sync_admission()
        await _sync_mirrors(rec,primary,primary_proof=identity,
                            admission_check=check_sync_admission,backup_policy=sync_policy)
        check_sync_admission()
        precondition=(_publication_precondition(rec,_state_owner_revision,exclusive_path=False)
                      if _state_owner_check is not None else None)
        _require_committed_backup_state(rec)
        def finish():
            rec.pop("backup_error",None)
            if rec.get("backup",{}).get("verification_method","checksum")=="checksum":
                rec.pop("backup_checksum_required",None)
            _settle_sync_retry(rec)
        # No await between the last sample and the guarded SQLite commit.
        _commit_receipt_state(rec,finish,fields=("backup_error","backup_checksum_required","backup_retry"),
                              backup_policy=sync_policy,recording_precondition=precondition)
        if not _metadata_owner_current():
            raise RuntimeError("Synchronization commit requires reconciliation")

    async def finish_check(identity):
        if not pending_check:
            return
        # Keep the durable pending marker through the final worker sample.
        # The staged receipt is not usable for playback/removal until settled.
        preimage=deepcopy({k:rec[k] for k in _REMOVAL_RECORD_FIELDS if k in rec})
        primary=rec.get("backup")
        metadata=deepcopy(_backup_metadata(rec))
        await _require_worker_proof(identity)
        if recovering:
            require_recovery_path(Path(rec["filepath"]))
            _require_exclusive_removal_name(rec)
        if (not _metadata_owner_current() or recordings.get(rid) is not rec
                or not _backup_eligible(rec) or not same_local() or not config_current()
                or rec.get("backup") is not primary or _backup_metadata(rec)!=metadata
                or {k:rec[k] for k in _REMOVAL_RECORD_FIELDS if k in rec}!=preimage
                or (rec.get("backup_error"),rec.get("backup_checksum_required"))!=sync_pending_fields
                or (prior_review is not None and
                    _removal_observation(rec,rec.get("backup_removal"),historical=True)!=review_observation)):
            raise RuntimeError("Verification admission changed after publication; check again")
        def finish():
            rec.pop("backup_error",None)
            if primary.get("verification_method","checksum")=="checksum":
                rec.pop("backup_checksum_required",None)
            _settle_sync_retry(rec)
        _commit_receipt_state(rec, finish, fields=("backup_error", "backup_checksum_required", "backup_retry"),
                              backup_policy=sync_policy, exclusive_path=recovering)
        if not _metadata_owner_current():
            raise RuntimeError("Verification commit requires reconciliation")

    if quick_mode and action == "check":
        if prior_review is not None and review_observation == "absent":
            raise RuntimeError("Full checksum verification required for interrupted absent recording")
        if not ref:
            return
        location = deepcopy(_backup_receipt_location(ref))
        if not location:
            raise RuntimeError("Backup outside approved mounted folders; no video downloaded")
        if local and (not ref.get("signature") or _backup_signature(local) != ref["signature"]):
            raise RuntimeError("Local recording signature changed; sync required")
        metadata = deepcopy(_backup_metadata(rec))
        candidate = {**initial_ref, "destination_identity": location["identity"]}
        def check_owner():
            if (recordings.get(rid) is not rec or not _backup_eligible(rec) or not same_local()
                    or not initial_receipts_current() or not config_current() or _backup_metadata(rec)!=metadata):
                raise RuntimeError("Recording or policy changed during check")
        proof_result = await call_backup("check_fast", timeout=120, ref=candidate, proof_identity=True)
        updated = proof_result.get("ref")
        identity = _worker_proof_identity(proof_result)
        check_owner()
        if (not _receipt_proof_mode(updated,True) or any(updated.get(k)!=candidate.get(k) for k in
                ("destination","destination_identity","media","md5","bytes","metadata","metadata_md5","metadata_bytes","signature"))
                or (candidate.get("remote_mtime_ns") is not None and updated["remote_mtime_ns"]!=candidate["remote_mtime_ns"])):
            raise RuntimeError("Backup receipt changed during check")
        if local:
            checked = await call_backup("check_local",timeout=7500,
                source=str(local.resolve().relative_to(RECORDINGS_DIR.resolve())),
                ref=initial_ref,metadata=metadata,proof_identity=True)
            if checked.get("verified") is not True:
                raise RuntimeError("Local media differs or could not be verified; sync required")
            if _worker_proof_identity(checked) != identity:
                raise RuntimeError("Backup worker proof changed during verification")
        await _require_worker_proof(identity)
        check_owner()
        publish(updated)
        await finish_check(identity)
        return
    if action == "evict" and (quick_mode or (eviction_job or {}).get("quick_remove")):
        # Only explicitly authorized manual jobs may use this weaker check.
        # Never fall through to the full-check removal path after a mode change.
        _check_eviction_policy(rec, eviction_job)
        if not _quick_removal_ready(rec):
            raise EvictionPolicyChanged("Current quick-checked backup and unchanged local file required; local media retained", stop=False)
        metadata = deepcopy(_backup_metadata(rec))
        location = deepcopy(_backup_receipt_location(ref))
        # Admit the entire destructive operation before even the local
        # check, so a lost negative response cannot resurrect old evidence.
        def admit():
            rec["backup_error"] = _EVICTION_PENDING
            rec["backup_removal"] = removal_review
        _commit_receipt_state(rec,admit,exclusive_path=True)
        if not _state_export_current:
            raise RuntimeError("JSON rollback export unavailable; local media retained")
        if not same_local():
            raise RuntimeError("Local media or metadata differs; local media retained")
        checked_local = await call_backup("check_local", timeout=7500,
            source=str(local.resolve().relative_to(RECORDINGS_DIR.resolve())),
            ref=initial_ref, metadata=metadata, proof_identity=True)
        if checked_local.get("verified") is not True:
            raise RuntimeError("Local media or metadata differs; local media retained")
        local_proof = _worker_proof_identity(checked_local)
        _check_eviction_policy(rec, eviction_job)
        if not initial_receipts_current() or _backup_metadata(rec) != metadata or _backup_receipt_location(ref) != location:
            raise EvictionPolicyChanged("Recording or backup changed; local media retained", stop=False)
        # Refresh remote evidence after potentially lengthy local hashing.
        proof_started = time.monotonic()
        proof_result = await call_backup("check_fast", timeout=120, ref=initial_ref, proof_identity=True)
        updated = proof_result.get("ref")
        identity = _worker_proof_identity(proof_result)
        if identity != local_proof:
            raise RuntimeError("Backup worker proof changed during quick removal")
        await _require_worker_proof(identity)
        _check_eviction_policy(rec, eviction_job)
        if (recordings.get(rid) is not rec or not _quick_removal_ready(rec,pending=True)
                or not same_local() or _backup_metadata(rec) != metadata
                or not initial_receipts_current() or _backup_receipt_location(ref) != location):
            raise EvictionPolicyChanged("Recording or backup changed; local media retained", stop=False)
        if not _receipt_proof_mode(updated,True) or any(updated.get(k) != initial_ref.get(k) for k in ("destination", "destination_identity", "media", "bytes", "md5", "metadata", "metadata_md5", "metadata_bytes", "signature", "remote_mtime_ns")):
            raise RuntimeError("Backup receipt changed during check; local media retained")
        if time.monotonic()-proof_started >= 120:
            raise RuntimeError("Backup proof expired; local media retained")
        expected_updated = deepcopy(updated)
        def publish_pending():
            nonlocal removal_review
            _store_receipt(rec,updated,primary=True)
            removal_review = {**removal_review,"receipt_sha256":_removal_digest(rec)}
            rec["backup_removal"] = removal_review
            prepare_removal(identity)
        _commit_receipt_state(rec,publish_pending)
        if not _state_export_current:
            raise RuntimeError("JSON rollback export unavailable; local media retained")
        prepared_review = deepcopy(rec["backup_removal"])
        prepared_export = _state_export_proof
        await _require_published_eviction_proof(rec, updated, expected_updated, identity, full=False)
        _check_eviction_policy(rec, eviction_job)
        if (recordings.get(rid) is not rec or rec.get("backup") is not updated or updated != expected_updated
                or not config_current() or time.monotonic()-proof_started >= 120
                or not _quick_removal_ready(rec,pending=True) or not same_local() or _backup_metadata(rec) != metadata):
            raise EvictionPolicyChanged("Recording changed before removal; local media retained", stop=False)
        _complete_local_eviction(rec,local,local_identity,deadline=proof_started+120,
                                 expected_review=prepared_review,expected_export=prepared_export)
        return
    if action == "evict":
        _check_eviction_policy(rec, eviction_job)
        eviction_targets = [dict(t) for t in (eviction_job.get("mirrors", []) if eviction_job is not None else _mirror_targets())]
    if action == "restore":
        if local or not ref or not rec.get("filepath"):
            raise RuntimeError("No backup-only recording to restore")
        import uuid
        token = uuid.uuid4().hex
        target = _media_path(rec["filepath"])
        _require_exclusive_removal_name(rec)
        if target.exists():
            raise RuntimeError("Local path already occupied")
        if not _space_available(2 * ref["bytes"]):
            raise RuntimeError("Not enough space above recording reserve for restore staging and output")
        import copy
        expected_ref = copy.deepcopy(ref)
        expected_path = rec["filepath"]
        def check_restore_owner():
            if not _metadata_owner_current():
                raise RuntimeError("Metadata ownership requires reconciliation")
            if operation_job is not None and operation_job.get("state") != "running":
                raise EvictionPolicyChanged("Restore paused or cancelled; output not published")
            if (recordings.get(rid) is not rec or not _backup_eligible(rec)
                    or rec.get("backup") is not ref or ref != expected_ref
                    or rec.get("filepath") != expected_path or _media_path(expected_path) != target
                    or _library_media_path(rec) is not None):
                raise RuntimeError("Recording changed during restore")
            _require_exclusive_removal_name(rec)
        stage_owned = False
        prepared = None
        try:
            result = await call_backup("restore", timeout=7500, ref=expected_ref, token=token, proof_identity=True)
            if not isinstance(result, dict) or result.get("restored") is not True:
                raise RuntimeError("Host worker did not confirm restore publication")
            stage_owned = True
            identity = _worker_proof_identity(result)
            check_restore_owner()
            if not _space_available(ref["bytes"]):
                raise RuntimeError("Not enough space above recording reserve for restore output")
            prepared = await _prepare_restore_async(BACKUP_SOCKET.parent / "staging" / (token + ".media"), target, expected_ref)
            check_restore_owner()
            await _require_worker_proof(identity)
            check_restore_owner()
            if not _space_available():
                raise RuntimeError("Recording reserve exhausted during restore copy; output not published")
            check_restore_owner()
            check_review()
            if (state_store.valid_removal_review(historical_review)
                    and historical_review["phase"] in ("completed","reconciled_absent")
                    and (rec.get("backup_removal") != historical_review
                         or _removal_observation(rec,historical_review,historical=True) != "absent")):
                raise RuntimeError("Local removal identity changed during restore")
            # Persist exact prepared output identity before publishing any
            # public name. A crash or failed commit cannot adopt output by
            # pathname alone, including legacy backup-only rows.
            previous=historical_review
            if isinstance(previous,dict) and previous.get("schema")==2:
                previous=previous["previous"]
            witness=dict(schema=2,attempt=token,mode="restore",phase="restore_prepared",
                         path=str(target),file=list(prepared[1]),parent=list(prepared[2]),
                         receipt_sha256=_removal_digest(rec),worker=identity,
                         started=time.time(),previous=deepcopy(previous))
            with _committed_backup_guard(rec,exclusive_path=True):
                pass
            _commit_receipt_state(rec,lambda:rec.update(backup_removal=witness,
                backup_checksum_required=True),exclusive_path=True)
            if not _state_export_current or not _metadata_owner_current():
                raise RuntimeError("Restore admission requires rollback export reconciliation")
            admission_export=_state_export_proof
            admitted=deepcopy(witness)
            admitted_policy=deepcopy(_removal_policy_snapshot())
            # The durable SQLite/rollback publication can outlast the proof
            # sampled before admission. Do not publish using that old proof.
            await _require_worker_proof(identity)
            check_restore_owner()
            if (not initial_receipts_current() or rec.get("backup_removal")!=admitted
                    or rec.get("backup_checksum_required") is not True
                    or _removal_digest(rec)!=admitted["receipt_sha256"]
                    or _removal_policy_snapshot()!=admitted_policy):
                raise RuntimeError("Restore admission changed; reconciliation required")
            _require_removal_export(rec,admission_export)
            def require_prepared_output(final):
                parent=target.parent.lstat()
                info=target.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                        or _restore_file_identity(info)!=final
                        or (parent.st_dev,parent.st_ino)!=prepared[2]
                        or _removal_stage_present(target)):
                    raise RuntimeError("Verified restore output changed; reconciliation required")
            completion_guard={}
            if _state_owner_check is not None:
                completion_guard=dict(recording_precondition=_publication_precondition(rec,_state_owner_revision),
                    backup_policy=deepcopy(_removal_policy_snapshot()))
            with _committed_backup_guard(rec,writer_fence=True,exclusive_path=True):
                _require_exclusive_removal_name(rec)
                if _state_export_identity()!=admission_export[1] or _removal_stage_present(target):
                    raise RuntimeError("Restore admission changed; reconciliation required")
                final=_publish_prepared_restore(prepared, target)
                require_prepared_output(final)
            require_prepared_output(final)
            def finish_restore():
                require_prepared_output(final)
                rec["backup_removal"]={**witness,"phase":"restored","file":list(final)}
                rec["backup"]={**ref,"signature":[final[2],final[3],final[1]],"verified_at":time.time()}
                rec.pop("local_removed_at",None)
                rec.pop("backup_error",None)
                rec.pop("backup_checksum_required",None)
            try:
                _commit_receipt_state(rec,finish_restore,fields=("backup","backup_removal","local_removed_at",
                    "backup_error","backup_checksum_required"),previous_export=admission_export,**completion_guard)
            except RuntimeError as exc:
                raise RuntimeError("Restored media retained; metadata commit failed") from exc
            require_prepared_output(final)
            if not _metadata_owner_current() or not _state_export_current:
                raise RuntimeError("Restored media retained; metadata requires reconciliation")
            completed_ref=rec["backup"]
            completed_fields=deepcopy({k:rec[k] for k in _REMOVAL_RECORD_FIELDS if k in rec})
        finally:
            if prepared is not None:
                _discard_prepared_restore(prepared)
            if stage_owned:
                try:
                    await call_backup("discard_stage", timeout=30, token=token)
                except RuntimeError:
                    pass
        # Worker cleanup awaits outside the publication fence. It must not
        # allow success for a detached record, changed receipt or reused path.
        if (recordings.get(rid) is not rec or rec.get("backup") is not completed_ref
                or {k:rec[k] for k in _REMOVAL_RECORD_FIELDS if k in rec}!=completed_fields):
            raise RuntimeError("Restored recording evidence changed; reconciliation required")
        require_prepared_output(final)
        _require_removal_export(rec,_state_export_proof)
        return
    fast = action == "sync" and quick_mode
    if action == "sync" and ref and (fast or settings.get("backup_legacy_nested_destination")
            or _has_persistent_mount(settings.get("backup_destination_identity"))) and (location := _backup_receipt_location(ref)):
        # An existing copy in the approved nested tree is not a new upload.
        # Rebind stale mount identity only after verifying both stored hashes.
        location = deepcopy(location)
        metadata = deepcopy(_backup_metadata(rec))
        def check_owner():
            if (recordings.get(rid) is not rec or not _backup_eligible(rec) or not same_local()
                    or not initial_receipts_current() or not config_current() or _backup_metadata(rec)!=metadata):
                raise RuntimeError("Recording changed; existing backup retained")
        reuse = not local
        if local and ref.get("signature") and _backup_signature(local) == ref["signature"]:
            reuse = await _check_local_receipt(local, initial_ref, metadata)
            check_owner()
        if reuse:
            candidate = {**initial_ref, "destination_identity": location["identity"]}
            # Legacy mounts without a persistent marker still require the
            # old sidecar as independent corroboration when rebinding.
            if not fast and candidate != initial_ref and not same_persistent_mount(
                    initial_ref.get("destination_identity"), candidate.get("destination_identity")):
                if (await call_backup("verify", timeout=240, ref=candidate)).get("verified") is not True:
                    raise BackupOperationError("Existing backup could not be verified; no duplicate media uploaded",
                                               "media_unverified", "verify")
                check_owner()
            # On the same authorized destination (including approved remount),
            # the worker verifies media independently and may reconstruct a
            # missing sidecar. It will not replace a different existing object.
            try:
                proof = await call_backup("sync_metadata_fast" if fast else "sync_metadata", timeout=300,
                                          ref=candidate, metadata=metadata, proof_identity=True)
            except BackupOperationError as exc:
                # Only a locally verified source can re-enter normal immutable
                # sync. A missing object is never authority to overwrite, move
                # or delete anything. The worker must recheck both roots, the
                # current mount, source digest and any existing object's mtime.
                if exc.code != "media_missing" or not local:
                    raise
                check_owner()
                if pending_sync:
                    check_sync_admission()
                    if operation_job.get("state") != "running":
                        raise RuntimeError("Sync stopped before media repair") from None
            else:
                updated=proof.get("ref")
                check_owner()
                if (not _receipt_proof_mode(updated,fast) or not _receipt_metadata_matches(updated,metadata)
                        or any(updated.get(k)!=candidate.get(k) for k in ("destination","destination_identity","media","md5","bytes","signature"))
                        or (fast and candidate.get("remote_mtime_ns") is not None and updated["remote_mtime_ns"]!=candidate["remote_mtime_ns"])):
                    raise RuntimeError("Backup receipt changed during metadata synchronization")
                sync_identity = _worker_proof_identity(proof)
                await _require_worker_proof(sync_identity)
                check_owner()
                publish(updated)
                await finish_mirrors(updated,sync_identity)
                return
    if action in ("sync", "evict") and local:
        # An existing receipt must not survive a crashed or failed
        # revalidation as an apparently settled authorization.
        if action == "evict" and ref:
            def admit():
                rec["backup_removal"] = removal_review
                rec["backup_checksum_required"] = True
            _commit_receipt_state(rec,admit,exclusive_path=True)
            if not _state_export_current:
                raise RuntimeError("JSON rollback export unavailable; local media retained")
        metadata = deepcopy(_backup_metadata(rec))
        legacy = deepcopy(settings.get("backup_legacy_nested_destination")) if action == "sync" else None
        # Old workers reused a digest based on signature alone. Preserve
        # prior timestamp evidence but never authorize that optimization.
        prior = {k:v for k,v in ref.items() if k != "signature"} if action == "sync" and ref else None
        result = await call_backup("sync_fast" if fast else "sync_reuse" if legacy else "sync", timeout=7500, destination=destination, source=str(local.resolve().relative_to(RECORDINGS_DIR.resolve())), metadata=metadata, prior=prior, destination_identity=settings.get("backup_destination_identity"), proof_identity=True, **({"legacy":legacy} if legacy else {}))
        if recordings.get(rid) is not rec or not _backup_eligible(rec) or not same_local() or _backup_signature(local) != result["signature"]:
            raise RuntimeError("Recording changed; local media retained")
        if not initial_receipts_current() or not config_current() or _backup_metadata(rec) != metadata:
            raise RuntimeError("Recording metadata or policy changed; sync again before publishing receipt")
        candidate = result.get("ref")
        approved = [{"destination":destination,"identity":initial_config[1]}]
        if legacy:
            approved.append(legacy)
        if (not _receipt_proof_mode(candidate,fast) or not _receipt_metadata_matches(candidate,metadata)
                or candidate["bytes"]!=local_identity[2] or candidate.get("signature")!=result["signature"]
                or not any(candidate["destination"]==t["destination"]
                           and (candidate.get("destination_identity")==t.get("identity")
                                or t.get("identity") is None and destination.startswith("/"))
                           for t in approved)):
            raise RuntimeError("Backup returned unrelated receipt; local media retained")
        sync_identity = _worker_proof_identity(result)
        await _require_worker_proof(sync_identity)
        if (not _metadata_owner_current() or recordings.get(rid) is not rec or not _backup_eligible(rec)
                or not same_local() or not initial_receipts_current() or not config_current()
                or _backup_metadata(rec)!=metadata or _backup_signature(local)!=result["signature"]):
            raise RuntimeError("Recording or backup changed before receipt publication")
        # Freeze original ownership and receipt in the same durable update.
        def update():
            nonlocal removal_review
            for key in ("account_display_name", "account_username"):
                if not rec.get(key): rec[key] = metadata[key]
            _store_receipt(rec,candidate,primary=True)
            if not pending_sync:
                rec.pop("backup_error",None)
            if action=="evict":
                removal_review = {**removal_review,"receipt_sha256":_removal_digest(rec)}
                rec["backup_removal"] = removal_review
                rec["backup_checksum_required"] = True
            elif not fast and not pending_sync:
                rec.pop("backup_checksum_required",None)
        if pending_sync:
            check_sync_admission()
        _commit_receipt_state(rec,update,fields=("backup","backup_copies","backup_error","backup_checksum_required","backup_removal","account_display_name","account_username"),backup_policy=sync_policy,exclusive_path=action=="evict")
        if action == "evict":
            await _sync_mirrors(rec, rec["backup"], targets=eviction_targets)
            removal_review = rec["backup_removal"]
        else:
            await finish_mirrors(rec["backup"],sync_identity)
        if action != "evict" and not pending_sync and not _save_state_sync(durable=True):
            raise RuntimeError("Could not persist all backup receipts; local media retained")
        if action == "evict":
            # The host just verified BOTH objects. Persist receipt before unlink;
            # if interrupted, the existing file or the verified copy is retained.
            primary = rec["backup"]
            expected_primary = deepcopy(primary)
            expected_copies = deepcopy(rec.get("backup_copies", []))
            required = deepcopy([primary]+[_mirror_receipt(rec,t) for t in eviction_targets])
            def check_receipts():
                if (recordings.get(rid) is not rec or rec.get("backup") is not primary or primary != expected_primary
                        or rec.get("backup_copies", []) != expected_copies or not config_current()):
                    raise RuntimeError("Backup receipts changed during verification; local media retained")
            # Persist an unresolved checksum marker before requesting the
            # final proof set. A negative, interrupted or lost response must
            # not later be downgraded to mounted size-only authorization.
            _commit_receipt_state(rec,lambda:rec.update(backup_checksum_required=True),exclusive_path=True)
            proof_started = time.monotonic()
            identity = None
            identity_seen = False
            for proof in required:
                check_receipts()
                if time.monotonic()-proof_started >= 300:
                    raise RuntimeError("Backup proof window expired; local media retained")
                if (not proof or any(proof.get(k) != expected_primary.get(k) for k in
                        ("media", "md5", "bytes", "metadata", "metadata_md5", "metadata_bytes"))):
                    raise RuntimeError("Backup verification failed; local media retained")
                verified = await call_backup("verify", timeout=240, ref=proof, proof_identity=True)
                if verified.get("verified") is not True:
                    raise RuntimeError("Backup verification failed; local media retained")
                current = _worker_proof_identity(verified)
                if identity_seen and current != identity:
                    raise RuntimeError("Backup worker proof changed during eviction verification")
                identity, identity_seen = current, True
                check_receipts()
            await _require_worker_proof(identity)
            check_receipts()
            _check_eviction_policy(rec, eviction_job)
            if recordings.get(rid) is not rec or not _backup_eligible(rec) or not same_local() or _backup_signature(local) != result["signature"]:
                raise RuntimeError("Recording changed; local media retained")
            if _backup_metadata(rec) != metadata:
                raise RuntimeError("Recording metadata changed; sync again before removing the local file")
            if time.monotonic()-proof_started >= 300:
                raise RuntimeError("Backup proof window expired; local media retained")
            # Keep the exact attempt and final proof observation through unlink.
            _commit_receipt_state(rec,lambda:prepare_removal(identity))
            if not _state_export_current:
                raise RuntimeError("JSON rollback export unavailable; local media retained")
            prepared_review = deepcopy(rec["backup_removal"])
            prepared_export = _state_export_proof
            await _require_published_eviction_proof(rec, primary, expected_primary, identity, full=True)
            check_receipts()
            _check_eviction_policy(rec,eviction_job)
            if time.monotonic()-proof_started >= 300:
                raise RuntimeError("Backup proof window expired; local media retained")
            if rec.get("backup_checksum_required") is not True or not same_local() or _backup_metadata(rec)!=metadata:
                raise RuntimeError("Recording changed before removal; local media retained")
            _complete_local_eviction(rec,local,local_identity,deadline=proof_started+300,
                                     expected_review=prepared_review,expected_export=prepared_export)
        return
    if ref:
        if action == "sync" and not local:
            if fast:
                raise RuntimeError("Backup outside approved mounted folders; no video downloaded")
            metadata = deepcopy(_backup_metadata(rec))
            target_config = deepcopy((settings.get("backup_destination"), settings.get("backup_destination_identity")))
            expected_ref = deepcopy(ref)
            expected_copies = deepcopy(rec.get("backup_copies", []))
            def check_owner(current, expected, copies):
                if (recordings.get(rid) is not rec or not _backup_eligible(rec)
                        or not same_local() or rec.get("backup") is not current or current != expected
                        or rec.get("backup_copies", []) != copies or _backup_metadata(rec) != metadata
                        or (settings.get("backup_destination"), settings.get("backup_destination_identity")) != target_config
                        or _fast_mounted_backup_enabled() != quick_mode):
                    raise RuntimeError("Recording changed during backup metadata synchronization")
            def commit_receipt(candidate):
                def update():
                    _store_receipt(rec,candidate,primary=True)
                    if not pending_sync:
                        rec.pop("backup_checksum_required",None)
                if pending_sync:
                    check_sync_admission()
                _commit_receipt_state(rec,update,backup_policy=sync_policy)
            proof=await call_backup("sync_metadata",timeout=300,ref=expected_ref,metadata=metadata,proof_identity=True)
            updated=proof["ref"]
            check_owner(ref, expected_ref, expected_copies)
            if (not _receipt_proof_mode(updated,False) or not _receipt_metadata_matches(updated,metadata)
                    or any(updated.get(k) != expected_ref.get(k)
                           for k in ("destination", "destination_identity", "media", "md5", "bytes"))):
                raise RuntimeError("Backup media identity changed during metadata synchronization")
            sync_identity = _worker_proof_identity(proof)
            await _require_worker_proof(sync_identity)
            check_owner(ref,expected_ref,expected_copies)
            commit_receipt(updated)
            if destination and (destination!=updated["destination"] or updated.get("destination_identity")!=target_config[1]):
                expected_updated = deepcopy(updated)
                expected_copies = deepcopy(rec.get("backup_copies", []))
                proof=await call_backup("replicate",timeout=14800,ref=expected_updated,
                                        destination=destination,destination_identity=target_config[1],proof_identity=True)
                migrated=proof["ref"]
                check_owner(updated, expected_updated, expected_copies)
                if (not _receipt_proof_mode(migrated,False) or migrated.get("destination") != destination
                        or migrated.get("destination_identity") != target_config[1]
                        or any(migrated.get(k) != expected_updated.get(k)
                               for k in ("media", "md5", "bytes", "metadata", "metadata_md5", "metadata_bytes"))):
                    raise RuntimeError("Backup identity changed during replication")
                migrated_identity = _worker_proof_identity(proof)
                if pending_sync and migrated_identity != sync_identity:
                    raise RuntimeError("Backup worker proof changed during primary migration; check again")
                await _require_worker_proof(migrated_identity)
                check_owner(updated,expected_updated,expected_copies)
                commit_receipt(migrated)
            await finish_mirrors(rec["backup"],sync_identity)
            if not pending_sync:
                rec.pop("backup_error", None)
                _save_state()
            return
        expected_ref = deepcopy(ref)
        expected_copies = deepcopy(rec.get("backup_copies", []))
        metadata = deepcopy(_backup_metadata(rec))
        targets = deepcopy(_mirror_targets())
        def check_owner():
            if (not same_local() or recordings.get(rid) is not rec or not _backup_eligible(rec)
                    or rec.get("backup") is not ref or ref != expected_ref
                    or rec.get("backup_copies", []) != expected_copies
                    or not config_current() or _mirror_targets() != targets or _backup_metadata(rec) != metadata):
                raise RuntimeError("Recording changed during verification")
        verified = await call_backup("verify", timeout=240, ref=expected_ref, proof_identity=True)
        if verified.get("verified") is not True:
            raise RuntimeError("Backup media or metadata could not be verified")
        identity = _worker_proof_identity(verified)

        def check_proof(result):
            if _worker_proof_identity(result) != identity:
                raise RuntimeError("Backup worker proof changed during verification")

        check_owner()
        if local and action == "check":
            # Remote verification alone is insufficient: verify local bytes too.
            check = await call_backup("check_local", timeout=900, source=str(local.resolve().relative_to(RECORDINGS_DIR.resolve())), ref=expected_ref, metadata=metadata, proof_identity=True)
            if check.get("verified") is not True:
                raise RuntimeError("Local media or metadata differs; sync required")
            check_proof(check)
        if not local:
            check = await call_backup("check_metadata", ref=expected_ref, metadata=metadata, proof_identity=True)
            if check.get("verified") is not True:
                raise RuntimeError("Recording metadata differs; sync required")
            check_proof(check)
        check_owner()
        checked_targets = []
        for target in targets:
            mirror = _mirror_receipt(rec,target)
            if (not mirror or any(mirror.get(k) != expected_ref.get(k) for k in
                    ("media", "md5", "bytes", "metadata", "metadata_md5", "metadata_bytes"))):
                raise RuntimeError("Secondary backup is missing, outdated or unavailable")
            checked = await call_backup("verify",timeout=240,ref=deepcopy(mirror),proof_identity=True)
            if checked.get("verified") is not True:
                raise RuntimeError("Secondary backup is missing, outdated or unavailable")
            check_proof(checked)
            check_owner()
            checked_targets.append(target)
        await _require_worker_proof(identity)
        check_owner()
        # Replace rather than mutate existing receipts. Playback in flight
        # must observe the replacement, and a failed commit restores old proof.
        check_review()
        def update():
            reconcile_review()
            for target in checked_targets:
                mirror = _mirror_receipt(rec,target)
                _store_receipt(rec,{**mirror,"verified_at":time.time(),"verification_method":"checksum"})
            verified = {**ref,"verified_at":time.time(),"verification_method":"checksum"}
            verified.pop("remote_mtime_ns",None)
            _store_receipt(rec,verified,primary=True)
            if not pending_check:
                rec.pop("backup_error",None)
                rec.pop("backup_checksum_required",None)
        _commit_receipt_state(rec,update,backup_policy=sync_policy,exclusive_path=recovering)
        await finish_check(identity)
    elif action == "check":
        # No receipt: do not claim that an untracked copy is synchronized.
        return
    else:
        raise RuntimeError("No local media or backup receipt")


async def _recover_one(metadata, job):
    def check_running():
        if not _metadata_owner_current():
            raise RuntimeError("Metadata ownership requires reconciliation")
        if job.get("state","running") != "running":
            raise EvictionPolicyChanged("Catalog recovery paused or cancelled")
        return _catalog_job_location(job)
    target = check_running()
    quick = job.get("quick_recover") is True
    if not _valid_catalog_metadata(metadata):
        raise RuntimeError("Invalid catalog metadata path")
    rid = metadata.split("/")[3]
    if rid in recordings:
        if recordings[rid].get("backup_error")==_RECOVERY_PENDING:
            raise RuntimeError("Interrupted catalog recovery requires an explicit backup check")
        return 0
    if quick:
        if not _catalog_fast_supported(await call_backup("ping", timeout=2)):
            raise RuntimeError("Update the host worker for quick catalog recovery; no video checksum was started")
        check_running()
    payload=await call_backup("catalog_record_fast" if quick else "catalog_record",timeout=400,destination=target["destination"],metadata=metadata,destination_identity=target["identity"],proof_identity=True)
    check_running()
    try:
        ref=payload["ref"]
        if (not isinstance(ref, dict) or ref.get("metadata") != metadata or ref.get("destination") != target["destination"]
                or ((quick or target["identity"] is not None) and ref.get("destination_identity") != target["identity"])
                or (ref.get("verification_method") == "size_and_metadata") != quick):
            raise ValueError("Receipt does not match the approved catalog scope")
        rec=recover_record(payload,RECORDINGS_DIR.resolve(),allow_quick=quick)
        if rec["id"] != rid:
            raise ValueError("Catalog recording identity changed")
    except (ValueError,KeyError,TypeError) as exc:
        raise RuntimeError("Backup contains invalid or unsupported metadata") from exc
    identity=_worker_proof_identity(payload)
    await _require_worker_proof(identity)
    check_running()
    rid=rec["id"]
    if rid in recordings:
        return 0
    try:
        from recovery import require_recovery_path
        require_recovery_path(Path(rec["filepath"]))
        _require_exclusive_removal_name(rec)
    except (ValueError,OSError,RuntimeError) as exc:
        raise RuntimeError("Recovery path changed or is already indexed") from exc
    if identity is not None:
        rec["backup_error"]=_RECOVERY_PENDING
        if not quick:
            rec["backup_checksum_required"]=True
    recordings[rid]=rec
    guard = {"new_record":(rid,_removal_path_key())}
    if _state_owner_check is not None:
        guard["backup_policy"] = _removal_policy_snapshot()
    if not _save_state_sync(durable=True,**guard):
        recordings.pop(rid,None)
        raise RuntimeError("Could not persist recovered index")
    if not _metadata_owner_current():
        raise RuntimeError("Recovered index requires reconciliation")
    if identity is not None:
        from copy import deepcopy
        preimage=deepcopy(rec)
        policy=deepcopy(_removal_policy_snapshot())
        # Publish pending first: a lost reply or revocation during the
        # durable commit cannot expose an apparently verified receipt.
        await _require_worker_proof(identity)
        check_running()
        if recordings.get(rid) is not rec or rec!=preimage or _removal_policy_snapshot()!=policy:
            raise RuntimeError("Recovered index changed during verification")
        require_recovery_path(Path(rec["filepath"]))
        _require_exclusive_removal_name(rec)
        def settle():
            rec.pop("backup_error",None)
            rec.pop("backup_checksum_required",None)
        _commit_receipt_state(rec,settle,exclusive_path=True,backup_policy=policy if _state_owner_check is not None else None)
        if not _metadata_owner_current():
            raise RuntimeError("Recovered index requires reconciliation")
    return 0 if quick else rec["bytes"]


_MOUNT_CHANGED = "Backup destination filesystem changed. Confirm the original drive or vault is mounted, then click Save destination and start Sync now."
_MOUNT_UNAVAILABLE = "Backup destination could not be verified. Check the host backup worker and reconnect or unlock the original drive or vault. If its filesystem changed, save the destination again."
_MOUNT_BUSY = "Backup destination could not be checked while the host worker is busy. Retry after the current operation."
_MOUNT_WRONG_VAULT = "The original backup vault is not recognized. Unlock the original Cryptomator vault; automatic sync is blocked."
_MOUNT_RECONNECTING = "Original backup vault recognized. StreamRec will reconnect and reconcile existing backups automatically when idle."
_mount_validation_lock = asyncio.Lock()


def _has_persistent_mount(identity):
    return valid_mounted_identity(identity) and "marker" in identity


def _mounted_backup_snapshot():
    from copy import deepcopy
    return (settings.get("backup_destination") or "", deepcopy(settings.get("backup_destination_identity")))


async def _validate_backup_destination(destination, *, timeout, **options):
    # Serialize dashboard/monitor preflights and explicit settings validation
    # so a health poll cannot occupy the host transfer lock during Save.
    async with _mount_validation_lock:
        return await call_backup("validate", timeout=timeout, destination=destination, **options)


async def _observe_mounted_backup(destination):
    try:
        result = await _validate_backup_destination(destination, timeout=5)
    except RuntimeError as exc:
        if "already running" in str(exc) or "busy" in str(exc).lower():
            return None, _MOUNT_BUSY
        return None, _MOUNT_UNAVAILABLE
    current = result.get("identity")
    if result.get("destination") != destination or not valid_mounted_identity(current):
        return None, _MOUNT_CHANGED
    return current, None


async def _mounted_backup_problem(destination, identity):
    """Read-only preflight; never silently adopt a different mounted folder."""
    if not destination.startswith("/"):
        return None
    if not valid_mounted_identity(identity):
        return _MOUNT_CHANGED
    current, problem = await _observe_mounted_backup(destination)
    if problem:
        return problem
    if current != identity:
        if _has_persistent_mount(identity):
            return _MOUNT_RECONNECTING if same_persistent_mount(identity, current) else _MOUNT_WRONG_VAULT
        return _MOUNT_CHANGED
    return None


def _persistent_mount_snapshot():
    from copy import deepcopy
    return (*_mounted_backup_snapshot(), deepcopy(settings.get("backup_legacy_nested_destination")))


async def _inspect_persistent_mounts(snapshot):
    destination, old, legacy = snapshot
    current, problem = await _observe_mounted_backup(destination)
    if problem:
        return None, None, problem
    if not same_persistent_mount(old, current):
        return None, None, _MOUNT_WRONG_VAULT
    if legacy is not None:
        if (not isinstance(legacy, dict) or legacy.get("destination") != destination.rstrip("/") + "/StreamRec"
                or not valid_mounted_identity(legacy.get("identity"))):
            return None, None, _MOUNT_CHANGED
        nested, problem = await _observe_mounted_backup(legacy["destination"])
        if problem:
            return None, None, problem
        if nested != legacy["identity"] and not same_persistent_mount(legacy["identity"], nested):
            return None, None, _MOUNT_WRONG_VAULT
        # Nested archives must still reside on the same mounted vault, not a
        # separately mounted directory underneath it.
        if (nested["device"] != current["device"] or nested.get("mount_id") != current["mount_id"]):
            return None, None, _MOUNT_WRONG_VAULT
        legacy = {**legacy, "identity": nested}
    return current, legacy, None


async def _refresh_persistent_mount():
    """Refresh transient mount identity only for the previously enrolled vault."""
    from copy import deepcopy
    snapshot = _persistent_mount_snapshot()
    if not _has_persistent_mount(snapshot[1]):
        return None
    if (_backup_task and not _backup_task.done()) or _backup_operations or _maintenance_enabled():
        return _MOUNT_BUSY
    policy = deepcopy(_removal_policy_snapshot())
    identity, legacy, problem = await _inspect_persistent_mounts(snapshot)
    if problem:
        return problem
    if (snapshot != _persistent_mount_snapshot() or policy != _removal_policy_snapshot()
            or (_backup_task and not _backup_task.done()) or _backup_operations
            or _maintenance_enabled() or not _metadata_owner_current()):
        return _MOUNT_BUSY
    if (identity, legacy) == snapshot[1:]:
        return None
    # Keep all old recording receipts intact. Existing sync/check paths must
    # reconcile them against the new mount before playback/removal is allowed.
    settings.update(backup_destination_identity=identity, backup_legacy_nested_destination=legacy)
    if not _save_state_sync(durable=True, backup_policy=policy if _state_owner_check is not None else None):
        settings.update(backup_destination_identity=snapshot[1], backup_legacy_nested_destination=snapshot[2])
        return "Could not persist the recognized backup vault; backup deferred."
    _backup_progress["last_periodic_finished"] = None
    logger.info("Recognized original Cryptomator backup vault; refreshed mount identity")
    return None


async def _require_persistent_mount_ready():
    problem = await _refresh_persistent_mount()
    if problem:
        raise HTTPException(409, problem)


async def _mounted_sync_problem(job):
    problem = await _mounted_backup_problem(job["destination"], job.get("destination_identity"))
    if problem:
        return problem
    legacy = settings.get("backup_legacy_nested_destination")
    if _has_persistent_mount(job.get("destination_identity")) and legacy:
        return await _mounted_backup_problem(legacy["destination"], legacy.get("identity"))
    return None


async def _run_backup(job):
    try:
        # Do not invalidate hundreds of recording receipts if a shared mount
        # is already unavailable or has changed since explicit authorization.
        mounted_sync = job["action"] == "sync" and job.get("destination", "").startswith("/")
        if mounted_sync:
            problem = await _mounted_sync_problem(job)
            if job["state"] in ("pausing", "cancelling") or problem:
                if problem:
                    job["error"] = problem
                    if job["state"] == "running":
                        job["state"] = "cancelled"
                job["state"] = {"pausing": "paused", "cancelling": "cancelled"}.get(job["state"], job["state"])
                return
        index = job["done"]
        auto_sync = job.get("automatic_sync") is True and job["action"] == "sync"
        known = set(job["ids"]) if auto_sync else set()
        scan_after = time.monotonic()
        while index < len(job["ids"]):
            if job["state"] in ("pausing", "cancelling"):
                break
            # Interleave up to four fresh recordings per eight completed
            # operations, but never preempt an active transfer. Bound scans
            # and only add work under the still-current authorization.
            if (auto_sync and index > 0 and index % 8 == 0 and time.monotonic() >= scan_after
                    and settings.get("backup_auto") and not _maintenance_enabled()
                    and job["destination"] == settings.get("backup_destination")
                    and job.get("destination_identity") == settings.get("backup_destination_identity")
                    and job.get("mirrors", []) == _mirror_targets()):
                from itertools import islice
                fresh = []
                scope, now = _sync_retry_scope(), time.time()
                for new_id in islice(reversed(recordings), 256):
                    candidate = recordings[new_id]
                    if (new_id not in known and not candidate.get("backup") and not candidate.get("backup_error")
                            and _sync_retry_ready(candidate, scope, now) and _backup_eligible(candidate)
                            and _sync_category(candidate, _backup_record_status(candidate), False) == "new"):
                        fresh.append(new_id)
                        if len(fresh) == 4:
                            break
                if fresh:
                    job["ids"][index:index] = fresh
                    known.update(fresh)
                    job["total"] = len(job["ids"])
                    job["total_bytes"] = job.get("total_bytes", 0) + sum(
                        int(recordings[new_id].get("bytes") or 0) for new_id in fresh)
                    _backup_progress["total"] = job["total"]
                scan_after = time.monotonic() + 15
            rid = job["ids"][index]
            rec = recordings.get(rid)
            _backup_progress["current"] = rid
            job["current"] = rid
            job["current_file"] = (rec or {}).get("filename") or rid
            _journal_backup()
            owns_busy = rid not in _backup_busy
            _backup_busy.add(rid)
            try:
                if job["action"] == "recover":
                    job["processed_bytes"] += await _recover_one(rid,job)
                    job["succeeded"] += 1
                    index += 1
                    job["done"] = index
                    _backup_progress["done"] = index
                    _journal_backup()
                    continue
                if rec is None:
                    raise RuntimeError("Recording no longer exists")
                if job.get("verified_only") and (cleanup_protected(rec) or not rec.get("backup") or not _library_media_path(rec)):
                    raise EvictionPolicyChanged("Protected favorite, missing receipt, or missing local file; skipped", stop=False)
                if job["action"] == "evict":
                    await _backup_one(rec, job["destination"], job["action"], eviction_job=job)
                else:
                    await _backup_one(rec, job["destination"], job["action"], operation_job=job)
                if not _metadata_owner_current():
                    raise RuntimeError("Recording state requires reconciliation")
                job["succeeded"] += 1
                job["processed_bytes"] += int(rec.get("bytes") or 0)
            except EvictionPolicyChanged as exc:
                # A policy stop does not invalidate an otherwise verified receipt.
                # Keep the current index intact on pause so resume can retry it.
                if exc.stop:
                    if job["state"] not in ("pausing", "cancelling"):
                        job["state"] = "cancelling"
                    job["error"] = str(exc)
                    break
                job["failed"][rid] = str(exc)
            except Exception as exc:
                # An unlink or restore publication may already have occurred.
                # Never infer retention from a failed syscall or metadata commit.
                error = str(exc)[:250] if isinstance(exc, RuntimeError) else "Backup operation failed; reconciliation required"
                if (job["action"] not in ("sync","check") and rec is not None
                        and recordings.get(rid) is rec and rid not in _backup_operations
                        and not _local_path_requires_review(rec)):
                    try:
                        _commit_receipt_state(rec,lambda:rec.update(backup_error=error),
                                              exclusive_path=job["action"] in ("evict","restore"))
                    except RuntimeError:
                        # Preserve committed conflicting evidence; still record
                        # the original job failure.
                        pass
                job["failed"][rid] = error
                details = backup_failure_details(exc, job["action"])
                job.setdefault("failure_details", {})[rid] = details
                job["error"] = error
                _backup_progress["error"] = error
                worker_wide = details["code"] in ("busy", "worker_unavailable", "reply_uncertain")
                if (job["action"] == "sync" and not worker_wide and rec is not None
                        and recordings.get(rid) is rec and rid not in _backup_operations
                        and job["state"] == "running" and not _local_path_requires_review(rec)
                        and job["destination"] == settings.get("backup_destination")
                        and job.get("destination_identity") == settings.get("backup_destination_identity")
                        and job.get("mirrors", []) == _mirror_targets()):
                    retry = backup_retry_state(rec.get("backup_retry"), details,
                        key=_sync_retry_key(rec, _sync_retry_scope()), now=time.time(),
                        interval=max(5, int(settings.get("backup_interval_minutes", 30))) * 60)
                    try:
                        _commit_receipt_state(rec, lambda: rec.update(backup_retry=retry), fields=("backup_retry",))
                    except (RuntimeError, OSError, sqlite3.Error):
                        logger.warning("Could not persist backup retry diagnostics")
                if auto_sync and worker_wide and job["state"] == "running":
                    _defer_automatic_sync(job)
                    job["state"] = "cancelling"
                if mounted_sync and job["state"] == "running":
                    # A mount can disappear after the preflight. Distinguish
                    # a destination-wide outage from an individual file error.
                    problem = await _mounted_sync_problem(job)
                    if problem:
                        job["error"] = problem
                        if job["state"] == "running":
                            if auto_sync:
                                _defer_automatic_sync(job)
                            job["state"] = "cancelling"
            finally:
                if owns_busy:
                    _backup_busy.discard(rid)
            index += 1
            job["done"] = index
            _backup_progress["done"] = index
            _journal_backup()
        job["state"] = {"pausing":"paused", "cancelling":"cancelled"}.get(job["state"], "completed")
    except asyncio.CancelledError:
        if job.get("automatic_sync") and job["state"] == "running" and _capture_shutdown:
            job["restart_pending"] = True
        job["state"] = "interrupted"
        raise
    except Exception:
        job["state"] = "interrupted"
        job["error"] = "Backup journal unavailable; review and resume"
        logger.exception("Backup journal failed")
    finally:
        job["current"] = None
        job["current_file"] = None
        job["finished_at"] = time.time()
        job["outcome"] = ("partial" if job.get("succeeded") else "blocked") if job.get("deferred") else (
            "completed_with_failures" if job["state"] == "completed" and job.get("failed") else job["state"])
        finished = time.time()
        # A transport outage must not consume the normal periodic interval.
        # Once the worker cooldown expires, replan every unfinished row.
        if job.get("deferred"):
            _backup_progress["last_periodic_finished"] = None
        elif not job.get("fresh_only"):
            _backup_progress["last_periodic_finished"] = finished
        _backup_progress.update(running=False, current=None, last_finished=finished, error=job.get("error"))
        try:
            _journal_backup()
        except Exception:
            logger.exception("Failed to save backup job")


def _launch_backup(job):
    global _backup_task, _backup_job
    _require_new_work_allowed()
    if job.get("action") == "recover":
        try:
            _catalog_job_location(job)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
    if job.get("action") == "evict" and (bool(job.get("quick_remove")) != _fast_mounted_backup_enabled() or (job.get("quick_remove") and (job.get("automatic_cleanup") or job.get("legacy_nested_destination") != settings.get("backup_legacy_nested_destination")))):
        raise HTTPException(409, "Removal mode changed or not authorized; select recordings again")
    _backup_job = job
    job.pop("restart_pending", None)
    job.pop("deferred", None)
    job.pop("outcome", None)
    job.update(state="running", finished_at=None, error=None)
    try:
        _journal_backup()
    except Exception as exc:
        job["state"] = "interrupted"
        raise HTTPException(507, "Could not persist backup job") from exc
    _backup_progress.update(running=True, action=job["action"], done=job["done"], total=len(job["ids"]), error=None, current=None)
    _backup_task = asyncio.create_task(_run_backup(job))


def _start_backup(action, ids=None, *, verified_only=False, automatic_cleanup=False, automatic_sync=False, fresh_only=False, quick_remove=False, quick_recover=False, catalog_legacy=False):
    _require_new_work_allowed()
    catalog_fields = {}
    if action == "recover":
        target = _catalog_location(catalog_legacy)
        if not target or bool(quick_recover) != _fast_mounted_backup_enabled():
            raise HTTPException(409, "Explicit mounted catalog recovery confirmation or approved destination required")
        catalog_fields = {"quick_recover": bool(quick_recover), "catalog_legacy": bool(catalog_legacy), "catalog_target": target}
    if action == "evict" and (bool(quick_remove) != _fast_mounted_backup_enabled() or (quick_remove and (automatic_cleanup or not verified_only))):
        raise HTTPException(409, "Explicit mounted removal confirmation required")
    if _backup_task and not _backup_task.done():
        raise HTTPException(409, "Backup job already running")
    destination = settings.get("backup_destination", "")
    if not BACKUP_SOCKET.exists() or (action in ("sync", "evict") and not destination):
        raise HTTPException(409, "Choose a destination and start the host backup worker")
    ids = list(dict.fromkeys(ids)) if ids is not None else [rid for rid, rec in recordings.items() if _backup_eligible(rec) and not _private_capture_indexed(rec)]
    if action != "recover" and any(_private_capture_indexed(recordings.get(rid, {})) for rid in ids):
        raise HTTPException(409, "Publish staged capture in Operations first")
    if action=="check":
        ids=[rid for rid in ids if recordings.get(rid,{}).get("backup")]
    if not ids:
        raise HTTPException(409, "No eligible recordings")
    if fresh_only:
        # Keep the periodic retry/cleanup clock independent of quick uploads.
        _backup_progress.setdefault("last_periodic_finished", _backup_progress.get("last_finished"))
    from copy import deepcopy
    _launch_backup(deepcopy({**catalog_fields, "id":uuid.uuid4().hex, "action":action, "ids":ids, "destination":destination,
                    "fresh_only":fresh_only, "automatic_sync":automatic_sync,
                    "quick_remove":bool(quick_remove), "legacy_nested_destination":settings.get("backup_legacy_nested_destination") if quick_remove else None,
                    "destination_identity":settings.get("backup_destination_identity"), "mirrors":_mirror_targets(), "verified_only":verified_only, "automatic_cleanup":automatic_cleanup,
                    "done":0, "succeeded":0, "failed":{}, "processed_bytes":0,
                    "total":len(ids), "total_bytes":sum(int(recordings.get(rid,{}).get("bytes") or 0) for rid in ids),
                    "started_at":time.time(), "state":"running"}))


@app.get("/api/backup/catalog")
async def backup_catalog(offset: int = 0, legacy: bool = False):
    target = _catalog_location(legacy)
    if not target:
        raise HTTPException(400,"Choose a backup destination")
    if _backup_progress["running"]:
        raise HTTPException(409,"Wait for the current backup job")
    try:
        result=await call_backup("catalog",timeout=240,destination=target["destination"],destination_identity=target["identity"],offset=offset)
        if _catalog_location(legacy) != target:
            raise HTTPException(409, "Catalog destination changed; scan again")
        for entry in result["entries"]:
            entry["indexed"]=entry["id"] in recordings
        return result
    except RuntimeError as exc:
        raise HTTPException(503,str(exc)) from None


@app.post("/api/backup/catalog/recover")
async def backup_catalog_recover(req: BackupCatalogRequest):
    if not settings.get("backup_destination") or not 1<=len(req.metadata)<=1000:
        raise HTTPException(400,"Choose a destination and up to 1000 metadata files")
    # Validate exact catalog path shape before sending to the worker.
    for relative in req.metadata:
        if not _valid_catalog_metadata(relative):
            raise HTTPException(400,"Invalid catalog metadata path")
    target = _catalog_location(req.legacy)
    quick = _fast_mounted_backup_enabled()
    if not target or req.confirm_mounted_recovery != quick:
        raise HTTPException(409, "Confirm the current catalog destination and verification mode")
    if quick:
        try:
            supported = _catalog_fast_supported(await call_backup("ping", timeout=2))
        except RuntimeError as exc:
            raise HTTPException(503, "Host backup worker is unavailable") from exc
        if not supported:
            raise HTTPException(503, "Update the host worker for quick catalog recovery; no video checksum was started")
        if _catalog_location(req.legacy) != target or not _fast_mounted_backup_enabled():
            raise HTTPException(409, "Catalog destination or verification mode changed; scan again")
    _start_backup("recover",req.metadata,quick_recover=quick,catalog_legacy=req.legacy)
    return {"ok":True,"job":_job_public(_backup_job)}


@app.get("/api/backup/jobs")
async def backup_jobs():
    return {"jobs":[_job_public(j) for j in state_store.jobs(STATE_FILE)]}


@app.post("/api/backup/jobs/{job_id}/control")
async def backup_job_control(job_id: str, req: BackupJobControl):
    global _backup_job
    job = _backup_job
    if job and job["id"] == job_id and _backup_progress["running"]:
        if req.action not in ("pause", "cancel"):
            raise HTTPException(409, "Job is already running")
        job["state"] = "pausing" if req.action == "pause" else "cancelling"
        _journal_backup()
        return {"job":_job_public(job)}
    if _backup_progress["running"]:
        raise HTTPException(409, "Another backup job is running")
    job = next((j for j in state_store.jobs(STATE_FILE) if j["id"] == job_id), None)
    if job is None:
        raise HTTPException(404, "Backup job not found")
    if req.action == "cancel" and job["state"] in ("paused", "interrupted"):
        job["state"] = "cancelled"
        _write_backup_job(job)
        if _backup_job and _backup_job["id"] == job_id:
            _backup_job = job
        return {"job":_job_public(job)}
    if req.action != "resume" or job["state"] not in ("paused", "interrupted"):
        raise HTTPException(409, "Job cannot be resumed")
    if job.get("action") == "evict" and job.get("verified_only") and "automatic_cleanup" not in job:
        raise HTTPException(409, "Legacy eviction authorization is ambiguous; cancel and select recordings again")
    if (job.get("action") == "sync" and job["destination"] == settings.get("backup_destination")
            and same_persistent_mount(job.get("destination_identity"), settings.get("backup_destination_identity"))):
        await _require_persistent_mount_ready()
        if (job["destination"] == settings.get("backup_destination")
                and same_persistent_mount(job.get("destination_identity"), settings.get("backup_destination_identity"))):
            job["destination_identity"] = settings.get("backup_destination_identity")
    if (job["destination"] != settings.get("backup_destination") or
            job.get("destination_identity") != settings.get("backup_destination_identity") or job.get("mirrors",[])!=_mirror_targets()):
        raise HTTPException(409, "Restore the original destination before resuming")
    _launch_backup(job)
    return {"job":_job_public(job)}


@app.post("/api/backup/bulk")
async def backup_bulk(req: BackupBulkRequest):
    if req.action not in ("sync", "check", "evict", "restore") or not 1 <= len(req.ids) <= 1000:
        raise HTTPException(400, "Select 1-1000 recordings and a valid operation")
    ids = list(dict.fromkeys(req.ids))
    if req.action == "evict" and not req.confirm_remove:
        raise HTTPException(400, "Explicit local removal confirmation required")
    quick_remove = req.action == "evict" and _fast_mounted_backup_enabled()
    if req.action == "evict" and req.confirm_mounted_remove and not quick_remove:
        raise HTTPException(409, "Mounted removal mode changed; refresh and select recordings again")
    if quick_remove and not req.confirm_mounted_remove:
        raise HTTPException(400, "Confirm the mounted backup has finished syncing to cloud storage before local removal")
    for rid in ids:
        rec = recordings.get(rid)
        if not rec or not _backup_eligible(rec):
            raise HTTPException(409, "Selection includes an unavailable or active recording")
        if quick_remove and not _quick_removal_ready(rec):
            raise HTTPException(409, "Select only current quick-checked local copies; favorites are protected")
        if req.action == "evict" and not quick_remove and (cleanup_protected(rec) or not _library_media_path(rec) or _backup_record_status(rec) != "verified"):
            raise HTTPException(409, "Bulk removal requires verified local media; favorites are protected")
        if req.action == "check" and not rec.get("backup"):
            raise HTTPException(409, "Verification requires an existing backup receipt")
        if req.action == "restore" and (_library_media_path(rec) or not rec.get("backup")):
            raise HTTPException(409, "Restore selection must contain backup-only recordings")
    if req.action in ("sync", "check"):
        await _require_persistent_mount_ready()
    _start_backup(req.action, ids, verified_only=req.action == "evict", quick_remove=quick_remove)
    return {"ok":True, "job":_job_public(_backup_job)}


def _cleanup_plan(*, preview=False):
    # Existing direct-cloud emergency policy only; this projection never
    # grants permission or substitutes for the immediate deletion fences.
    reserve = _reserve_bytes()
    result = {"recordings": [], "bytes": 0, "skipped": {}, "truncated": False,
              "target_bytes": 0, "remaining_target_bytes": 0}
    if not reserve:
        result["status"] = "reserve_disabled"
        return result
    try:
        shortage = max(0, 2 * reserve - shutil.disk_usage(RECORDINGS_DIR).free)
    except OSError:
        result["status"] = "volume_unavailable"
        return result
    result["target_bytes"] = shortage
    result["status"] = "review" if shortage else "space_target_met"
    if not shortage:
        return result
    cutoff = time.time() - max(0, int(settings.get("backup_keep_local_days", 7))) * 86400

    def skip(reason):
        result["skipped"][reason] = result["skipped"].get(reason, 0) + 1

    # A path may be indexed twice, even if its inode has only one link.
    # Lexical normalization uses the same alias rule as the deletion guard.
    path_key = _removal_path_key()
    paths = {}
    for rec in recordings.values():
        if rec.get("filepath") not in (None, ""):
            try:
                key = path_key(rec["filepath"])
                paths[key] = paths.get(key, 0) + 1
            except (ValueError, TypeError, state_store.SnapshotConflict):
                # The commit guard would refuse an invalid indexed owner.
                # Don't advertise potentially destructive candidates either.
                result["status"] = "index_requires_review"
                result["remaining_target_bytes"] = shortage
                return result

    for examined, rec in enumerate(sorted(recordings.values(), key=lambda r: retention_timestamp(r) or float("inf"))):
        if shortage <= 0:
            break
        if preview and examined >= 10_000:
            result["truncated"] = True
            break
        if cleanup_protected(rec):
            skip("favorite_or_pin")
            continue
        created = retention_timestamp(rec)
        if created is None:
            skip("retention_age_unknown")
            continue
        if created > cutoff:
            skip("retention_window")
            continue
        rid = rec.get("id")
        if rec.get("status") not in FINISHED or rid in _backup_busy or _recording_finalizing(rid, rec):
            skip("active_or_unavailable")
            continue
        if _local_path_requires_review(rec) or _removal_unresolved(rec) or _private_capture_indexed(rec):
            skip("requires_reconciliation")
            continue
        if not rec.get("backup"):
            skip("no_verified_copy")
            continue
        local = _library_media_path(rec)
        if not local:
            skip("no_local_copy")
            continue
        try:
            # Do not follow a link or count an alternate name of this media.
            info = local.lstat()
            if (_removal_path(rec) != local or not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1 or paths.get(path_key(rec["filepath"]), 0) != 1):
                skip("path_not_exclusive")
                continue
        except (OSError, RuntimeError, ValueError, TypeError, state_store.SnapshotConflict):
            skip("path_not_exclusive")
            continue
        if _backup_record_status(rec, local_path=local) != "verified":
            skip("no_verified_copy")
            continue
        size = info.st_size
        result["recordings"].append({"id": rid, "filename": rec.get("filename"), "bytes": size,
                                     "reason": "older_verified_local_copy"})
        result["bytes"] += size
        shortage -= size
    result["remaining_target_bytes"] = max(0, shortage)
    return result


def _cleanup_candidates():
    return _cleanup_plan()["recordings"]


@app.get("/api/backup/cleanup-plan")
async def backup_cleanup_plan():
    direct = settings.get("backup_destination_kind") == "direct_cloud"
    return {**_cleanup_plan(preview=True), "policy": "low_space_backup_cleanup",
            "automatic_allowed": direct, "enabled": bool(settings.get("backup_auto_cleanup")),
            "automatic_blocked_reason": None if direct else "requires_direct_cloud",
            "estimate_only": True}


def _backup_interval_elapsed():
    last = _backup_progress.get("last_periodic_finished", _backup_progress.get("last_finished"))
    return time.time() - (last or 0) >= max(5, int(settings.get("backup_interval_minutes", 30))) * 60


def _backup_blocker():
    """Shared scheduler and dashboard gate, including jobs hidden by newer history."""
    if not _metadata_owner_current():
        return "metadata"
    if _maintenance_enabled():
        return "maintenance"
    if _backup_task and not _backup_task.done():
        return "running"
    if not settings.get("backup_destination"):
        return "destination"
    if not BACKUP_SOCKET.exists():
        return "worker"
    if _backup_job and _backup_job.get("state") not in ("completed", "cancelled"):
        return "review"
    try:
        if state_store.jobs(STATE_FILE, limit=0):
            return "review"
    except (OSError, ValueError, sqlite3.Error):
        return "journal"
    return None


def _automatic_backup_ready(*, ignore_interval=False):
    return bool(settings.get("backup_auto") and (ignore_interval or _backup_interval_elapsed())
                and not _backup_blocker())


def _sync_category(rec, status, fast):
    """Classify eligible recordings without granting permission to remove anything."""
    if status == "working":
        return "working"
    if _private_capture_indexed(rec) or _removal_unresolved(rec) or _local_path_requires_review(rec):
        return "review"
    if status == "pending":
        return "new"
    if status in ("verified", "backup_only") or (fast and status == "quick_checked"):
        return "current"
    if status in ("outdated", "different_destination", "quick_checked"):
        return "update"
    return "retry" if status == "unverified" else "review"


def _sync_queue(*, fresh_only=False, automatic=False):
    """One incremental planner; explicit manual sync bypasses automatic backoff."""
    fast = _fast_mounted_backup_enabled()
    groups = {"new": [], "retry": [], "update": []}
    scope = _sync_retry_scope() if automatic else None
    now = time.time()
    for rid, rec in recordings.items():
        if automatic and not _sync_retry_ready(rec, scope, now):
            continue
        if fresh_only and (rec.get("backup") or rec.get("backup_error")):
            continue
        if not _backup_eligible(rec):
            continue
        category = _sync_category(rec, _backup_record_status(rec), fast)
        if category in groups and (not fresh_only or category == "new"):
            groups[category].append(rid)
    return [rid for group in groups.values() for rid in group]


async def _backup_monitor():
    while True:
        _operations.pulse("backup_monitor")
        await asyncio.sleep(30)
        try:
            if _sync_destination_deferred():
                continue
            # Recognition runs even with automatic uploads disabled. Never
            # change an active or destructive job's saved authorization.
            if _has_persistent_mount(settings.get("backup_destination_identity")):
                if await _refresh_persistent_mount():
                    continue
            if not _automatic_backup_ready(ignore_interval=True):
                continue
            periodic = _backup_interval_elapsed()
            if periodic and settings.get("backup_auto_cleanup") and settings.get("backup_destination_kind")=="direct_cloud" and not _space_available():
                destination=settings["backup_destination"]
                identity=settings.get("backup_destination_identity")
                validated=await call_backup("validate",timeout=20,destination=destination)
                if not _automatic_backup_ready():
                    continue
                if (validated.get("kind")=="direct_cloud" and validated.get("identity")==identity
                        and settings.get("backup_destination")==destination and settings.get("backup_destination_identity")==identity
                        and settings.get("backup_auto") and settings.get("backup_auto_cleanup") and not _space_available()):
                    candidates=_cleanup_candidates()
                    if candidates:
                        _start_backup("evict",[r["id"] for r in candidates],verified_only=True,automatic_cleanup=True)
                        continue
            pending = _sync_queue(fresh_only=not periodic, automatic=True)
            if pending:
                snapshot = _mounted_backup_snapshot()
                if snapshot[0].startswith("/"):
                    if await _mounted_backup_problem(*snapshot):
                        continue
                    # Recheck after awaiting the host; settings and job
                    # admission may have changed while validation was running.
                    if snapshot != _mounted_backup_snapshot() or not _automatic_backup_ready(ignore_interval=not periodic):
                        continue
                _start_backup("sync", pending, automatic_sync=True, fresh_only=not periodic)
        except (HTTPException,RuntimeError,OSError):
            logger.warning("Automatic backup deferred", exc_info=True)


@app.get("/api/backup/attention")
async def backup_attention():
    """Lightweight dashboard warning, including immediately after a reboot."""
    snapshot = _mounted_backup_snapshot()
    if not snapshot[0].startswith("/"):
        return {"checked": True, "error": None}
    if _backup_task and not _backup_task.done():
        # The worker serializes validation with transfers. Do not report
        # a busy worker as an unplugged disk or clear a known warning.
        return {"checked": False, "error": None}
    if _has_persistent_mount(snapshot[1]):
        persistent = _persistent_mount_snapshot()
        identity, legacy, problem = await _inspect_persistent_mounts(persistent)
        if persistent != _persistent_mount_snapshot():
            return {"checked": False, "error": None}
        if not problem and (identity, legacy) != persistent[1:]:
            problem = _MOUNT_RECONNECTING
    else:
        problem = await _mounted_backup_problem(*snapshot)
    if problem == _MOUNT_BUSY or snapshot != _mounted_backup_snapshot() or (_backup_task and not _backup_task.done()):
        return {"checked": False, "error": None}
    return {"checked": True, "error": problem}


@app.get("/api/backup")
async def backup_status():
    worker_available = BACKUP_SOCKET.exists()
    transfer=None
    catalog_fast_available=False
    if worker_available:
        try:
            worker=await call_backup("ping", timeout=2)
            transfer=worker.get("transfer") if _backup_progress["running"] else None
            catalog_fast_available=_catalog_fast_supported(worker)
            protocol = worker.get("worker_status_protocol")
            _operations.note_worker("reachable", type(protocol) is int and protocol == 1)
        except RuntimeError:
            worker_available = False
            _operations.note_worker("unreachable")
    else:
        _operations.note_worker("socket_absent")
    # Construct the view after the only await. Reuse observations within this
    # response, never across polls or in destructive action admission.
    rows = []
    counts = dict.fromkeys(("pending", "verified", "backup_only", "quick_checked", "unverified", "working", "different_destination", "outdated"), 0)
    fast_checks = _fast_mounted_backup_enabled()
    retry_scope = _sync_retry_scope()
    for rec in recordings.values():
        if rec.get("status") not in FINISHED or _recording_finalizing(rec.get("id"), rec):
            continue
        local = _library_media_path(rec)
        if not local and not rec.get("backup"):
            continue
        meta = _backup_metadata(rec)
        status = _backup_record_status(rec, local_path=local, metadata=meta)
        ready = (fast_checks and not cleanup_protected(rec)
                 and _quick_removal_evidence(rec, local, status))
        rows.append({"sync_category": _sync_category(rec, status, fast_checks),
                     "id": rec.get("id"), "filename": rec.get("filename"), "platform": meta.get("platform"),
                     "account": meta.get("account_display_name"), "username": meta.get("account_username"),
                     "bytes": rec.get("bytes", 0), "status": status, "local_available": bool(local),
                     "backup": rec.get("backup"), "copies": rec.get("backup_copies", []), "error": rec.get("backup_error"), "favorite": bool(rec.get("is_favorite")),
                     "cleanup_protected": cleanup_protected(rec),
                     "publication_required": _private_capture_indexed(rec), "quick_removal_ready": ready,
                     "removal_review": _removal_status(rec,local),
                     "retry": _sync_retry_public(rec, retry_scope)})
        if status in counts:
            counts[status] += 1
    blocker = _backup_blocker()
    progress = {**_backup_progress, "transfer": transfer}
    if not _sync_destination_deferred():
        progress.pop("deferred", None)
    return {"blocker": blocker or (None if worker_available else "worker"),
            "destination": settings.get("backup_destination", ""), "auto_sync": bool(settings.get("backup_auto")),
            "persistent_destination": _has_persistent_mount(settings.get("backup_destination_identity")),
            "legacy_nested_destination": settings.get("backup_legacy_nested_destination"),
            "fast_mounted_checks": fast_checks, "catalog_fast_available": catalog_fast_available,
            "job": _job_public(_backup_job),
            "mirrors": _mirror_targets(), "destination_kind": settings.get("backup_destination_kind") or ("mounted_folder" if settings.get("backup_destination","").startswith("/") else "unknown_remote"),
            "auto_cleanup":bool(settings.get("backup_auto_cleanup")),"keep_local_days":settings.get("backup_keep_local_days",7),
            "reserve_bytes":_reserve_bytes(),
            "interval_minutes": settings.get("backup_interval_minutes", 30), "worker_available": worker_available,
            "progress": progress, "counts": counts, "recordings": rows, "excluded": len(recordings)-len(rows)}


@app.get("/api/backup/destinations")
async def backup_destinations():
    try:
        return await call_backup("destinations", timeout=20)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


@app.get("/api/backup/folders")
async def backup_folders(path: str | None = None, show_hidden: bool = False):
    try:
        return await call_backup("browse", timeout=15, path=path, show_hidden=show_hidden)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from None


async def _enroll_mounted_settings_target(target, identity, previous):
    if not valid_mounted_identity(identity):
        raise RuntimeError("Mounted destination identity could not be validated")
    options = {"enroll_mount": True, "expected_identity": identity}
    if _has_persistent_mount(previous):
        options["expected_marker"] = previous["marker"]
    result = await _validate_backup_destination(target, timeout=20, **options)
    observed = result.get("identity")
    if (result.get("destination") != target or not valid_mounted_identity(observed)
            or any(observed[k] != identity[k] for k in ("device", "inode"))
            or (_has_persistent_mount(identity) and identity != observed)
            or (_has_persistent_mount(previous) and not same_persistent_mount(previous, observed))):
        raise RuntimeError("Mounted destination changed during authorization; confirm the original vault")
    return observed


@app.put("/api/backup/settings")
async def backup_settings(req: BackupSettingsRequest):
    from copy import deepcopy
    previous_policy = deepcopy(_removal_policy_snapshot())
    if _backup_task and not _backup_task.done():
        raise HTTPException(409, "Wait for the running backup to finish")
    if not 5 <= req.interval_minutes <= 1440:
        raise HTTPException(400, "Interval must be 5–1440 minutes")
    target = ""
    identity = None
    validated = {}
    if req.destination.strip():
        try:
            validated = await _validate_backup_destination(req.destination.strip(), timeout=20)
            target, identity = validated["destination"], validated.get("identity")
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from None
    # StreamRec adds this directory itself. Do not select the managed tree
    # as a new base when its parent has historical receipts.
    legacy = None
    if target.startswith("/"):
        known = {ref.get("destination") for rec in recordings.values() for ref in _all_receipts(rec)}
        if target.endswith("/StreamRec") and target.rsplit("/", 1)[0] in known:
            raise HTTPException(400, "Select the parent backup folder, not its managed StreamRec subfolder")
        nested = target.rstrip("/") + "/StreamRec"
        if nested in known:
            try:
                nested_result = await _validate_backup_destination(nested, timeout=20)
                if nested_result.get("destination") != nested or not nested_result.get("identity"):
                    raise RuntimeError("Legacy nested backup folder could not be validated")
                legacy = {"destination": nested, "identity": nested_result["identity"]}
            except RuntimeError as exc:
                raise HTTPException(400, "Existing nested backups need their original mounted folder: " + str(exc)) from None
    if _backup_task and not _backup_task.done():
        raise HTTPException(409, "Wait for the running backup to finish")
    if req.auto_sync and not target:
        raise HTTPException(400, "Choose a destination first")
    mirrors=_mirror_targets()
    if req.mirrors is not None:
        if len(req.mirrors)>4:
            raise HTTPException(400,"At most four secondary destinations")
        mirrors=[]
        for value in dict.fromkeys(req.mirrors):
            try:
                other=await _validate_backup_destination(value, timeout=20)
            except RuntimeError as exc:
                raise HTTPException(400,str(exc)) from None
            if other["destination"]!=target:
                mirrors.append({"destination":other["destination"],"identity":other.get("identity"),"kind":other.get("kind")})
    if _backup_task and not _backup_task.done():
        raise HTTPException(409,"Wait for the running backup to finish")
    if not target and mirrors:
        raise HTTPException(400,"Choose a primary destination before adding mirrors")
    auto_cleanup=settings.get("backup_auto_cleanup",False) if req.auto_cleanup is None else req.auto_cleanup
    keep_days=settings.get("backup_keep_local_days",7) if req.keep_local_days is None else req.keep_local_days
    if not 0<=keep_days<=3650:
        raise HTTPException(400,"Keep local days must be 0-3650")
    kind=validated.get("kind") if target else None
    fast_checks = (settings.get("backup_fast_mounted_checks",False) and target==settings.get("backup_destination")) if req.fast_mounted_checks is None else req.fast_mounted_checks
    if fast_checks and (kind!="mounted_folder" or not identity or mirrors or auto_cleanup):
        if req.fast_mounted_checks is True:
            raise HTTPException(400,"Quick checks require a mounted folder with no secondary destinations or automatic cleanup")
        fast_checks=False
    if auto_cleanup and (not req.auto_sync or kind!="direct_cloud" or not _reserve_bytes()):
        raise HTTPException(400,"Automatic cleanup requires automatic sync, a direct cloud destination and a positive disk reserve; mounted folders are not sufficient")
    if auto_cleanup and (not settings.get("backup_auto_cleanup") or target!=settings.get("backup_destination") or identity!=settings.get("backup_destination_identity") or mirrors!=_mirror_targets() or keep_days!=settings.get("backup_keep_local_days",7)) and not req.confirm_cleanup:
        raise HTTPException(400,"Explicit automatic cleanup confirmation required")
    if target.startswith("/"):
        try:
            prior = settings.get("backup_destination_identity") if target == settings.get("backup_destination") else None
            identity = await _enroll_mounted_settings_target(target, identity, prior)
            if legacy:
                prior_legacy = settings.get("backup_legacy_nested_destination") or {}
                prior = prior_legacy.get("identity") if prior_legacy.get("destination") == legacy["destination"] else None
                legacy["identity"] = await _enroll_mounted_settings_target(legacy["destination"], legacy["identity"], prior)
                if _has_persistent_mount(identity) and (
                        not _has_persistent_mount(legacy["identity"])
                        or legacy["identity"]["device"] != identity["device"]
                        or legacy["identity"]["mount_id"] != identity["mount_id"]):
                    raise RuntimeError("Historical backup folder is not on the same vault")
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from None
    if previous_policy != _removal_policy_snapshot() or (_backup_task and not _backup_task.done()):
        raise HTTPException(409, "Backup settings changed during validation; reload and try again")
    previous = {k: settings.get(k) for k in ("backup_destination", "backup_destination_identity", "backup_legacy_nested_destination", "backup_fast_mounted_checks", "backup_auto", "backup_interval_minutes","backup_mirrors","backup_destination_kind","backup_auto_cleanup","backup_keep_local_days")}
    settings.update(backup_destination=target, backup_destination_identity=identity, backup_auto=req.auto_sync, backup_interval_minutes=req.interval_minutes,
                    backup_legacy_nested_destination=legacy,backup_fast_mounted_checks=fast_checks,backup_mirrors=mirrors,backup_destination_kind=kind,backup_auto_cleanup=auto_cleanup,backup_keep_local_days=keep_days)
    if not _save_state_sync():
        settings.update(previous)
        raise HTTPException(500, "Could not save backup settings")
    return await backup_status()


@app.post("/api/backup/sync")
async def backup_sync():
    await _require_persistent_mount_ready()
    if _backup_blocker():
        raise HTTPException(409, "Refresh backup status and resolve the blocked task before syncing.")
    pending = _sync_queue()
    if pending:
        _start_backup("sync", pending)
    return {"ok": True, "queued": len(pending)}


@app.post("/api/backup/check")
async def backup_check():
    await _require_persistent_mount_ready()
    _start_backup("check")
    return {"ok": True}


@app.post("/api/backup/{rec_id}/sync")
async def backup_sync_recording(rec_id: str):
    rec = recordings.get(rec_id)
    if not rec or not _backup_eligible(rec):
        raise HTTPException(409, "Recording is not ready for backup")
    await _require_persistent_mount_ready()
    _start_backup("sync", [rec_id])
    return {"ok": True}


@app.post("/api/backup/{rec_id}/evict")
async def backup_evict(rec_id: str, confirm_mounted_remove: bool = False):
    rec = recordings.get(rec_id)
    if not rec or not _backup_eligible(rec) or not _library_media_path(rec):
        raise HTTPException(409, "No finished local recording to remove")
    if cleanup_protected(rec):
        raise HTTPException(409, "Unpin or unfavorite the recording before removing its local copy")
    if confirm_mounted_remove and not _fast_mounted_backup_enabled():
        raise HTTPException(409, "Mounted removal mode changed; refresh and select recordings again")
    if _fast_mounted_backup_enabled():
        if not confirm_mounted_remove or not _quick_removal_ready(rec):
            raise HTTPException(409, "Confirm cloud sync and choose a current quick-checked local copy; favorites are protected")
        _start_backup("evict", [rec_id], verified_only=True, quick_remove=True)
    else:
        _start_backup("evict", [rec_id])
    return {"ok": True}


@app.post("/api/backup/{rec_id}/restore")
async def backup_restore(rec_id: str):
    rec = recordings.get(rec_id)
    if not rec or not _backup_eligible(rec) or _library_media_path(rec) or not rec.get("backup"):
        raise HTTPException(409, "No backup-only recording to restore")
    _start_backup("restore", [rec_id])
    return {"ok": True}


class EngagementWindow(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    start: float
    end: float
    room_id: str
    likes: int | None = None
    gifts: int | None = None
    comments: int | None = None
    shares: int | None = None
    follows: int | None = None


class EngagementInput(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    windows: list[EngagementWindow] = Field(min_length=1,max_length=60)


def _engagement_room_fresh(rec):
    # A room ID from an old broadcast must not authorize new event data.
    room=rec.get("viewer_room_id")
    if (_viewer_access_refused(rec) or rec.get("signer_refusal") or
            (rec.get("viewer_miss_reasons") or {}).get("room_changed") or
            (rec.get("viewer_miss_reasons") or {}).get("offline") or
            not isinstance(room, str) or not re.fullmatch(r"[1-9][0-9]{0,29}", room) or
            not rec.get("media_started_at")):
        return False
    now=time.time()
    evidence=rec.get("_verified_room_observation")
    if (isinstance(evidence, tuple) and len(evidence)==2 and evidence[0]==room
            and type(evidence[1]) in (int,float)
            and rec["media_started_at"] <= evidence[1] <= now and now-evidence[1]<=90):
        return True
    # Locally submitted snapshots are analytics, not independent admission evidence.
    points=rec.get("viewer_samples",[])
    point=next((p for p in reversed(points) if p.get("source")!="trusted_local_collector"),None)
    if point and point.get("room_id")==room:
        observed=point.get("observed_at",0)
        if rec["media_started_at"] <= observed <= now and now-observed<=90:
            return True
    likes=rec.get("like_samples",[])
    like=next((p for p in reversed(likes) if p.get("field") not in
               ("trusted_local_collector.total_likes","local_signer.total_likes")),None)
    return bool(like and like.get("room_id")==room and
                like["seconds"] >= 0 and
                0<=now-(rec["media_started_at"]+like["seconds"])<=90)


_euler_states = {}


def _persist_engagement_windows(rec, rows, source):
    previous = {key: rec[key] for key in ("engagement_windows", "engagement_source") if key in rec}
    if rows:
        rec["engagement_windows"] = rec.get("engagement_windows", []) + rows
        rec["engagement_source"] = source
    if _save_state_sync(durable=True):
        return True
    # Only a failed SQLite commit requires undoing the staged change.
    for key in ("engagement_windows", "engagement_source"):
        if key in previous:
            rec[key] = previous[key]
        else:
            rec.pop(key, None)
    return False


def _persist_signer_details(rec, rows, details, elapsed):
    """Publish counts and optional replay/gauges in the same SQLite commit.

    A signer measurement never authorizes room admission. Existing imported
    comments are not overwritten; count collection continues at detail caps.
    """
    fields=("engagement_windows","engagement_source","chat_replay",
            "chat_replay_revision","chat_replay_source","like_samples","signer_room_user_samples",
            "signer_event_journal_count","signer_event_journal_revision","signer_event_journal_dropped")
    previous={k:rec[k] for k in fields if k in rec}
    staged=dict(rec)
    if rows:
        staged["engagement_windows"]=rec.get("engagement_windows",[])+rows
        staged["engagement_source"]="local_signer"
    if _chat_replay_source(rec) in (None,"local_signer"):
        old=rec.get("chat_replay",[])
        batch=[{"seconds":d["seconds"],"text":d["text"]} for d in details if "text" in d]
        if batch:
            try:
                staged["chat_replay"]=validate_chat(old+batch,elapsed)
                staged["chat_replay_revision"]=uuid.uuid4().hex
                staged["chat_replay_source"]="local_signer"
            except ValueError:
                # Detail capacity/ordering does not erase valid count windows.
                pass
    old_likes=rec.get("like_samples",[])
    native_times={p["seconds"] for p in old_likes}
    limit=max(0,min(MAX_SAMPLES*2-len(old_likes),
                    MAX_SAMPLES-sum(p.get("field")=="local_signer.total_likes" for p in old_likes)))
    # Gauge observations from the mature interval may precede a native sample.
    # Keep provenance and order, reserve at least half the like-sample budget.
    additions=[]
    for d in details:
        if "total" not in d or not 0<=d["seconds"]<=elapsed or d["seconds"] in native_times or len(additions)>=limit:
            continue
        additions.append({"seconds":d["seconds"],"total":d["total"],
                          "room_id":rec["viewer_room_id"],"field":"local_signer.total_likes"})
        native_times.add(d["seconds"])
    if additions:
        staged["like_samples"]=sorted(old_likes+additions,key=lambda p:p["seconds"])
    # The wire room-user total has not been cross-checked against TikTok's
    # concurrent-viewer UI. Keep it separate from viewers and admission.
    existing=rec.get("signer_room_user_samples",[])
    occupied={int(p["seconds"]//5) for p in existing}
    gauges=[]
    for d in details:
        if ("room_user_total" not in d or not 0<=d["seconds"]<=elapsed
                or len(existing)+len(gauges)>=MAX_SAMPLES//2):
            continue
        slot=int(d["seconds"]//5)
        value=d["room_user_total"]
        if slot in occupied or type(value) is not int or not 0<=value<=10**9:
            continue
        occupied.add(slot)
        gauges.append({"seconds":d["seconds"],"room_user_total":value,
                       "room_id":rec["viewer_room_id"],"source":"local_signer.room_user_total"})
    if gauges:
        staged["signer_room_user_samples"]=sorted(existing+gauges,key=lambda p:p["seconds"])
    journal=[d["journal_event"] for d in details if "journal_event" in d]
    append=None
    if journal:
        count=rec.get("signer_event_journal_count",0)
        previous_revision=rec.get("signer_event_journal_revision")
        remaining=max(0,state_store.MAX_SIGNER_EVENTS-count)
        accepted=journal[:remaining]
        if len(accepted)<len(journal):
            staged["signer_event_journal_dropped"]=rec.get("signer_event_journal_dropped",0)+len(journal)-len(accepted)
        if accepted:
            staged["signer_event_journal_count"]=count+len(accepted)
            staged["signer_event_journal_revision"]=uuid.uuid4().hex
            append=(rec["id"],previous_revision,accepted)
    for key in fields:
        if key in staged:
            rec[key]=staged[key]
    if (_save_state_sync(durable=True,signer_append=append) if append is not None
            else _save_state_sync(durable=True)):
        return True
    for key in fields:
        rec.pop(key,None)
    rec.update(previous)
    return False


def _euler_target(rec):
    if settings.get("signer_enabled") or not settings.get("euler_enabled") or rec.get("status")!="recording" or rec.get("stopping") or not _engagement_room_fresh(rec):
        return False
    if platform_key(rec.get("url") or "")!="tiktok" or not rec.get("last_media_at") or rec["last_media_at"] < rec["media_started_at"] or not 0<=time.time()-rec["last_media_at"]<=60:
        return False
    if rec.get("engagement_windows") and rec.get("engagement_source")!="euler_stream":
        return False
    return any(c.get("recording_id")==rec.get("id") and c.get("url")==rec.get("url") for c in channels.values())


async def _euler_one(rec, key, seen):
    rid=rec["id"]
    room=rec["viewer_room_id"]
    started=rec["media_started_at"]
    handle=euler_events.re.fullmatch(r"/@([A-Za-z0-9_.]{1,64})(?:/live)?/?",urlparse(rec["url"]).path)
    if not handle:
        return
    def current():
        if not _euler_target(rec) or recordings.get(rid) is not rec or rec.get("viewer_room_id")!=room or rec.get("media_started_at")!=started:
            return None
        if euler_events.read_key()!=key:
            return None
        old=rec.get("engagement_windows",[])
        if len(old)>=MAX_ENGAGEMENT_WINDOWS:
            return None
        return min(time.time(),rec["last_media_at"])-started, old[-1]["end"] if old else 0
    def save(rows):
        state=current()
        if state is None:
            return False
        old=rec.get("engagement_windows",[])
        rows=validate_windows(rows,duration=state[0],expected_room=room)
        if len(old)+len(rows)>MAX_ENGAGEMENT_WINDOWS or (old and rows[0]["start"]<old[-1]["end"]):
            raise RuntimeError("Engagement interval limit reached")
        return _persist_engagement_windows(rec, rows, "euler_stream")
    def status(value):
        _euler_states[rid]=value
    try:
        await euler_events.collect(handle.group(1),room,started,key,_effective_proxy(settings.get("proxy","")),current,save,status,seen)
        status("disconnected")
    except asyncio.CancelledError:
        raise
    except Exception:
        # Never log the credential-bearing URI, exception, or raw provider response.
        status("unavailable")
        logger.warning("Euler public engagement connection unavailable")


async def _euler_monitor():
    tasks={}
    retries={}
    seen={}
    try:
        while True:
            _operations.pulse("euler_monitor")
            key=euler_events.read_key() if settings.get("euler_enabled") else None
            for rid,task in list(tasks.items()):
                if task.done():
                    await asyncio.gather(task,return_exceptions=True)
                    tasks.pop(rid,None)
                    retries[rid]=time.monotonic()+300
                elif not key or not _euler_target(recordings.get(rid,{})):
                    task.cancel()
            active={rid for rid,r in recordings.items() if r.get("status")=="recording"}
            for rid in set(retries)|set(seen)|set(_euler_states):
                if rid not in active and rid not in tasks:
                    retries.pop(rid,None);seen.pop(rid,None);_euler_states.pop(rid,None)
            if key:
                for rid,rec in list(recordings.items()):
                    if len(tasks)>=2:
                        break
                    if rid not in tasks and time.monotonic()>=retries.get(rid,0) and _euler_target(rec):
                        tasks[rid]=asyncio.create_task(_euler_one(rec,key,seen.setdefault(rid,{})))
            await asyncio.sleep(5)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(),return_exceptions=True)


_signer_states = {}
_signer_last_accepted = {}
_signer_health = None
_signer_slots = None
_signer_attempted = set()
_SIGNER_SLOT_LIMIT = 1
_SIGNER_POLL_SECONDS = 5


async def _signer_health_monitor():
    # This independent, fixed local GET never launches an engagement request.
    # Keep dashboard requests read-only and do not gate recording on readiness.
    global _signer_health
    try:
        while True:
            _operations.pulse("signer_health")
            if HARDENED and local_signer_events.read_key():
                state = await local_signer_events.probe_readiness()
                _signer_health = (state, time.time(), time.monotonic())
            else:
                _signer_health = None
            await asyncio.sleep(15)
    finally:
        _signer_health = None


def _signer_readiness(configured):
    health = _signer_health
    if not configured:
        readiness, checked_at = "not_configured", None
    elif health is None:
        readiness, checked_at = "not_checked", None
    else:
        readiness, checked_at, checked_mono = health
        if not 0 <= time.monotonic()-checked_mono <= 35:
            readiness = "stale"
    return readiness, checked_at


def _signer_diagnostics(configured):
    readiness, checked_at = _signer_readiness(configured)
    # These are recorder scheduling slots, not measured provider capacity.
    slots = _signer_slots
    enabled = settings.get("signer_enabled") is True
    waiting = None
    if slots is not None and configured and enabled and _signer_block is None:
        waiting = sum(rid not in _signer_attempted and _signer_target(rec)
                      for rid, rec in recordings.items())
    return {"readiness": readiness, "checked_at": checked_at,
            "reachable": True if readiness in ("startup_ready", "not_ready", "unexpected_response") else None,
            "scheduler": {"limit": _SIGNER_SLOT_LIMIT,
                          "occupied": len(slots) if slots is not None else None,
                          "eligible_waiting": waiting}}


def _signer_target(rec):
    if not HARDENED or _state_load_failed or _signer_block is not None or settings.get("signer_enabled") is not True or rec.get("status")!="recording" or rec.get("stopping") or not _engagement_room_fresh(rec):
        return False
    if platform_key(rec.get("url") or "")!="tiktok" or not rec.get("last_media_at") or rec["last_media_at"] < rec["media_started_at"] or not 0<=time.time()-rec["last_media_at"]<=60:
        return False
    windows = rec.get("engagement_windows", [])
    if len(windows)>=MAX_ENGAGEMENT_WINDOWS or (windows and rec.get("engagement_source")!="local_signer"):
        return False
    return any(c.get("recording_id")==rec.get("id") and c.get("url")==rec.get("url") for c in channels.values())


async def _signer_one(rec,key,seen):
    global _signer_block
    rid,room,started=rec["id"],rec["viewer_room_id"],rec["media_started_at"]
    handle=euler_events.re.fullmatch(r"/@([A-Za-z0-9_.]{1,64})(?:/live)?/?",urlparse(rec["url"]).path)
    if not handle:
        return
    def current():
        if not _signer_target(rec) or recordings.get(rid) is not rec or rec.get("viewer_room_id")!=room or rec.get("media_started_at")!=started:
            return None
        if local_signer_events.read_key()!=key:
            return None
        old=rec.get("engagement_windows",[])
        if len(old)>=MAX_ENGAGEMENT_WINDOWS:
            return None
        return min(time.time(),rec["last_media_at"])-started,old[-1]["end"] if old else 0
    def save(rows):
        state=current()
        if state is None:
            return False
        old=rec.get("engagement_windows",[])
        rows=validate_windows(rows,duration=state[0],expected_room=room)
        if len(old)+len(rows)>MAX_ENGAGEMENT_WINDOWS or (old and rows[0]["start"]<old[-1]["end"]):
            raise RuntimeError("Engagement interval limit reached")
        return _persist_engagement_windows(rec, rows, "local_signer")
    def save_details(rows,details):
        state=current()
        if state is None:
            return False
        old=rec.get("engagement_windows",[])
        rows=validate_windows(rows,duration=state[0],expected_room=room)
        if len(old)+len(rows)>MAX_ENGAGEMENT_WINDOWS or (old and rows and rows[0]["start"]<old[-1]["end"]):
            raise RuntimeError("Engagement interval limit reached")
        return _persist_signer_details(rec,rows,details,state[0])
    def status(value):
        _signer_states[rid]=value
    def accepted(observed_at):
        # Runtime observation only, not a guarantee of persistence or coverage.
        _signer_last_accepted[rid] = observed_at
    try:
        if current() is None:
            status("stopped")
            return
        detail_options=({"save_details":save_details} if os.environ.get("STREAMREC_SIGNER_DETAILS")=="1" else {})
        await local_signer_events.collect(handle.group(1),room,started,key,current,save,status,seen,accepted=accepted,**detail_options)
        status("stopped" if current() is None else "disconnected")
    except asyncio.CancelledError:
        status("stopped")
        raise
    except local_signer_events.BrokerRefusal as exc:
        refusal = "broker_rate_limited" if exc.status_code == 429 else "broker_refused"
        # A local refusal may be authentication, capacity or upstream policy.
        # Stop all new local broker requests, even if the room has changed.
        _signer_block = refusal
        if recordings.get(rid) is rec:
            rec["signer_refusal"] = refusal
        if not _save_state_sync(durable=True):
            logger.warning("Local broker admission blocked in memory; durable state save failed")
        status(refusal)
        logger.warning("Local signer broker refused engagement request")
    except Exception:
        status("unavailable")
        logger.warning("Local signer engagement connection unavailable")


async def _local_signer_monitor():
    # One concurrent guest connection. A completed/failed attempt is not
    # automatically repeated for the same recording. An explicit local broker
    # refusal blocks all subsequent attempts, including new recordings/toggles.
    global _signer_slots, _signer_attempted
    tasks={}
    attempted=set()
    _signer_slots=tasks
    _signer_attempted=attempted
    seen={}
    try:
        while True:
            _operations.pulse("signer_monitor")
            key=local_signer_events.read_key() if HARDENED and settings.get("signer_enabled") is True and _signer_block is None else None
            for rid,task in list(tasks.items()):
                if task.done():
                    await asyncio.gather(task,return_exceptions=True)
                    tasks.pop(rid,None)
                elif not key or not _signer_target(recordings.get(rid,{})):
                    _signer_states[rid] = "stopped"
                    task.cancel()
            active={rid for rid,r in recordings.items() if r.get("status")=="recording"}
            for rid in set(attempted)|set(seen)|set(_signer_states)|set(_signer_last_accepted):
                if rid not in active and rid not in tasks:
                    attempted.discard(rid);seen.pop(rid,None);_signer_states.pop(rid,None);_signer_last_accepted.pop(rid,None)
            if not settings.get("signer_enabled") and not tasks:
                attempted.clear()
                _signer_states.clear()
            if key and len(tasks)<_SIGNER_SLOT_LIMIT and _signer_readiness(True)[0] == "startup_ready":
                for rid,rec in list(recordings.items()):
                    if rid not in attempted and _signer_target(rec):
                        attempted.add(rid)
                        tasks[rid]=asyncio.create_task(_signer_one(rec,key,seen.setdefault(rid,{})))
                        break
            await asyncio.sleep(_SIGNER_POLL_SECONDS)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(),return_exceptions=True)
        _signer_slots=None
        _signer_attempted=set()
        _signer_last_accepted.clear()


def _signer_recording_status(rec):
    if rec.get("signer_refusal") in _SIGNER_REFUSALS:
        return rec["signer_refusal"]
    if rec.get("status") != "recording" or rec.get("stopping"):
        return "not_recording"
    if _viewer_access_refused(rec):
        return "room_access_refused"
    if (rec.get("viewer_miss_reasons") or {}).get("room_changed"):
        return "room_changed"
    if (rec.get("viewer_miss_reasons") or {}).get("offline"):
        return "room_offline"
    state = _signer_states.get(rec.get("id"))
    if state in ("connecting", "waiting_for_room_events", "receiving"):
        # Status is a snapshot; do not present an old receiving state once
        # media or room eligibility has been lost, even before the monitor tick.
        if not _signer_target(rec) or not local_signer_events.read_key():
            return "stopped"
    if state is None and _signer_slots is not None:
        if rec.get("id") not in _signer_attempted and _signer_target(rec):
            configured = bool(local_signer_events.read_key())
            if configured and len(_signer_slots)>=_SIGNER_SLOT_LIMIT:
                return "waiting_capacity"
            if configured and _signer_readiness(configured)[0] != "startup_ready":
                return "waiting_broker"
    return state


@app.get("/api/engagement/signer/status")
async def signer_status():
    configured = bool(local_signer_events.read_key()) if HARDENED else False
    states = {rid: state for rid, rec in recordings.items()
              if rec.get("status") == "recording" and platform_key(rec.get("url") or "") == "tiktok"
              and (state := _signer_recording_status(rec)) is not None}
    return {"configured":configured, "enabled":settings.get("signer_enabled") is True,
            "states":states, "blocked":_signer_block,
            "last_accepted_at": {rid: _signer_last_accepted.get(rid) for rid in states},
            **_signer_diagnostics(configured)}


@app.get("/api/engagement/euler/status")
async def euler_status():
    return {"configured":bool(euler_events.read_key()),"enabled":bool(settings.get("euler_enabled")),"states":dict(_euler_states)}


def _local_collector_allowed():
    return (settings.get("engagement_input") is True and not _maintenance_enabled()
            and _metadata_owner_current() and _signer_block is None
            and not settings.get("signer_enabled") and not settings.get("euler_enabled"))


def _local_collector_target(rec_id):
    # Preserve the collector's existing ineligible (409) contract while
    # applying the new ownership fence to the same admission decision.
    if _maintenance_enabled() or not _metadata_owner_current():
        raise HTTPException(409,"Local collector is not eligible")
    if settings.get("engagement_input") is not True:
        raise HTTPException(403,"Local engagement input is disabled")
    if not _local_collector_allowed():
        raise HTTPException(409,"Local collector is not eligible")
    rec=recordings.get(rec_id)
    if not rec or platform_key(rec.get("url") or "")!="tiktok":
        raise HTTPException(404,"TikTok recording not found")
    if (rec.get("status")!="recording" or rec.get("stopping") or not _engagement_room_fresh(rec)
            or rec.get("engagement_source") in ("euler_stream","local_signer")
            or not any(c.get("recording_id")==rec_id and c.get("url")==rec.get("url") for c in channels.values())):
        raise HTTPException(409,"Recording must be active with an independently verified room and eligible local source")
    now=time.time()
    last_media=rec.get("last_media_at")
    if not last_media or not 0<=now-last_media<=60 or last_media<=rec["media_started_at"]:
        raise HTTPException(409,"Recording media is stalled")
    return rec,min(now,last_media)-rec["media_started_at"]


async def engagement_targets():
    """Only authenticated, opted-in local collectors may discover active rooms."""
    if not settings.get("engagement_input"):
        raise HTTPException(403,"Local engagement input is disabled")
    if not _local_collector_allowed():
        return {"targets":[]}
    targets=[]
    for rid in recordings:
        try:
            r,_=_local_collector_target(rid)
        except HTTPException:
            continue
        targets.append({"recording_id":rid,"room_id":r["viewer_room_id"],"media_started_at":r["media_started_at"],
                        "last_end":r["engagement_windows"][-1]["end"] if r.get("engagement_windows") else 0})
    return {"targets":targets}


@app.get("/api/engagement/targets")
async def engagement_targets_http(request: Request):
    _require_maintenance_auth(request)
    return await engagement_targets()


async def _local_collector_json(request, model):
    if request.headers.get("content-type","").split(";")[0].lower()!="application/json":
        raise HTTPException(415,"JSON required")
    body=await _bounded_request_body(request,64*1024,"Local collector batch exceeds 64 KiB")
    try:
        return model.model_validate_json(bytes(body))
    except (ValueError,TypeError,RecursionError):
        raise HTTPException(400,"Invalid local collector batch") from None


@app.post("/api/recordings/{rec_id}/engagement")
async def ingest_engagement_http(rec_id: str, request: Request):
    _require_maintenance_auth(request)
    rec,_=_local_collector_target(rec_id)
    req=await _local_collector_json(request,EngagementInput)
    _require_maintenance_auth(request)
    current,_=_local_collector_target(rec_id)
    if current is not rec:
        raise HTTPException(409,"Recording changed")
    return await ingest_engagement(rec_id,req)


async def ingest_engagement(rec_id: str, req: EngagementInput):
    rec,elapsed=_local_collector_target(rec_id)
    old=rec.get("engagement_windows",[])
    try:
        rows=validate_windows([v.model_dump() for v in req.windows],duration=elapsed,expected_room=rec["viewer_room_id"])
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from None
    existing={(r["start"],r["end"]):r for r in old}
    pending=[]
    for row in rows:
        prev=existing.get((row["start"],row["end"]))
        if prev is not None:
            if prev!=row: raise HTTPException(409,"Conflicting engagement interval")
            continue
        if (old and row["start"]<old[-1]["end"]) or row["end"]<elapsed-120:
            raise HTTPException(409,"Overlapping or stale engagement interval")
        pending.append(row)
    if len(old)+len(pending)>MAX_ENGAGEMENT_WINDOWS:
        raise HTTPException(409,"Engagement recording limit reached")
    if not _persist_engagement_windows(rec, pending, "trusted_local_collector"):
        raise HTTPException(507,"Could not persist engagement; retry the identical batch")
    return {"accepted":len(pending),"duplicates":len(rows)-len(pending)}


# Leave at least half of each native sample budget available to platform probes.
LOCAL_AUDIENCE_MAX_SAMPLES=MAX_SAMPLES//2
LOCAL_AUDIENCE_MIN_INTERVAL=5


class AudienceObservation(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    seconds: float = Field(ge=0, allow_inf_nan=False)
    viewers: int | None = Field(default=None,ge=0,le=10**12)
    total_likes: int | None = Field(default=None,ge=0,le=10**12)


class AudienceInput(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    confirm: bool
    room_id: str = Field(pattern=r"^[1-9][0-9]{0,29}$")
    observations: list[AudienceObservation] = Field(min_length=1,max_length=60)


@app.post("/api/recordings/{rec_id}/audience-observations")
async def ingest_audience(rec_id: str, request: Request):
    """Accept separately authorized gauges; never use them to authorize a room."""
    _require_maintenance_auth(request)
    rec,_=_local_collector_target(rec_id)
    req=await _local_collector_json(request,AudienceInput)
    _require_maintenance_auth(request)
    current,elapsed=_local_collector_target(rec_id)
    if current is not rec:
        raise HTTPException(409,"Recording changed")
    if req.confirm is not True:
        raise HTTPException(400,"Explicit authorization required")
    if req.room_id!=rec["viewer_room_id"]:
        raise HTTPException(409,"Audience room changed")
    staged=dict(rec)
    keys=("viewer_samples","like_samples")
    source_tags={"viewer_samples":("source","trusted_local_collector"),
                 "like_samples":("field","trusted_local_collector.total_likes")}
    by_time,local_count,local_last={},{},{}
    for k in keys:
        staged[k]=list(rec.get(k,[]))
        by_time[k]={p["seconds"]:p for p in staged[k]}
        tag,tag_value=source_tags[k]
        local=[p["seconds"] for p in staged[k] if p.get(tag)==tag_value]
        local_count[k]=len(local)
        local_last[k]=local[-1] if local else None
    accepted=duplicates=0
    previous_seconds=-1
    for item in req.observations:
        seconds=round(item.seconds,1)
        if (abs(seconds-item.seconds)>1e-6 or seconds<=previous_seconds
                or (item.viewers is None and item.total_likes is None)):
            raise HTTPException(400,"Audience observations must be ordered, measured, and use 0.1 second precision")
        if seconds>elapsed or seconds<elapsed-120:
            raise HTTPException(409,"Audience observation is outside the active media window")
        previous_seconds=seconds
        observed_at=rec["media_started_at"]+seconds
        # Only exact idempotent duplicates from this source are accepted.
        for key,value,metric,tag,tag_value in (
                ("viewer_samples",item.viewers,"viewers","source","trusted_local_collector"),
                ("like_samples",item.total_likes,"total","field","trusted_local_collector.total_likes")):
            if value is None:
                continue
            points=staged[key]
            match=by_time[key].get(seconds)
            if match is not None:
                if match.get(metric)!=value or match.get("room_id")!=req.room_id or match.get(tag)!=tag_value:
                    raise HTTPException(409,"Conflicting audience observation")
                duplicates+=1
                continue
            if points and seconds<=points[-1]["seconds"]:
                raise HTTPException(409,"Audience observation is out of order")
            if local_count[key]>=LOCAL_AUDIENCE_MAX_SAMPLES:
                raise HTTPException(409,"Local audience sample budget reached")
            if local_last[key] is not None and seconds-local_last[key]<LOCAL_AUDIENCE_MIN_INTERVAL-1e-6:
                raise HTTPException(409,"Local audience observations must be at least five seconds apart per metric")
            if key=="viewer_samples":
                ok=add_viewer_sample(staged,value,observed_at,source=tag_value,room_id=req.room_id)
            else:
                ok=add_like_sample(staged,value,observed_at,req.room_id,field=tag_value)
            if not ok:
                raise HTTPException(409,"Audience recording limit reached")
            local_count[key]+=1
            local_last[key]=seconds
            by_time[key][seconds]=points[-1]
            accepted+=1
    if accepted:
        original={k:rec[k] for k in keys if k in rec}
        rec.update({k:staged[k] for k in keys})
        if not _save_state_sync(durable=True):
            for k in keys:
                if k in original:
                    rec[k]=original[k]
                else:
                    rec.pop(k,None)
            raise HTTPException(507,"Could not persist audience observations")
    return {"accepted":accepted,"duplicates":duplicates}


@app.get("/api/recordings/{rec_id}/analytics-page")
async def recording_analytics_page(rec_id: str, request: Request, kind: str="engagement",
                                   offset: int=0, limit: int=200, snapshot: str|None=None):
    """Authenticated local-only reads; no upstream call or vendor credit."""
    _require_maintenance_auth(request)
    rec=recordings.get(rec_id)
    if not rec:
        raise HTTPException(404,"Recording not found")
    if kind=="events":
        if not 0<=offset or not 1<=limit<=500:
            raise HTTPException(400,"Invalid analytics page")
        revision=rec.get("signer_event_journal_revision")
        count=rec.get("signer_event_journal_count",0)
        dropped=rec.get("signer_event_journal_dropped",0)
        digest=hashlib.sha256(json.dumps([rec_id,kind,revision,count,dropped],
                                       separators=(",",":")).encode()).hexdigest()
        if snapshot is not None and snapshot!=digest:
            raise HTTPException(409,"Analytics changed; request a fresh snapshot")
        try:
            rows=state_store.signer_event_page(STATE_FILE,rec_id,rec.get("viewer_room_id"),
                    rec.get("media_started_at"),revision,count,offset,limit)
        except ValueError:
            raise HTTPException(409,"Analytics journal snapshot unavailable")
        except (OSError,sqlite3.Error):
            raise HTTPException(503,"Analytics journal unavailable")
        end=min(count,offset+limit)
        return JSONResponse({"kind":kind,"rows":rows,"total":count,"snapshot":digest,
             "next_offset":end if end<count else None,"source":"local_signer",
             "dropped_at_capacity":dropped,"coverage":"accepted_mature_events_only"},
             headers={"Cache-Control":"private, no-store"})
    fields={"engagement":"engagement_windows","viewers":"viewer_samples",
            "likes":"like_samples","comments":"chat_replay",
            "room-user-total":"signer_room_user_samples"}
    if kind not in fields or not 0<=offset or not 1<=limit<=500:
        raise HTTPException(400,"Invalid analytics page")
    rows=rec.get(fields[kind],[])
    # A snapshot token prevents silently skipping/duplicating rows when
    # another collector, import or deletion changes the list between pages.
    source=(_chat_replay_source(rec) if kind=="comments" else
            rec.get("engagement_source") if kind=="engagement" else
            "local_signer.room_user_total" if kind=="room-user-total" else None)
    digest=hashlib.sha256(json.dumps([rec_id,kind,source,rows],sort_keys=True,ensure_ascii=True,
                                   separators=(",",":")).encode()).hexdigest()
    if snapshot is not None and snapshot!=digest:
        raise HTTPException(409,"Analytics changed; request a fresh snapshot")
    end=min(len(rows),offset+limit)
    return JSONResponse({"kind":kind,"rows":rows[offset:end],"total":len(rows),
                         "snapshot":digest,"next_offset":end if end<len(rows) else None,
                         "source":source,
                         **({"measurement_semantics":"unverified_room_user_wire_total"}
                            if kind=="room-user-total" else {})},headers={"Cache-Control":"private, no-store"})


@app.get("/api/recordings/{rec_id}/room-user-validation")
async def room_user_validation(rec_id: str, request: Request):
    """Offline comparison only. Never modifies admission or promotes gauges."""
    _require_maintenance_auth(request)
    rec=recordings.get(rec_id)
    if not rec:
        raise HTTPException(404,"Recording not found")
    result=compare_room_user_totals(rec.get("viewer_samples",[]),
                                   rec.get("signer_room_user_samples",[]))
    return JSONResponse(result,headers={"Cache-Control":"private, no-store"})


@app.get("/api/recordings/{rec_id}/viewers")
async def recording_viewers(rec_id: str):
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Recording not found")
    samples = rec.get("viewer_samples", [])
    elapsed = rec.get("clip_duration_seconds")
    if elapsed is None:
        elapsed = max(0, (rec.get("last_media_at") or rec.get("ended_at") or time.time()) - (rec.get("media_started_at") or rec.get("started_at") or rec.get("created_at") or time.time()))
    duration = media_duration(rec.get("duration_seconds"))
    if not elapsed and duration is not None:
        elapsed = duration
    finalizing = _recording_finalizing(rec_id, rec)
    available_path = _library_media_path(rec)
    playable = bool(available_path and not finalizing and rec.get("status") not in ("recording", "starting"))
    backup_playback_mode, backup_playback_reason = _backup_playback_policy(rec) if not finalizing else (None, None)
    backup_playback = backup_playback_mode is not None
    suffix = available_path.suffix if playable else Path(rec.get("filename") or "").suffix
    raw_flv = (playable or backup_playback) and suffix.lower() == ".flv"
    return {"samples": samples, "summary": viewer_summary(samples),
            "sample_spacing": viewer_coverage(samples, rec.get("viewer_target_interval_seconds", SAMPLE_INTERVAL)), "interval_seconds": rec.get("viewer_target_interval_seconds", SAMPLE_INTERVAL),
            "viewer_probe_policy":{"adaptive_used":rec.get("viewer_adaptive_sampling") is True,
                "current_interval_seconds":_viewer_probe_interval(rec) if rec.get("status")=="recording" and not _viewer_access_refused(rec) else None,
                "room_user_semantics":"unverified",
                "room_user_samples":len(rec.get("signer_room_user_samples",[]))},
            "timing": "approximate", "status": "finalizing" if finalizing else rec.get("status"),
            "elapsed_seconds": elapsed, "media_duration_seconds": duration, "media_metadata": rec.get("media_metadata"),
            "viewer_attempts": rec.get("viewer_attempts"), "viewer_misses": rec.get("viewer_misses"),
            "viewer_miss_reasons": rec.get("viewer_miss_reasons", {}),
            "viewer_refusal": _public_viewer_refusal(rec),
            "likes": like_analytics(rec.get("like_samples", []), rec.get("viewer_target_interval_seconds", SAMPLE_INTERVAL)) if platform_key(rec.get("url") or "") == "tiktok" else None,
            "engagement": {"windows":rec.get("engagement_windows", []), "summary":summarize_engagement(rec.get("engagement_windows", [])), "source":rec.get("engagement_source","trusted_local_collector"), "input_enabled":bool(settings.get("engagement_input")), "euler_enabled":bool(settings.get("euler_enabled")), "euler_configured":bool(euler_events.read_key()), "euler_status":_euler_states.get(rec_id), "signer_enabled":settings.get("signer_enabled") is True, "signer_configured":bool(local_signer_events.read_key()) if HARDENED else False, "signer_status":_signer_recording_status(rec), "signer_blocked":_signer_block, "signer_last_accepted_at":_signer_last_accepted.get(rec_id), "signer_diagnostics":_signer_diagnostics(bool(local_signer_events.read_key()) if HARDENED else False)} if platform_key(rec.get("url") or "")=="tiktok" else None,
            "filename": rec.get("filename"), "playable": (playable or backup_playback) and not raw_flv, "backup_playback": backup_playback,
            "backup_playback_mode": backup_playback_mode, "backup_playback_blocked_reason": backup_playback_reason,
            "raw_flv": raw_flv, "capture_interruption": "storage" if rec.get("storage_stop") else rec.get("capture_interruption"),
            "backup": rec.get("backup"), "local_available": bool(available_path),
            "playback_position": rec.get("playback_position", 0), "last_played_at": rec.get("last_played_at"),
            "playback_revision": rec.get("playback_revision", 0),
            "tags": rec.get("tags", []), "collections": rec.get("collections", []),
            "highlights": suggest_highlights(rec) if not finalizing and rec.get("status") in FINISHED else [],
            "can_clip": playable and duration is not None and rec_id not in _backup_busy,
            "transcript_count":len(rec.get("transcript",[])), "transcript_status":rec.get("transcript_status"),
            "transcript_source":rec.get("transcript_source"),
            "chat_replay_count":len(rec.get("chat_replay", [])),
            "chat_replay_revision":rec.get("chat_replay_revision"),
            "chat_replay_source":_chat_replay_source(rec)}


@app.get("/api/recordings/{rec_id}/log")
async def get_log(rec_id: str):
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    return {"log": rec.get("log", [])}


@app.get("/api/download/{rec_id}")
async def download_recording(rec_id: str, request: Request):
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    _require_local_path_reviewed(rec)
    fp = rec.get("filepath")
    try:
        path = _media_path(fp) if HARDENED else Path(fp)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Not a regular media file")
    except (ValueError, OSError, TypeError):
        raise HTTPException(404, "File not found") from None
    return _local_media_response(path, info, request, filename=rec.get("filename") or f"{rec_id}.mp4",
                                 stable=rec.get("status") in FINISHED, download=True, require_current=_local_delivery_guard(rec))


@app.delete("/api/recordings/{rec_id}")
async def delete_recording(rec_id: str):
    if not _metadata_owner_current():
        raise HTTPException(503, "Metadata ownership requires reconciliation")
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    if "capture_recovery_review" in rec or "capture_stage_review" in rec:
        raise HTTPException(409, "Capture requires manual review; the recording index is protected")
    if rec_id in _backup_busy or _unmanaged_removal_protected(rec) or settings.get("backup_destination"):
        raise HTTPException(409, "Use verified local removal in Backup; the recording index is protected")
    if rec.get("status") in ("starting", "recording") or _recording_finalizing(rec_id, rec):
        raise HTTPException(409, "Stop recording and wait for finalization before deleting")
    try:
        _remove_unmanaged_media(rec)
    except RuntimeError:
        raise HTTPException(409, "Recording ownership changed; reconciliation required") from None
    except (OSError, ValueError, TypeError,sqlite3.Error):
        raise HTTPException(500, "Could not delete recording file") from None
    return {"ok": True}


@app.post("/api/recordings/{rec_id}/archive")
async def archive_recording(rec_id: str):
    if not _metadata_owner_current():
        raise HTTPException(503, "Metadata ownership requires reconciliation")
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    if _private_capture_indexed(rec):
        raise HTTPException(409, "Publish staged capture in Operations first")
    if rec_id in _backup_busy or _unmanaged_removal_protected(rec) or _recording_finalizing(rec_id, rec):
        raise HTTPException(409, "Backup-managed recordings cannot be moved; use Backup instead")
    if rec.get("status") not in ("completed", "error"):
        raise HTTPException(400, "Only completed recordings can be archived")
    fp = rec.get("filepath")
    if HARDENED and fp:
        try:
            fp = str(_media_path(fp))
        except (ValueError, OSError, TypeError):
            raise HTTPException(404, "File not found")
    if fp and Path(fp).exists():
        try:
            dest = ARCHIVE_DIR / Path(fp).name
            if HARDENED:
                _media_path(str(dest))
                if dest.exists():
                    raise FileExistsError("Destination already exists")
            shutil.move(fp, str(dest))
            rec["filepath"] = str(dest)
            rec["filename"] = dest.name
        except Exception as e:
            raise HTTPException(500, f"Failed to archive: {e}")
    rec["status"] = "archived"
    _save_state()
    return {"ok": True}


@app.post("/api/recordings/{rec_id}/restore")
async def restore_recording(rec_id: str):
    if not _metadata_owner_current():
        raise HTTPException(503, "Metadata ownership requires reconciliation")
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    if _private_capture_indexed(rec):
        raise HTTPException(409, "Publish staged capture in Operations first")
    if rec_id in _backup_busy or _unmanaged_removal_protected(rec) or _recording_finalizing(rec_id, rec):
        raise HTTPException(409, "Backup-managed recordings cannot be moved; use Backup instead")
    if rec.get("status") != "archived":
        raise HTTPException(400, "Only archived recordings can be restored")
    fp = rec.get("filepath")
    if HARDENED and fp:
        try:
            fp = str(_media_path(fp))
        except (ValueError, OSError, TypeError):
            raise HTTPException(404, "File not found")
    if fp and Path(fp).exists():
        try:
            ch_id = rec.get("channel_id")
            ch = channels.get(ch_id, {}) if ch_id else {}
            plat = (ch.get("platform") or rec.get("platform") or "Unknown").lower()
            safe_plat = re.sub(r'[^\w\-]', '_', plat)
            user = ch.get("display_name") or ch.get("username") or "unknown"
            safe_user = re.sub(r'[^\w\-]', '_', user)
            rec_dir = RECORDINGS_DIR / safe_plat / safe_user
            rec_dir.mkdir(parents=True, exist_ok=True)
            dest = rec_dir / Path(fp).name
            if HARDENED:
                _media_path(str(dest))
                if dest.exists():
                    raise FileExistsError("Destination already exists")
            shutil.move(fp, str(dest))
            rec["filepath"] = str(dest)
            rec["filename"] = dest.name
        except Exception as e:
            raise HTTPException(500, f"Failed to restore: {e}")
    rec["status"] = "completed"
    _save_state()
    return {"ok": True}


@app.get("/api/preview/{rec_id}")
async def preview_recording(rec_id: str, request: Request):
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    _require_local_path_reviewed(rec)
    if _recording_finalizing(rec_id, rec):
        raise HTTPException(409, "Recording is still being finalized")
    fp = rec.get("filepath")
    if HARDENED and fp:
        try:
            fp = str(_media_path(fp))
        except (ValueError, OSError, TypeError):
            raise HTTPException(404, "File not found")
    if not fp or not Path(fp).exists():
        mode, reason = _backup_playback_policy(rec)
        if mode:
            return await _backup_preview(rec, request)
        if reason:
            raise HTTPException(409, reason)
        raise HTTPException(404, "File not found")
    file_path = Path(fp)
    try:
        info = file_path.stat()
    except OSError:
        raise HTTPException(404, "File not found")
    if not stat.S_ISREG(info.st_mode):
        raise HTTPException(404, "File not found")
    file_size = info.st_size
    suffix    = file_path.suffix.lower()
    content_type = (
        "video/mp4"        if suffix == ".mp4" else
        "video/x-matroska" if suffix == ".mkv" else
        "audio/mpeg" if suffix == ".mp3" else
        "audio/mp4" if suffix == ".m4a" else
        "video/webm" if suffix == ".webm" else
        "video/x-flv" if suffix == ".flv" else
        "video/mp2t"
    )

    return _local_media_response(file_path, info, request, media_type=content_type,
                                 stable=rec.get("status") in FINISHED, require_current=_local_delivery_guard(rec))


class RecordingLabelsRequest(BaseModel):
    tags: list[str]
    collections: list[str]


class PlaybackPositionRequest(BaseModel):
    seconds: float
    expected_revision: int | None = Field(default=None, strict=True, ge=0, le=2**53-1)


@app.put("/api/recordings/{rec_id}/labels")
async def recording_labels(rec_id: str, req: RecordingLabelsRequest):
    rec = recordings.get(rec_id)
    if not rec or not _library_has_media_or_backup(rec):
        raise HTTPException(404, "Recording not found")
    try:
        tags, collections = normalize_labels(req.tags), normalize_labels(req.collections)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if rec_id in _backup_busy or _recording_finalizing(rec_id, rec) or rec.get("status") not in FINISHED:
        raise HTTPException(409, "Wait for the recording or backup job to finish")
    old = {k: rec.get(k) for k in ("tags", "collections")}
    rec.update(tags=tags, collections=collections)
    if not _save_state_sync(durable=True):
        for k,v in old.items():
            if v is None: rec.pop(k, None)
            else: rec[k] = v
        raise HTTPException(507, "Could not save labels")
    return {"tags":tags, "collections":collections, "backup_status":_backup_record_status(rec)}


_PLAYBACK_BATCH_LIMIT = 16
_playback_batch = []
_playback_batch_handle = None
_PLAYBACK_KEYS = ("playback_position", "last_played_at", "playback_revision")


def _stage_playback(rec_id, rec, req):
    if (not rec or recordings.get(rec_id) is not rec or rec.get("status") not in FINISHED
            or not _library_has_media_or_backup(rec)):
        raise HTTPException(404, "Recording not found")
    seconds=req.seconds
    duration=media_duration(rec.get("duration_seconds"))
    if not math.isfinite(seconds) or not 0<=seconds<=100*365*86400 or (duration is not None and seconds>duration+1):
        raise HTTPException(400, "Invalid playback position")
    # Staging and committing a batch have no suspension point. Legacy callers
    # also invalidate outstanding conditional writes.
    revision=rec.get("playback_revision",0)
    if type(revision) is not int or not 0<=revision<2**53-1:
        raise HTTPException(507, "Invalid or exhausted playback revision")
    if req.expected_revision is not None and req.expected_revision!=revision:
        raise HTTPException(409, "Playback position changed; reopen the player before saving again")
    old={k:rec[k] for k in _PLAYBACK_KEYS if k in rec}
    rec.update(playback_position=round(min(seconds,duration) if duration is not None else seconds,2),
               last_played_at=time.time(),playback_revision=revision+1)
    return old, {"seconds":rec["playback_position"],"last_played_at":rec["last_played_at"],"playback_revision":rec["playback_revision"]}


def _flush_playback_batch():
    """One durable snapshot for a bounded set of already queued requests."""
    global _playback_batch_handle
    if _playback_batch_handle is not None:
        _playback_batch_handle.cancel()
        _playback_batch_handle = None
    pending = _playback_batch[:]
    _playback_batch.clear()
    staged, replies = [], []
    for rec_id, rec, req, future in pending:
        if future.cancelled():
            continue
        try:
            old, result = _stage_playback(rec_id, rec, req)
            staged.append((rec, old))
        except HTTPException as exc:
            result = exc
        except Exception:
            logger.exception("Could not stage playback position")
            result = HTTPException(507, "Could not save playback position")
        replies.append((future, result))
    committed = not staged
    if staged:
        try:
            committed = _save_state_sync(durable=True)
        except Exception:
            logger.exception("Could not commit playback batch")
        if not committed:
            # Undo in reverse order, including multiple writes to one record.
            # A failed tentative revision must not produce a conflict response.
            for rec, old in reversed(staged):
                for key in _PLAYBACK_KEYS:
                    if key in old:
                        rec[key] = old[key]
                    else:
                        rec.pop(key, None)
    for future, result in replies:
        if future.done():
            continue
        if not committed and (not isinstance(result, HTTPException) or result.status_code == 409):
            result = HTTPException(507, "Could not save playback position")
        if isinstance(result, HTTPException):
            future.set_exception(result)
        else:
            future.set_result(result)


@app.put("/api/recordings/{rec_id}/playback")
async def recording_playback(rec_id: str, req: PlaybackPositionRequest):
    global _playback_batch_handle
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    _playback_batch.append((rec_id, recordings.get(rec_id), req, future))
    # Only coalesce requests already runnable on this loop, with no timer or
    # background persistence. A full batch flushes immediately.
    if len(_playback_batch) >= _PLAYBACK_BATCH_LIMIT:
        _flush_playback_batch()
    elif _playback_batch_handle is None:
        _playback_batch_handle = loop.call_soon(_flush_playback_batch)
    return await future


_thumbnail_cache = ThumbnailCache()


@app.get("/api/recordings/{rec_id}/thumbnail")
async def recording_thumbnail(rec_id: str, at: int = 0):
    if type(at) is not int or not 0 <= at < MAX_DURATION:
        raise HTTPException(400, "Invalid thumbnail timestamp")
    rec = recordings.get(rec_id)
    if not rec or rec.get("status") not in FINISHED or _recording_finalizing(rec_id, rec):
        raise HTTPException(404, "Thumbnail unavailable")
    path = _library_media_path(rec)
    if not path or path.suffix.lower() in (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus"):
        raise HTTPException(404, "Thumbnail requires local video")
    duration = media_duration(rec.get("duration_seconds"))
    if at and duration is not None and at >= duration:
        raise HTTPException(400, "Thumbnail timestamp is outside the recording")
    require_current = _local_delivery_guard(rec)
    try:
        bounded_path = _media_path(str(path))
        identity = media_identity(bounded_path)
        data = await _thumbnail_cache.get(bounded_path, identity, at)
        require_current()
        if (not data or rec.get("status") not in FINISHED or _recording_finalizing(rec_id, rec)
                or _library_media_path(rec) != path or _media_path(str(path)) != bounded_path
                or media_identity(bounded_path) != identity):
            raise ValueError("Thumbnail unavailable")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
    except ThumbnailBusy:
        raise HTTPException(503, "Thumbnail generator busy",
                            headers={"Retry-After": "2", "Cache-Control": "no-store"}) from None
    except (ValueError, OSError, RuntimeError):
        raise HTTPException(404, "Thumbnail unavailable") from None


@app.post("/api/recordings/{rec_id}/favorite")
async def toggle_favorite(rec_id: str):
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    rec["is_favorite"] = not rec.get("is_favorite", False)
    _save_state()
    return {"ok": True, "is_favorite": rec["is_favorite"]}


class TranscriptImportRequest(BaseModel):
    text: str = Field(max_length=MAX_TRANSCRIPT_BYTES)


class TranscriptionRequest(BaseModel):
    language: str = "auto"


def _transcript_record(rec_id):
    rec=recordings.get(rec_id)
    if not rec or rec.get("status") not in FINISHED or not _library_has_media_or_backup(rec):
        raise HTTPException(404,"Finished recording not found")
    return rec


def _store_transcript(rec,cues,source):
    previous={k:rec.get(k) for k in ("transcript","transcript_source","transcript_status")}
    rec.update(transcript=cues,transcript_source=source,transcript_status="completed")
    if not _save_state_sync(durable=True):
        for k,v in previous.items():
            if v is None:rec.pop(k,None)
            else:rec[k]=v
        raise RuntimeError("Could not persist transcript")


def _chat_record(rec_id):
    rec = _transcript_record(rec_id)
    if platform_key(rec.get("url") or "") != "tiktok":
        raise HTTPException(404, "TikTok recording not found")
    return rec


def _check_chat_mutation(rec_id, rec, expected_revision):
    _require_new_work_allowed()
    if (recordings.get(rec_id) is not rec or rec_id in _backup_busy
            or _recording_finalizing(rec_id, rec)):
        raise HTTPException(409, "Recording changed or is busy")
    if expected_revision != rec.get("chat_replay_revision"):
        raise HTTPException(409, "Chat replay changed; refresh before editing")


def _chat_replay_source(rec):
    if not rec.get("chat_replay"):
        return None
    source=rec.get("chat_replay_source")
    return source if source in ("trusted_local_collector","local_signer") else "imported_local"


def _persist_chat_replay(rec, rows, source="imported_local"):
    fields = ("chat_replay", "chat_replay_revision", "chat_replay_source")
    previous = {k: rec[k] for k in fields if k in rec}
    if rows:
        rec.update(chat_replay=rows, chat_replay_revision=uuid.uuid4().hex, chat_replay_source=source)
    else:
        rec.pop("chat_replay", None)
        rec.pop("chat_replay_revision", None)
        rec.pop("chat_replay_source", None)
    if not _save_state_sync(durable=True):
        for k in fields:
            rec.pop(k, None)
        rec.update(previous)
        raise HTTPException(507, "Could not persist local chat replay")


@app.get("/api/recordings/{rec_id}/chat-replay")
async def get_chat_replay(rec_id: str, request: Request):
    _require_maintenance_auth(request)
    rec = recordings.get(rec_id)
    if not rec or rec.get("status") != "recording":
        rec = _chat_record(rec_id)
    if platform_key(rec.get("url") or "") != "tiktok":
        raise HTTPException(404, "TikTok recording not found")
    return JSONResponse({"comments": rec.get("chat_replay", []),
                         "revision": rec.get("chat_replay_revision"),
                         "source": _chat_replay_source(rec)}, headers={"Cache-Control": "private, no-store"})


@app.put("/api/recordings/{rec_id}/chat-replay")
async def import_chat_replay(rec_id: str, request: Request):
    _require_maintenance_auth(request)
    _require_new_work_allowed()
    rec = _chat_record(rec_id)
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise HTTPException(415, "JSON required")
    body = await _bounded_request_body(request, MAX_CHAT_BYTES, "Chat replay exceeds 1 MiB")
    # Recheck the authenticated session and recording after the awaited body read.
    _require_maintenance_auth(request)
    try:
        data = json.loads(body)
        if (not isinstance(data, dict) or set(data) != {"confirm", "expected_revision", "comments"}
                or data["confirm"] is not True
                or (data["expected_revision"] is not None and
                    (not isinstance(data["expected_revision"], str)
                     or not re.fullmatch(r"[0-9a-f]{32}", data["expected_revision"])))):
            raise ValueError("Explicit authorization and revision required")
        _check_chat_mutation(rec_id, rec, data["expected_revision"])
        rows = validate_chat(data["comments"], media_duration(rec.get("duration_seconds")))
    except (ValueError, UnicodeError, RecursionError, TypeError):
        # Do not echo untrusted chat content in errors or logs.
        raise HTTPException(400, "Invalid chat replay; provide authorized, ordered comments within the known media duration") from None
    _persist_chat_replay(rec, rows)
    return {"count": len(rows), "revision": rec["chat_replay_revision"]}


def _trusted_chat_target(rec_id):
    """An opt-in collector may supply data only for independently verified rooms."""
    rec,elapsed=_local_collector_target(rec_id)
    if _chat_replay_source(rec) not in (None,"trusted_local_collector"):
        raise HTTPException(409,"Recording is not eligible for local chat events")
    return rec,elapsed


@app.post("/api/recordings/{rec_id}/chat-replay/events")
async def append_chat_events(rec_id: str, request: Request):
    _require_maintenance_auth(request)
    rec, _ = _trusted_chat_target(rec_id)
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise HTTPException(415, "JSON required")
    body = await _bounded_request_body(request, 128*1024, "Chat event batch exceeds 128 KiB")
    _require_maintenance_auth(request)
    current, elapsed = _trusted_chat_target(rec_id)
    if current is not rec:
        raise HTTPException(409, "Recording changed")
    try:
        data = json.loads(body)
        if (not isinstance(data, dict) or set(data) != {"confirm", "expected_revision", "room_id", "comments"}
                or data["confirm"] is not True or not isinstance(data["room_id"], str)
                or (data["expected_revision"] is not None and
                    (not isinstance(data["expected_revision"], str)
                     or not re.fullmatch(r"[0-9a-f]{32}", data["expected_revision"])))
                or not isinstance(data["comments"], list) or not 0 < len(data["comments"]) <= 100):
            raise ValueError("Invalid chat batch")
        if data["room_id"] != rec["viewer_room_id"]:
            raise HTTPException(409, "Chat room changed")
        _check_chat_mutation(rec_id, rec, data["expected_revision"])
        batch = validate_chat(data["comments"], elapsed)
        if batch[0]["seconds"] < elapsed-120:
            raise HTTPException(409, "Chat batch is stale")
        # CAS protects retries after an ambiguous result. Do not infer event
        # identity from identical text/timestamps; the collector deduplicates.
        old = rec.get("chat_replay", [])
        rows = validate_chat(old + batch, elapsed)
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise HTTPException(400, "Invalid or oversized local chat batch") from None
    _persist_chat_replay(rec, rows, "trusted_local_collector")
    return {"accepted": len(batch), "count": len(rows), "revision": rec["chat_replay_revision"]}


@app.delete("/api/recordings/{rec_id}/chat-replay")
async def delete_chat_replay(rec_id: str, request: Request, expected_revision: str, confirm: bool = False):
    _require_maintenance_auth(request)
    rec = _chat_record(rec_id)
    if not confirm or not re.fullmatch(r"[0-9a-f]{32}", expected_revision):
        raise HTTPException(400, "Explicit removal confirmation required")
    _check_chat_mutation(rec_id, rec, expected_revision)
    _persist_chat_replay(rec, [])
    return {"count": 0, "revision": None}


@app.get("/api/transcription/status")
async def transcription_status():
    try:
        capabilities = await call_backup("ping", timeout=2)
        protocol = capabilities.get("worker_status_protocol") if isinstance(capabilities, dict) else None
        if type(protocol) is not int or protocol != 1:
            raise HTTPException(503, "Safe transcription status unavailable; compatible backup worker required")
        return await call_backup("transcription_status",timeout=3)
    except RuntimeError:
        raise HTTPException(503, "Transcription status unavailable") from None


@app.get("/api/recordings/{rec_id}/transcript")
async def get_transcript(rec_id: str, q: str = "", offset: int = 0):
    rec=_transcript_record(rec_id)
    if len(q)>128 or not 0<=offset<=10000:
        raise HTTPException(400,"Invalid transcript filter")
    rows=[cue for cue in rec.get("transcript",[]) if q.casefold() in cue["text"].casefold()]
    return {"cues":rows[offset:offset+100],"total":len(rows),"next_offset":offset+100 if offset+100<len(rows) else None,
            "status":rec.get("transcript_status"),"source":rec.get("transcript_source")}


@app.get("/api/recordings/{rec_id}/transcript.vtt")
async def export_transcript(rec_id: str):
    rec=_transcript_record(rec_id)
    if "transcript" not in rec:
        raise HTTPException(404,"Transcript not available")
    return Response(render_vtt(rec["transcript"]),media_type="text/vtt",headers={"Content-Disposition":"attachment; filename=transcript.vtt","Cache-Control":"private, no-store"})


@app.put("/api/recordings/{rec_id}/transcript")
async def import_transcript(rec_id: str, req: TranscriptImportRequest):
    rec=_transcript_record(rec_id)
    if rec_id in _backup_busy or _recording_finalizing(rec_id,rec):
        raise HTTPException(409,"Recording is busy")
    try:
        cues=parse_subtitles(req.text.encode("utf-8"),media_duration(rec.get("duration_seconds")))
        _store_transcript(rec,cues,"imported")
    except (ValueError,UnicodeError) as exc:
        raise HTTPException(400,str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(507,str(exc)) from None
    return {"count":len(cues)}


async def _run_transcription(rec_id,rec,language):
    try:
        path=_media_path(rec["filepath"])
        signature=_backup_signature(path)
        result=await call_backup("transcribe",timeout=47000,source=str(path.relative_to(RECORDINGS_DIR.resolve())),language=language)
        if recordings.get(rec_id) is not rec or _backup_signature(path)!=signature:
            raise RuntimeError("Recording changed during transcription")
        cues=validate_cues(result["cues"],media_duration(rec.get("duration_seconds")))
        _store_transcript(rec,cues,"local_whisper")
    except asyncio.CancelledError:
        rec["transcript_status"]="interrupted"
        raise
    except Exception:
        rec["transcript_status"]="failed"
        logger.warning("Local transcription failed for recording %s",rec_id)
    finally:
        _transcription_busy.discard(rec_id)
        _save_state_sync(durable=True)


@app.post("/api/recordings/{rec_id}/transcribe")
async def start_transcription(rec_id: str, req: TranscriptionRequest):
    global _transcription_task
    _require_new_work_allowed()
    rec=_transcript_record(rec_id)
    if not re.fullmatch(r"auto|[a-z]{2,3}",req.language):
        raise HTTPException(400,"Invalid language code")
    if _transcription_task and not _transcription_task.done():
        raise HTTPException(409,"A local transcription is already running")
    if any(r.get("status") in ("recording","starting") for r in recordings.values()):
        raise HTTPException(409,"Wait for active recordings to finish before starting transcription")
    duration=media_duration(rec.get("duration_seconds"))
    if not _library_media_path(rec) or duration is None or duration>4*3600 or not _space_available(256*1024*1024):
        raise HTTPException(409,"Local media up to four hours and sufficient free space are required")
    status=await transcription_status()
    _require_new_work_allowed()
    if not status.get("configured") or status.get("busy"):
        raise HTTPException(409,"Local speech engine is not configured or is busy")
    if (_transcription_task and not _transcription_task.done()) or rec_id in _backup_busy or _recording_finalizing(rec_id,rec) or recordings.get(rec_id) is not rec:
        raise HTTPException(409,"Recording is busy")
    if any(r.get("status") in ("recording","starting") for r in recordings.values()):
        raise HTTPException(409,"Wait for active recordings to finish before starting transcription")
    duration=media_duration(rec.get("duration_seconds"))
    if not _library_media_path(rec) or duration is None or duration>4*3600 or not _space_available(256*1024*1024):
        raise HTTPException(409,"Local media up to four hours and sufficient free space are required")
    previous=rec.get("transcript_status")
    rec["transcript_status"]="running"
    if not _save_state_sync(durable=True):
        if previous is None:rec.pop("transcript_status",None)
        else:rec["transcript_status"]=previous
        raise HTTPException(507,"Could not persist transcription job")
    _transcription_busy.add(rec_id)
    _transcription_task=asyncio.create_task(_run_transcription(rec_id,rec,req.language))
    return {"status":"running"}


@app.get("/api/recordings/{rec_id}/highlights")
async def recording_highlights(rec_id: str, length: int = 60):
    rec=recordings.get(rec_id)
    if not rec or rec.get("status") not in FINISHED:
        raise HTTPException(404,"Finished recording not found")
    if not 15<=length<=300:
        raise HTTPException(400,"Choose 15–300 seconds")
    return {"highlights":suggest_highlights(rec,length),"timing":"approximate"}

@app.post("/api/recordings/{rec_id}/cut")
async def cut_recording(rec_id: str, req: CutRecordingRequest):
    _require_new_work_allowed()
    rec = recordings.get(rec_id)
    if not rec:
        raise HTTPException(404, "Not found")
    _require_local_path_reviewed(rec)
    fp = rec.get("filepath")
    if HARDENED and fp:
        try:
            fp = str(_media_path(fp))
        except (ValueError, OSError, TypeError):
            raise HTTPException(404, "File not found")
    if not fp or not Path(fp).exists():
        raise HTTPException(404, "Source file not found")
    if rec.get("status") not in FINISHED or _recording_finalizing(rec_id, rec) or rec_id in _backup_busy:
        raise HTTPException(409, "Recording is busy")
    if not math.isfinite(req.start_time) or not math.isfinite(req.end_time) or req.start_time < 0 or req.end_time <= req.start_time:
        raise HTTPException(400, "Invalid start or end time")

    src_path = Path(fp)
    clip_id  = uuid.uuid4().hex
    clip_name = (req.title or f"{src_path.stem}_clip_{int(req.start_time)}-{int(req.end_time)}").strip()
    safe_clip = re.sub(r'[^a-zA-Z0-9_\-]', '_', clip_name)[:100] or 'clip'
    dst_path  = src_path.parent / f"{safe_clip}_{clip_id}{src_path.suffix}"

    measured = media_duration(rec.get("duration_seconds"))
    if measured is not None and req.end_time > measured + 0.1:
        raise HTTPException(400, "Clip exceeds recording duration")
    if not _space_available(Path(fp).stat().st_size):
        raise HTTPException(507, "Insufficient space for clip")
    duration = req.end_time - req.start_time
    ffmpeg_threads = get_ffmpeg_threads()
    if dst_path.exists():
        raise HTTPException(409,"Clip path already exists")
    # Bound requests waiting on the shared media process lane.
    if len(_clip_busy) >= (1 if _is_pi() else 3):
        raise HTTPException(429, "Clip capacity is busy; retry later", headers={"Retry-After": "5"})
    _clip_busy.add(rec_id)
    clip_rec_id=None

    try:
        async with _proc_semaphore:
            if not _space_available(src_path.stat().st_size):
                raise HTTPException(507, "Insufficient space for clip")
            # Fast stream-copy cut without re-encoding
            proc = await _spawn_media_process(
                "ffmpeg", "-nostdin", "-n", "-protocol_whitelist", "file",
                "-format_whitelist", "mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav",
                "-ss", str(req.start_time), "-i", str(src_path),
                "-t", str(duration), "-c", "copy",
                *(["-movflags", "+faststart"] if src_path.suffix.lower() in (".mp4",".m4v",".mov",".m4a") else []),
                "-threads", ffmpeg_threads, str(dst_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await _wait_media_process(proc, 120)

        if proc.returncode != 0 or not dst_path.exists() or dst_path.stat().st_size == 0:
            if dst_path.exists():
                dst_path.unlink(missing_ok=True)
            raise HTTPException(500, "Failed to cut video segment")

        clip_rec_id = clip_id
        clip_record = {
            "id": clip_rec_id,
            "channel_id": rec.get("channel_id"),
            "url": rec.get("url"),
            "platform": rec.get("platform"),
            "account_display_name": rec.get("account_display_name"),
            "account_username": rec.get("account_username"),
            "quality": rec.get("quality"),
            "format": rec.get("format"),
            "status": "completed",
            "created_at": time.time(),
            "started_at": rec.get("started_at"),
            "ended_at": time.time(),
            "bytes": dst_path.stat().st_size,
            "speed": None,
            "filepath": str(dst_path),
            "filename": dst_path.name,
            "log": [f"[StreamRec] Highlight clip created from {rec_id} ({int(duration)}s)"],
            "stopping": False,
            "auto": False,
            "viewer_samples": clip_samples(rec.get("viewer_samples", []), req.start_time, req.end_time),
            "like_samples": clip_samples(rec.get("like_samples", []), req.start_time, req.end_time),
            **({"engagement_windows":clip_windows(rec["engagement_windows"],req.start_time,req.end_time),"engagement_source":rec.get("engagement_source","trusted_local_collector")} if "engagement_windows" in rec else {}),
            "viewer_target_interval_seconds": rec.get("viewer_target_interval_seconds", SAMPLE_INTERVAL),
            "clip_duration_seconds": duration,
            "is_clip": True,
            "source_recording_id": rec_id,
            "is_favorite": True,  # Auto-favorite user clips
        }
        await _measure_recording_duration(clip_record)
        if media_duration(clip_record.get("duration_seconds")) is None:
            dst_path.unlink(missing_ok=True)
            raise HTTPException(500,"Clip duration could not be verified")
        recordings[clip_rec_id]=clip_record
        if not _save_state_sync(durable=True):
            # Preserve media if persistence status is uncertain. Never delete a
            # file that might already be referenced by the authoritative DB.
            raise HTTPException(507,"Clip created but index save failed; media retained")
        return {"ok": True, "clip_id": clip_rec_id, "filename": dst_path.name, "bytes": dst_path.stat().st_size}

    except asyncio.CancelledError:
        dst_path.unlink(missing_ok=True)
        raise
    except asyncio.TimeoutError:
        if dst_path.exists():
            dst_path.unlink(missing_ok=True)
        raise HTTPException(504, "Video cutting timed out")
    except HTTPException:
        raise
    except Exception as e:
        if dst_path.exists():
            dst_path.unlink(missing_ok=True)
        raise HTTPException(500, "Error creating clip") from e
    finally:
        _clip_busy.discard(rec_id)


# ── Settings endpoints ────────────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    return settings


@app.patch("/api/settings")
async def update_settings(req: UpdateSettingsRequest):
    updates = req.model_dump(exclude_none=True, exclude={"expected"})
    try:
        _validate_hardened_options(updates)
    except (OSError, RuntimeError) as exc:
        if req.expected is None:
            raise
        raise HTTPException(400, "Invalid settings values") from exc
    if req.minimum_free_gib is not None and not 0 <= req.minimum_free_gib <= 1024:
        raise HTTPException(400, "Free space reserve must be 0–1024 GiB")
    if req.expected is not None and any(
            key not in settings or not _settings_cas_matches(settings[key], value)
            for key, value in req.expected.items()):
        raise HTTPException(409, "Saved settings changed; reload before retrying")
    if not updates:
        return dict(settings)
    # No awaits between comparison, mutation and commit. The state store uses
    # SQLite FULL synchronous transactions; the compatibility export is only
    # a best-effort mirror, not a second source of truth.
    previous = {key: settings[key] for key in updates if key in settings}
    settings.update(updates)
    if not _save_state_sync(durable=True):
        for key in updates:
            if key in previous:
                settings[key] = previous[key]
            else:
                settings.pop(key, None)
        raise HTTPException(507, "Could not persist settings changes")
    return dict(settings)


@app.post("/api/settings/test-webhook")
async def test_webhook():
    if HARDENED:
        raise HTTPException(403, "Webhooks are disabled in hardened mode")
    url = settings.get("webhook_url", "").strip()
    if not url:
        raise HTTPException(400, "No webhook URL configured in settings")
    test_payload = {
        "name": "StreamRec Test",
        "url": "http://localhost:8000",
        "platform": "Twitch",
        "stream_title": "🔔 This is a test notification from StreamRec! Webhook connection verified successfully.",
        "status": "online",
        "duration_seconds": 125,
        "bytes": 52428800,
    }
    await _send_webhook("stream_live", test_payload)
    return {"ok": True, "message": "Test notification sent"}


# ── Cookies endpoints ─────────────────────────────────────────────────────────

@app.post("/api/cookies/upload")
async def upload_cookies(file: UploadFile = File(...)):
    content = await file.read(MAX_COOKIES_SIZE + 1)
    if not content:
        raise HTTPException(400, "Empty file")
    if len(content) > MAX_COOKIES_SIZE:
        raise HTTPException(
            413, f"File too large — max {MAX_COOKIES_SIZE // 1024} KiB"
        )
    safe_name = re.sub(r'[^\w\-\.]', '_', file.filename or "cookies.txt")
    if safe_name.startswith("platform-"):
        raise HTTPException(400, "Use Connected Accounts for platform sessions")
    try:
        dest = _cookie_path(safe_name)
        if dest is None:
            raise ValueError("Invalid filename")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    dest.write_bytes(content)
    if not IS_WINDOWS:
        os.chmod(dest, 0o600)
    return {"ok": True, "filename": safe_name, "size": len(content)}


@app.get("/api/cookies")
async def list_cookies():
    files = []
    for f in sorted(COOKIES_DIR.iterdir()):
        if f.is_file() and not f.name.startswith(("platform-", ".session-")):
            files.append({"filename": f.name, "size": f.stat().st_size})
    return files


@app.delete("/api/cookies/{filename}")
async def delete_cookies(filename: str):
    safe = re.sub(r'[^\w\-\.]', '_', filename)
    if safe.startswith("platform-"):
        raise HTTPException(400, "Use Connected Accounts for platform sessions")
    try:
        dest = _cookie_path(safe)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not dest or not dest.exists():
        raise HTTPException(404, "Not found")
    dest.unlink()
    return {"ok": True}


# ── Connected platform sessions ───────────────────────────────────────────────

_platform_pairings: dict[str, dict] = {}
_PAIRING_TTL = 300
_MAX_PLATFORM_BODY = 2 * 1024 * 1024


def _store_platform_session(platform: str, cookies: list[dict]) -> None:
    content = scoped_cookie_text(platform, cookies)
    dest = _cookie_path(_platform_cookie_name(platform))
    if dest is None:
        raise ValueError("Unsupported platform")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=COOKIES_DIR, prefix=".session-", delete=False) as f:
            temp = Path(f.name)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, dest)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _request_session(request: Request) -> str:
    token = request.cookies.get("streamrec_session", "")
    if not token and request.headers.get("authorization", "").lower().startswith("bearer "):
        token = request.headers["authorization"][7:].strip()
    return token


def _prune_pairings():
    now = time.monotonic()
    for key, entry in list(_platform_pairings.items()):
        if entry["expires"] <= now or not _is_valid_session(entry["session"]):
            _platform_pairings.pop(key, None)


def _platform_session_status(key, cfg):
    status = {"platform": key, "label": cfg["label"], "login_url": cfg["login"],
              "session_stored": False, "session_available": False, "updated_at": None,
              "local_status": "not_connected", "login_status": "unverified", "checked_at": time.time(),
              "usable_cookies": 0, "login_cookie_hint": None, "last_checks": {},
              "default_channels": 0, "override_channels": 0}
    for ch in channels.values():
        if platform_key(ch.get("url") or "") != key:
            continue
        if ch.get("cookies_file") and ch["cookies_file"] != _platform_cookie_name(key):
            status["override_channels"] += 1
        else:
            status["default_channels"] += 1
    try:
        path = _cookie_path(_platform_cookie_name(key))
        if not path or not path.is_file():
            return status
        status.update(session_stored=True, local_status="refresh_needed")
        with path.open("r", encoding="utf-8-sig") as source:
            st = os.fstat(source.fileno())
            status["updated_at"] = st.st_mtime
            if st.st_size > 1024 * 1024:
                return status
            text = source.read(1024 * 1024 + 1)
        usable = parse_netscape_cookies(scoped_cookie_text(key, parse_netscape_cookies(text)))
        status.update(session_available=True, local_status="ready", usable_cookies=len(usable))
        if key == "tiktok":
            # A recognizable login-cookie name is only a local hint, not
            # a successful authentication response or a verified identity.
            status["login_cookie_hint"] = any(c["name"] in ("sessionid", "sessionid_ss", "sid_tt")
                                              and bool(c["value"]) for c in usable)
        for purpose in ("monitor", "viewer"):
            check = _platform_probe_evidence.get((key, purpose))
            if check and check["revision"] == _cookie_revision(st):
                status["last_checks"][purpose] = {k: v for k, v in check.items() if k != "revision"}
    except (ValueError, OSError, UnicodeError):
        status["local_status"] = "refresh_needed"
    return status


@app.get("/api/platform-accounts")
async def platform_accounts():
    # Local read only. No test login, upstream request, cookie value or file path.
    return [_platform_session_status(key, cfg) for key, cfg in PLATFORMS.items()]


@app.post("/api/platform-accounts/{platform}/pair")
async def pair_platform(platform: str, request: Request):
    if platform not in PLATFORMS:
        raise HTTPException(400, "Unsupported platform")
    session = _request_session(request)
    if not _is_valid_session(session):
        raise HTTPException(401, "Log into StreamRec first")
    _prune_pairings()
    for key, entry in list(_platform_pairings.items()):
        if entry["platform"] == platform and entry["session"] == session:
            _platform_pairings.pop(key, None)
    if len(_platform_pairings) >= 20:
        raise HTTPException(429, "Too many active pairing codes")
    code = secrets.token_urlsafe(24)
    _platform_pairings[hashlib.sha256(code.encode()).hexdigest()] = {"platform": platform, "session": session, "expires": time.monotonic() + _PAIRING_TTL}
    return {"code": code, "expires_in": _PAIRING_TTL}


@app.post("/api/platform-accounts/connect")
async def connect_platform(request: Request):
    # No cookie authentication, no CORS wildcard, no password or code in URLs.
    # The code binds one upload to the chosen platform and an active UI session.
    code = request.headers.get("x-streamrec-pairing", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", code):
        raise HTTPException(401, "Invalid or expired pairing code")
    _prune_pairings()
    key = hashlib.sha256(code.encode()).hexdigest()
    entry = _platform_pairings.get(key)
    if not entry:
        raise HTTPException(401, "Invalid or expired pairing code")
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise HTTPException(415, "JSON required")
    body = await _bounded_request_body(request, _MAX_PLATFORM_BODY, "Cookie session is too large")
    try:
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("platform") != entry["platform"]:
            raise ValueError("Pairing code is for another platform")
        # Re-check after the asynchronous body read, then consume without an await.
        _prune_pairings()
        if _platform_pairings.pop(key, None) is None:
            raise HTTPException(401, "Invalid or expired pairing code")
        _store_platform_session(entry["platform"], data.get("cookies"))
    except (ValueError, TypeError, OSError, RecursionError) as exc:
        # Never echo submitted cookie content, JSON parser input or file paths.
        raise HTTPException(400, "Could not store matching platform cookies; generate a new pairing code") from None
    return {"ok": True, "platform": entry["platform"], "session_stored": True}


@app.post("/api/platform-accounts/{platform}/upload")
async def upload_platform_session(platform: str, file: UploadFile = File(...)):
    if platform not in PLATFORMS:
        raise HTTPException(400, "Unsupported platform")
    data = await file.read(MAX_PLATFORM_UPLOAD_SIZE + 1)
    if len(data) > MAX_PLATFORM_UPLOAD_SIZE:
        raise HTTPException(413, "Cookie file is too large")
    try:
        _store_platform_session(platform, parse_netscape_cookies(data.decode("utf-8-sig")))
    except (ValueError, UnicodeError, OSError):
        raise HTTPException(400, "Use a valid Netscape cookies.txt file for the selected platform") from None
    return {"ok": True, "platform": platform, "session_stored": True}


@app.delete("/api/platform-accounts/{platform}")
async def disconnect_platform(platform: str):
    if platform not in PLATFORMS:
        raise HTTPException(400, "Unsupported platform")
    path = _cookie_path(_platform_cookie_name(platform))
    if path:
        path.unlink(missing_ok=True)
    for key, entry in list(_platform_pairings.items()):
        if entry["platform"] == platform:
            _platform_pairings.pop(key, None)
    return {"ok": True}


# ── Platforms endpoint ────────────────────────────────────────────────────────

SUPPORTED_PLATFORMS = [
    {"name": "YouTube",     "domain": "youtube.com / youtu.be",  "color": "#FF0000", "emoji": "▶",  "notes": "Livestreams, premieres, scheduled streams"},
    {"name": "Twitch",      "domain": "twitch.tv",               "color": "#6441a5", "emoji": "🎮", "notes": "Live channels, VOD replay"},
    {"name": "TikTok",      "domain": "tiktok.com",              "color": "#010101", "emoji": "♪",  "notes": "Live streams"},
    {"name": "Kick",        "domain": "kick.com",                "color": "#53fc18", "emoji": "⚡", "notes": "Live channels"},
    {"name": "Bilibili",    "domain": "bilibili.com",            "color": "#00a1d6", "emoji": "B",  "notes": "Live streams"},
    {"name": "Douyin",      "domain": "douyin.com",              "color": "#010101", "emoji": "♪",  "notes": "Chinese TikTok live"},
    {"name": "Huya",        "domain": "huya.com",                "color": "#ff8c00", "emoji": "🎮", "notes": "Chinese game streaming"},
    {"name": "Douyu",       "domain": "douyu.com",               "color": "#ff6600", "emoji": "🐟", "notes": "Chinese game streaming"},
    {"name": "Afreeca TV",  "domain": "afreecatv.com",           "color": "#006aff", "emoji": "🔵", "notes": "Korean streaming platform"},
    {"name": "Sooplive",    "domain": "sooplive.co.kr",          "color": "#1a6cff", "emoji": "🔵", "notes": "Korean streaming (formerly AfreecaTV)"},
    {"name": "Naver",       "domain": "naver.com",               "color": "#03c75a", "emoji": "N",  "notes": "Korean portal live streams"},
    {"name": "Niconico",    "domain": "nicovideo.jp",            "color": "#888888", "emoji": "⚪", "notes": "Japanese video / live"},
    {"name": "Facebook",    "domain": "facebook.com / fb.watch", "color": "#1877f2", "emoji": "f",  "notes": "Live videos — use cookies for age-restricted"},
    {"name": "Instagram",   "domain": "instagram.com",           "color": "#e1306c", "emoji": "📷", "notes": "Live, Reels — requires cookies for private"},
    {"name": "Twitter/X",   "domain": "twitter.com / x.com",    "color": "#1da1f2", "emoji": "🐦", "notes": "Spaces, live video"},
    {"name": "Vimeo",       "domain": "vimeo.com",               "color": "#1ab7ea", "emoji": "V",  "notes": "Live events"},
    {"name": "Rumble",      "domain": "rumble.com",              "color": "#85c742", "emoji": "🟢", "notes": "Live streams"},
    {"name": "Stripchat",   "domain": "stripchat.com",           "color": "#ff4500", "emoji": "🔞", "notes": "Adult live — use cookies for age verification"},
    {"name": "Twitcasting", "domain": "twitcasting.tv",          "color": "#2f6db5", "emoji": "📡", "notes": "Japanese mobile streaming"},
    {"name": "Bigo Live",   "domain": "bigo.tv",                 "color": "#00c73c", "emoji": "🎤", "notes": "Global live streaming"},
    {"name": "Pandalive",   "domain": "pandalive.co.kr",         "color": "#ff6699", "emoji": "🐼", "notes": "Korean streaming"},
    {"name": "Weibo",       "domain": "weibo.com",               "color": "#e6162d", "emoji": "微",  "notes": "Chinese social media live"},
    {"name": "Dailymotion", "domain": "dailymotion.com",         "color": "#0066dc", "emoji": "D",  "notes": "Live & VOD"},
    {"name": "Chaturbate", "domain": "chaturbate.com",           "color": "#f47321", "emoji": "🔞", "notes": "Adult live — cookies for age verification"},
    {"name": "Cam4",       "domain": "cam4.com",                 "color": "#e8403a", "emoji": "🔞", "notes": "Adult live streaming"},
    {"name": "MyFreeCams", "domain": "myfreecams.com",           "color": "#009b77", "emoji": "🔞", "notes": "Adult live streaming"},
    {"name": "CamSoda",    "domain": "camsoda.com",              "color": "#ff6b35", "emoji": "🔞", "notes": "Adult live streaming"},
    {"name": "BongaCams",  "domain": "bongacams.com",            "color": "#f5a623", "emoji": "🔞", "notes": "Adult live streaming"},
    {"name": "CamModels",  "domain": "cammodels.com",            "color": "#7b2d8b", "emoji": "🔞", "notes": "Adult live streaming"},
    {"name": "Streamate",  "domain": "streamate.com",            "color": "#c0392b", "emoji": "🔞", "notes": "Adult live streaming"},
    {"name": "Flirt4Free", "domain": "flirt4free.com",           "color": "#e91e8c", "emoji": "🔞", "notes": "Adult live streaming"},
]

@app.get("/api/platforms")
async def list_platforms():
    return SUPPORTED_PLATFORMS


# ── Misc endpoints ────────────────────────────────────────────────────────────

@app.get("/api/health")
async def health():
    active_recs = sum(1 for r in recordings.values() if r.get("status") in ("recording", "starting"))
    return {
        "ok": True,
        "channels": len(channels),
        "recordings": len(recordings),
        "active": active_recs,
        "uptime": int(time.time() - START_TIME),
        "pi_mode": _is_pi(),
    }


@app.get("/api/version")
async def version():
    return {
        "version": VERSION,
        "pi_mode": _is_pi(),
        "poll_interval": get_frontend_poll_hint(),
        "hardened": HARDENED,
        "egress_policy": "public-web" if HARDENED else "compatibility",
        "settings_cas_version": 1,
        "dashboard_events_version": 1,
        "capture_outcomes_version": 1,
    }


@app.get("/api/operations/status")
async def operations_status():
    """Bounded operational diagnostics under the normal API auth policy."""
    return {
        "state_export_current": bool(_state_export_current),
        "state_load_failed": bool(_state_load_failed),
        "capture_recovery_review_count": sum(
            1 for rec in recordings.values() if rec.get("capture_recovery_review")
        ),
    }


@app.get("/api/operations/readiness")
async def operations_readiness(request: Request):
    """Authenticated, bounded observation; never contacts the worker."""
    _require_maintenance_auth(request)
    telemetry = _operations.summary()
    monitor = telemetry["loops"].get("channel_monitor", {})
    lifecycle = bool(_state_owner_check is not None and not _capture_shutdown)
    state_ok = bool(lifecycle and not _state_load_failed and _metadata_owner_current())
    checkpoint = None
    if state_ok and _state_removal_checkpoint is not None:
        try:
            checkpoint = _state_removal_checkpoint.capacity()
        except (OSError, state_store.SnapshotConflict):
            state_ok = False
    age = monitor.get("progress_age_seconds")
    monitor_ok = monitor.get("state") == "running" and age is not None and age <= 60
    ready = state_ok and monitor_ok and telemetry["last_state_save"] != "failed"
    pending = max(0, _backup_progress.get("total", 0) - _backup_progress.get("done", 0))
    body = {
        **telemetry, "ready": ready,
        "accepting_new_work": ready and not _maintenance_enabled(),
        "metadata": {"owner_current": state_ok, "rollback_export_current": bool(_state_export_current),
                     "removal_checkpoint": checkpoint},
        "capture": {"finalizing": len(_finalizing_ids)},
        "batch": {"backup_running": bool(_backup_progress["running"]), "backup_remaining": pending,
                  "backup_worker": "socket_present_unverified" if BACKUP_SOCKET.exists() else "socket_absent",
                  "worker_observation": _operations.worker_summary(),
                  "backup_monitor": telemetry["loops"].get("backup_monitor", {}).get("state", "unknown"),
                  "transcription_active": len(_transcription_busy), "clips_active": len(_clip_busy),
                  "metadata_active": len(_metadata_backfill_busy)},
    }
    return JSONResponse(body, status_code=200 if ready else 503, headers={"Cache-Control": "no-store"})


class MaintenanceDrainRequest(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    enabled: bool
    confirm: bool
    expected_generation: int = Field(ge=0, lt=2**53 - 1)


def _maintenance_status():
    active = {rid for rid, rec in recordings.items() if rec.get("status") in ("starting", "recording")}
    starting = {rid for rid in active if recordings[rid].get("status") == "starting" or not recordings[rid].get("pid")}
    finalizing = set(_finalizing_ids) | {rid for rid, rec in recordings.items() if rec.get("capture_journal") and rid not in active}
    backup_running = bool(_backup_busy or _backup_progress.get("running") or (_backup_task and not _backup_task.done()))
    transcription_running = bool(_transcription_busy or (_transcription_task and not _transcription_task.done()))
    clips_running = len(_clip_busy)
    metadata_running = len(_metadata_backfill_busy)
    return {**_maintenance_state,
            "active_recordings": len(active), "in_flight_starts": len(starting),
            "finalizing_recordings": len(finalizing), "backup_running": backup_running,
            "transcription_running": transcription_running, "clips_running": clips_running,
            "metadata_running": metadata_running,
            "ready": bool(_maintenance_enabled() and not _state_load_failed and not active and not finalizing
                          and not backup_running and not transcription_running and not clips_running and not metadata_running)}


def _require_maintenance_auth(request):
    # This operational control requires an actual authenticated account,
    # even in legacy non-hardened guest mode.
    if not _load_account():
        raise HTTPException(401, "Authentication required")
    require_auth(request)


_dashboard_events = DashboardEvents()


@app.get("/api/operations/events")
async def dashboard_events(request: Request):
    """An authenticated invalidation hint, never a data or control channel."""
    _require_maintenance_auth(request)
    token = _request_session(request)
    response = _dashboard_events.response(
        lambda: _is_valid_session(token),
        lambda: (_state_owner_revision, _state_load_failed, _state_export_current,
                 _maintenance_state["generation"], len(channels), len(recordings)),
    )
    if response is None:
        raise HTTPException(429, "Dashboard stream capacity reached; use polling",
                            headers={"Retry-After": "20", "Cache-Control": "no-store"})
    return response


@app.get("/api/operations/maintenance")
async def maintenance_status(request: Request):
    _require_maintenance_auth(request)
    return _maintenance_status()


@app.post("/api/operations/maintenance")
async def maintenance_control(req: MaintenanceDrainRequest, request: Request):
    _require_maintenance_auth(request)
    if not req.confirm:
        raise HTTPException(400, "Explicit maintenance drain confirmation required")
    if req.expected_generation != _maintenance_state["generation"]:
        raise HTTPException(409, "Maintenance state changed; refresh and confirm again")
    if req.enabled == _maintenance_enabled():
        return _maintenance_status()
    previous = dict(_maintenance_state)
    _maintenance_state.update(enabled=req.enabled, generation=previous["generation"] + 1)
    # No await between changing admission and the commit; a concurrent
    # request cannot observe an uncommitted gate in this event loop.
    if not _save_state_sync(durable=True):
        _maintenance_state.update(previous)
        raise HTTPException(507, "Could not persist maintenance drain")
    return _maintenance_status()


_CAPTURE_REVIEW_MAX_ROWS = 100
_CAPTURE_REVIEW_MAX_ENTRIES = 128


def _capture_review_row(filename, reason, size=None):
    return {"filename": filename, "reason": reason, "bytes": size}


def _review_capture_artifacts(rid, review):
    """Inspect only a validated journal namespace; never read media contents."""
    if not isinstance(review, dict):
        return [_capture_review_row(None, "workspace_unverified")], False
    if "legacy_path" in review:
        try:
            path = Path(review["legacy_path"])
            # Do not follow links or expose arbitrary legacy paths/basenames.
            if (not path.is_absolute() or not path.is_relative_to(RECORDINGS_DIR.resolve())
                    or path == RECORDINGS_DIR.resolve()
                    or path.relative_to(RECORDINGS_DIR.resolve()).parts[0] in ("cookies", "avatars")
                    or path.parent.resolve(strict=True) != path.parent
                    or not re.fullmatch(r"[\w.-]{1,255}", path.name)
                    or path.suffix.lower() not in MEDIA_SUFFIXES):
                raise ValueError("Unverified legacy path")
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Unverified legacy file")
            return [_capture_review_row(path.name, "legacy_unverified", info.st_size)], False
        except (OSError, ValueError, TypeError, RuntimeError):
            return [_capture_review_row(None, "legacy_unverified")], False
    workspace = _capture_workspace(review, rid)
    if workspace is None:
        return [_capture_review_row(None, "workspace_unverified")], False
    stem = review["stem"]
    rows = []
    truncated = False
    try:
        # Bounded, non-recursive enumeration. Never inspect the sidecar,
        # unrelated filenames, subdirectories or media outside the journal.
        with os.scandir(workspace) as entries:
            for index, entry in enumerate(entries):
                if index >= _CAPTURE_REVIEW_MAX_ENTRIES:
                    truncated = True
                    break
                name = entry.name
                if (not name.startswith(stem + ".") or not re.fullmatch(r"[\w.-]{1,255}", name)
                        or Path(name).suffix.lower() not in MEDIA_SUFFIXES):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    rows.append(_capture_review_row(name, "media_unverified"))
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    rows.append(_capture_review_row(name, "media_unverified"))
                else:
                    rows.append(_capture_review_row(name, "ownership_unverified", info.st_size))
        if _capture_workspace(review, rid) != workspace:
            return [_capture_review_row(None, "workspace_unverified")], truncated
    except OSError:
        return [_capture_review_row(None, "workspace_unverified")], truncated
    if len(rows) > 1:
        for row in rows:
            if row["reason"] == "ownership_unverified":
                row["reason"] = "ambiguous_artifacts"
    if not rows:
        rows.append(_capture_review_row(None, "scan_limited" if truncated else "missing_media"))
    return sorted(rows, key=lambda row: row["filename"] or ""), truncated


@app.get("/api/operations/capture-review")
async def capture_review():
    """Read-only bounded diagnostics under the normal API auth policy."""
    items = []
    truncated = False
    for rid, rec in recordings.items():
        if not rec.get("capture_recovery_review"):
            continue
        if len(items) >= _CAPTURE_REVIEW_MAX_ROWS:
            truncated = True
            break
        rows, limited = _review_capture_artifacts(rid, rec["capture_recovery_review"])
        remaining = _CAPTURE_REVIEW_MAX_ROWS - len(items)
        items.extend(rows[:remaining])
        truncated = truncated or limited or len(rows) > remaining
    return {"items": items, "total": len(items), "truncated": truncated}


def _historical_capture_candidate(rid, rec):
    """Only offer indexed, finished media with a still-verifiable journal."""
    if (rec.get("status") not in FINISHED or rec.get("id") != rid
            or rid in _backup_busy or _recording_finalizing(rid, rec)
            or not rec.get("filepath") or not isinstance(rec.get("capture_stage_review"), dict)):
        return None
    journal = rec["capture_stage_review"]
    workspace = _capture_workspace(journal, rid)
    try:
        source = Path(rec["filepath"])
    except (TypeError, ValueError):
        return None
    if workspace is None or source.parent != workspace:
        return None
    evidence = {"capture_journal": journal}
    if "staged_identity" in journal:
        evidence.update(capture_path=str(source), capture_identity=journal["staged_identity"])
    recovered = _recover_capture_journal(rid, evidence)
    return recovered if recovered and recovered[0] == source else None


@app.get("/api/operations/capture-publication")
async def capture_publication_candidates():
    items = []
    truncated = False
    inspected = 0
    for rid, rec in recordings.items():
        if not rec.get("capture_stage_review"):
            continue
        if len(items) >= _CAPTURE_REVIEW_MAX_ROWS or inspected >= _CAPTURE_REVIEW_MAX_ENTRIES:
            truncated = True
            break
        inspected += 1
        candidate = _historical_capture_candidate(rid, rec)
        if candidate:
            source, size, _ = candidate
            items.append({"id": rid, "filename": source.name, "bytes": size})
    return {"items": items, "truncated": truncated}


class CapturePublicationRequest(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    confirm: bool
    expected_bytes: int = Field(gt=0)


@app.post("/api/operations/capture-publication/{rid}")
async def publish_historical_capture(rid: str, req: CapturePublicationRequest):
    _require_new_work_allowed()
    if _state_load_failed:
        raise HTTPException(503, "Recording state is unavailable; publication paused")
    if not req.confirm:
        raise HTTPException(400, "Explicit capture publication confirmation required")
    rec = recordings.get(rid)
    candidate = _historical_capture_candidate(rid, rec) if rec else None
    if not candidate or candidate[1] != req.expected_bytes:
        raise HTTPException(409, "Capture changed or ownership is uncertain; refresh review")
    source, size, identity = candidate
    journal = rec["capture_stage_review"]
    previous = dict(rec)
    try:
        target, size = _publish_staged_capture(rid, journal, source, identity, expected_bytes=req.expected_bytes)
    except (OSError, ValueError):
        raise HTTPException(409, "Could not publish without overwriting media; staged media retained") from None
    rec.update(filepath=str(target), filename=target.name, bytes=size)
    rec["capture_stage_review"] = {**journal, "staged_identity": identity}
    if not _save_state_sync(durable=True):
        rec.clear()
        rec.update(previous)
        raise HTTPException(507, "Could not persist publication; both links retained for retry")
    if _state_export_current:
        _cleanup_published_stage(rec, source, identity, journal)
        _save_state_sync(durable=True)
    return {"ok": True, "filename": target.name, "stage_retained": source.exists()}


def _storage_totals(sizes):
    sizes = list(sizes)
    return {"count": len(sizes), "known_bytes": sum(size for size in sizes if size is not None),
            "unknown_sizes": sum(size is None for size in sizes)}


def _storage_size(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def _storage_indexed_totals():
    local, remote = [], []
    truncated = False
    for index, rec in enumerate(recordings.values()):
        if index >= _STORAGE_MAX_INDEXED:
            truncated = True
            break
        if rec.get("status") not in FINISHED:
            continue
        if _local_path_requires_review(rec):
            if rec.get("filepath"):
                local.append(None)
            continue
        # Even compatibility mode must not inspect an arbitrary indexed path.
        # A missing local path is distinct from a path we cannot verify.
        found = False
        if rec.get("filepath"):
            try:
                path = Path(rec["filepath"])
                root = RECORDINGS_DIR.resolve()
                if (not path.is_absolute() or not path.is_relative_to(root) or path == root
                        or path.relative_to(root).parts[0] in ("cookies", "avatars")
                        or path.suffix.lower() not in MEDIA_SUFFIXES or path.parent.resolve() != path.parent):
                    raise ValueError("Unverified indexed path")
                info = path.lstat()
                local.append(_storage_size(info.st_size) if stat.S_ISREG(info.st_mode) else None)
                found = True
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, RuntimeError):
                local.append(None)
                found = True
        if not found and isinstance(rec.get("backup"), dict):
            # Receipt length, not a fresh remote verification or quota.
            remote.append(_storage_size(rec["backup"].get("bytes")))
    return _storage_totals(local), _storage_totals(remote), truncated


_STORAGE_MAX_WORKSPACES = 100
_STORAGE_MAX_ROWS = 100
_STORAGE_MAX_ENTRIES = 128
_STORAGE_MAX_INDEXED = 2000


def _storage_workspace_rows(rid, rec, journal, kind):
    """Bounded stat-only scan of a recorded workspace, not an orphan finder."""
    def row(name, reason, size=None):
        return {"kind": kind, "filename": name, "reason": reason, "bytes": size}

    if isinstance(journal, dict) and "legacy_path" in journal:
        rows, limited = _review_capture_artifacts(rid, journal)
        return [{"kind": kind, **item} for item in rows], limited
    workspace = _capture_workspace(journal, rid)
    if workspace is None:
        return [row(None, "workspace_unverified")], False
    rows = []
    scanned = 0
    limited = False
    indexed = rec.get("filepath")
    stem = journal["stem"]

    def scan(directory, expected, *, parent_fd=None, name=None, nested=False):
        nonlocal scanned, limited
        fd = None
        try:
            # On POSIX pin the verified directory; nested scans open only a
            # known remux child relative to that descriptor, without links.
            if not IS_WINDOWS:
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(name, flags, dir_fd=parent_fd) if parent_fd is not None else os.open(directory, flags)
                info = os.fstat(fd)
                if not stat.S_ISDIR(info.st_mode) or [info.st_dev, info.st_ino] != expected:
                    raise OSError("Workspace changed")
            elif directory.resolve(strict=True) != directory or not stat.S_ISDIR(directory.lstat().st_mode):
                raise OSError("Workspace changed")
            with os.scandir(fd if fd is not None else directory) as entries:
                for entry in entries:
                    if scanned >= _STORAGE_MAX_ENTRIES or len(rows) >= _STORAGE_MAX_ROWS:
                        limited = True
                        break
                    scanned += 1
                    basename = entry.name
                    if not nested and re.fullmatch(r"\.remux-[A-Za-z0-9_-]{1,64}", basename):
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if stat.S_ISDIR(info.st_mode):
                                scan(directory / basename, [info.st_dev, info.st_ino], parent_fd=fd, name=basename, nested=True)
                            else:
                                rows.append(row(None, "media_unverified"))
                        except OSError:
                            rows.append(row(None, "media_unverified"))
                        continue
                    if (not basename.startswith(stem + ".") or not re.fullmatch(r"[\w.-]{1,255}", basename)
                            or Path(basename).suffix.lower() not in MEDIA_SUFFIXES):
                        # Do not expose arbitrary names or sidecar contents.
                        if basename == ".capture-opened.json":
                            try:
                                info = entry.stat(follow_symlinks=False)
                                size = _storage_size(info.st_size) if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else None
                            except OSError:
                                size = None
                            rows.append(row(None, "ownership_evidence", size))
                        else:
                            rows.append(row(None, "unrecognized_artifact"))
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            rows.append(row(basename, "media_unverified"))
                            continue
                        reason = ("indexed_media" if str(directory / basename) == indexed else
                                  "active_capture" if kind == "active_capture" else "staged_media_unverified")
                        rows.append(row(basename, reason, _storage_size(info.st_size)))
                    except OSError:
                        rows.append(row(basename, "media_unverified"))
        finally:
            if fd is not None:
                os.close(fd)

    try:
        scan(workspace, journal["workspace_identity"])
        if _capture_workspace(journal, rid) != workspace:
            raise OSError("Workspace changed")
    except OSError:
        return [row(None, "workspace_unverified")], limited
    if not rows and kind == "recovery_review":
        rows.append(row(None, "scan_limited" if limited else "missing_media"))
    return rows, limited


def _validated_worker_status(raw):
    # The bridge is a separate trust boundary. Copy only bounded typed
    # diagnostics, never forward arbitrary worker error strings or fields.
    try:
        if type(raw["protocol_version"]) is not int or raw["protocol_version"] != 1:
            return None
        fingerprint = raw["source_fingerprint"]
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            return None
        busy = {key: raw["busy"][key] for key in ("transfer", "transcription", "playback")}
        if any(type(value) is not bool for value in busy.values()):
            return None
        stage = raw["staging"]
        if stage["state"] not in ("available", "missing", "unavailable") or type(stage["truncated"]) is not bool:
            return None
        numbers = {key: stage[key] for key in ("scanned", "token_files", "token_bytes", "workspaces", "workspace_files", "workspace_bytes", "unrecognized")}
        if any(_storage_size(value) is None for value in numbers.values()):
            return None
        if numbers["scanned"] > 256 or any(numbers[key] > numbers["scanned"] for key in ("token_files", "workspaces", "workspace_files", "unrecognized")):
            return None
        active = raw.get("active_work_requests")
        if type(active) is not int or not 0 <= active <= 5:
            active = None
        return {"protocol_version": 1, "source_fingerprint": fingerprint, "busy": busy, "active_work_requests": active,
                "staging": {"state": stage["state"], "truncated": stage["truncated"], **numbers}}
    except (KeyError, TypeError, ValueError):
        return None


@app.get("/api/operations/storage-review")
async def storage_review():
    """Observed logical sizes only; no adoption, cleanup or reclaim estimate."""
    local, remote, indexed_truncated = _storage_indexed_totals()
    items, seen = [], set()
    workspaces = 0
    truncated = False
    for index, (rid, rec) in enumerate(recordings.items()):
        if index >= _STORAGE_MAX_INDEXED or len(items) >= _STORAGE_MAX_ROWS:
            truncated = True
            break
        if _local_path_requires_review(rec):
            name = rec.get("filename")
            if not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,255}", name) or name in (".", ".."):
                name = None
            items.append({"kind": "pathname_review", "filename": name,
                          "reason": "pathname_requires_reconciliation", "bytes": None})
        for key, kind in (("capture_journal", "active_capture"), ("capture_recovery_review", "recovery_review"),
                          ("capture_stage_review", "retained_capture")):
            journal = rec.get(key)
            if not journal:
                continue
            # One workspace can appear in both an active journal and review.
            # Dedup only references belonging to the same recording.
            reference = journal.get("workspace") if isinstance(journal, dict) else None
            marker = (rid, reference) if isinstance(reference, str) else (rid, key)
            if marker in seen:
                continue
            if workspaces >= _STORAGE_MAX_WORKSPACES or len(items) >= _STORAGE_MAX_ROWS:
                truncated = True
                break
            seen.add(marker)
            workspaces += 1
            rows, limited = _storage_workspace_rows(rid, rec, journal, kind)
            remaining = _STORAGE_MAX_ROWS - len(items)
            items.extend(rows[:remaining])
            truncated = truncated or limited or len(rows) > remaining
        if workspaces >= _STORAGE_MAX_WORKSPACES or len(items) >= _STORAGE_MAX_ROWS:
            # A conservative partial flag when the scan budget is exhausted.
            truncated = True
            break
    worker = None
    if BACKUP_SOCKET.exists():
        try:
            # Legacy workers handle ping without entering the mutating
            # execute dispatcher. An unknown operation on those workers can
            # reap aged stages before it reports an unsupported operation.
            # Never discover support by trying worker_status directly.
            capabilities = await call_backup("ping", timeout=2)
            protocol = capabilities.get("worker_status_protocol") if isinstance(capabilities, dict) else None
            if type(protocol) is int and protocol == 1:
                worker = _validated_worker_status(await call_backup("worker_status", timeout=5))
        except (RuntimeError, OSError, ValueError):
            pass
    totals = _storage_totals(item["bytes"] for item in items)
    return {"indexed_local": local, "backup_only": remote, "items": items, "total": totals["count"],
            "known_bytes": totals["known_bytes"], "unknown_sizes": totals["unknown_sizes"], "truncated": truncated,
            "scope": {"capture_workspaces": workspaces, "indexed_truncated": indexed_truncated,
                      "backup_staging": worker["staging"]["state"] if worker else "unavailable"},
            "worker": worker}


@app.get("/api/disk")
async def disk_usage():
    # Use the active per-channel ids, not a scan of the historical catalog.
    active = {}
    for ch in channels.values():
        rid = ch.get("recording_id")
        rec = recordings.get(rid)
        if rec is not None and rec.get("status") in ("recording", "starting"):
            active[rid] = rec.get("bytes")
    other_writers = bool(_finalizing_ids or _clip_busy or _backup_busy)
    return await _volume_telemetry.get(RECORDINGS_DIR, ttl=get_disk_cache_ttl(),
                                       reserve=_reserve_bytes(), captures=active,
                                       other_writers=other_writers)


@app.get("/api/export")
async def export_config():
    saved_channels = {}
    for cid, ch in channels.items():
        c = _public_channel(ch)
        c.pop("monitor_diagnostics", None)
        for k in ("recording_id", "is_live", "last_checked", "viewer_count", "viewer_checked_at", "viewer_source", "live_check_status", "live_check_message", "capture_engine", "engine_checked_at"):
            c.pop(k, None)
        saved_channels[cid] = c
    return {"channels": saved_channels, "settings": settings}


@app.post("/api/import")
async def import_config(req: ImportRequest):
    imported = 0
    _validate_hardened_options(req.settings)
    for cid, ch in req.channels.items():
        if not re.fullmatch(r"[a-f0-9]{8}", cid):
            raise HTTPException(400, "Invalid imported channel ID")
        if not isinstance(ch, dict) or not isinstance(ch.get("url"), str):
            raise HTTPException(400, "Invalid imported channel")
        ch["url"] = _approved_channel_url(ch["url"])
        ch["id"] = cid
        ch["platform"] = detect_platform(ch["url"])
        _validate_hardened_options(ch)
    # Preflight the whole import before mutating any channel or setting.
    replacing = {cid for cid in req.channels if not (req.merge and cid in channels)}
    active = {r.get("channel_id") for r in recordings.values()
              if r.get("status") in ("starting", "recording")}
    if any(cid in active or channels.get(cid, {}).get("recording_id") for cid in replacing):
        raise HTTPException(409, "Stop active recordings and wait for them to finish before replacing their channels")
    # Known safe channel keys — reject anything else to prevent state corruption
    _SAFE_CH_KEYS = {
        "id", "url", "platform", "quality", "format", "monitoring",
        "auto_convert_mp4", "delete_original", "proxy", "cookies_file",
        "ch_username", "extra_args", "max_duration", "max_streams", "notes",
        "created_at", "display_name", "username", "avatar", "thumbnail",
        "stream_title", "sort_order",
    }
    for cid, ch in req.channels.items():
        if req.merge and cid in channels:
            continue
        # Sanitize: only keep known-safe keys
        ch = {k: v for k, v in ch.items() if k in _SAFE_CH_KEYS}
        ch["recording_id"] = None
        ch["is_live"]      = False
        ch["last_checked"] = None
        ch.setdefault("id",         cid)
        ch.setdefault("created_at", time.time())
        # Type-coerce numeric fields
        try:
            ch["max_duration"] = int(ch.get("max_duration", 0) or 0)
        except (ValueError, TypeError):
            ch["max_duration"] = 0
        channels[cid] = ch
        imported += 1
    # Validate settings types before applying
    _TYPE_MAP = {
        "pi_mode": bool, "monitor_interval": (int, float),
        "record_on_add": bool, "default_quality": str, "default_format": str,
        "auto_convert_mp4": bool, "delete_original": bool,
        "auto_retry": bool, "max_retries": int, "retry_delay": (int, float),
        "proxy": str, "extra_args": str, "cookies_file": str,
        "retention_days": int, "max_duration": int,
        "webhook_url": str, "auto_stop_stalled": bool,
    }
    skipped_settings = []
    for k, v in req.settings.items():
        if k in settings:
            # Backup and engagement consent require explicit local settings.
            # Generic imports must not activate collection or paid services.
            if k.startswith("backup_") or k in ("minimum_free_gib", "engagement_input", "euler_enabled", "signer_enabled"):
                if v != settings[k]:
                    skipped_settings.append(k)
                continue
            expected = _TYPE_MAP.get(k)
            if expected and not isinstance(v, expected):
                logger.warning("Import: skipping %s (expected %s, got %s)", k, expected, type(v).__name__)
                continue
            # Clamp numeric values
            if k in ("monitor_interval", "max_retries", "retry_delay", "retention_days", "max_duration"):
                try:
                    v = max(0, int(v) if k != "retry_delay" else float(v))
                except (ValueError, TypeError):
                    v = settings[k]  # keep default
            settings[k] = v
    _save_state()
    return {"ok": True, "imported_channels": imported, "skipped_settings": sorted(skipped_settings)}


# ── Account (local user profile) ──────────────────────────────────────────────
#
# A single local profile stored at RECORDINGS_DIR/account.json.  The password is
# hashed with PBKDF2-HMAC-SHA256 (200k iterations) over a 32-byte random salt —
# the plaintext password is never written to disk.  Username is stored in the
# clear so the UI can greet the user, but the file is chmod 600 on Unix and
# lives in the private recordings dir on Windows.

PBKDF2_ITERATIONS = 200_000
_AVATAR_MIME = {
    ".png":  "image/png",
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif":  "image/gif",
    ".webp": "image/webp",
}


def _hash_password(password: str, salt: Optional[bytes] = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_bytes(32)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return digest.hex(), salt.hex()


def _verify_password(password: str, hex_hash: str, hex_salt: str) -> bool:
    try:
        salt = bytes.fromhex(hex_salt)
    except ValueError:
        return False
    cand, _ = _hash_password(password, salt)
    return hmac.compare_digest(cand, hex_hash)


_active_sessions: dict[str, float] = {}  # token -> created_at
SESSION_TTL = 7 * 24 * 3600  # 7 days


def _create_session_token(username: str) -> str:
    token = secrets.token_urlsafe(32)
    _active_sessions[token] = time.time()
    return token


def _is_valid_session(token: Optional[str]) -> bool:
    if not token:
        return False
    created = _active_sessions.get(token)
    if not created:
        return False
    if time.time() - created > SESSION_TTL:
        _active_sessions.pop(token, None)
        return False
    return True


def require_auth(request: Request) -> bool:
    """If an account exists, ensure the request has a valid session token (via cookie or header)."""
    acc = _load_account()
    if not acc:
        if HARDENED:
            raise HTTPException(401, "Authentication required")
        return True  # Guest / unconfigured mode
    token = request.cookies.get("streamrec_session")
    if not token:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
    if not _is_valid_session(token):
        raise HTTPException(status_code=401, detail="Authentication required")
    return True


def _load_account() -> Optional[dict]:
    if not ACCOUNT_FILE.exists():
        return None
    try:
        return json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Failed to load account: %s", e)
        return None


def _save_account(acc: dict) -> None:
    try:
        tmp = ACCOUNT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(acc, indent=2), encoding="utf-8")
        if not IS_WINDOWS:
            os.chmod(tmp, 0o600)
        tmp.replace(ACCOUNT_FILE)
        if not IS_WINDOWS:
            try:
                os.chmod(ACCOUNT_FILE, 0o600)
            except Exception:
                pass
    except Exception as e:
        logger.warning("Failed to save account: %s", e)
        raise HTTPException(500, "Account could not be saved") from e


def _public_account(acc: dict) -> dict:
    return {
        "exists":     True,
        "username":   acc.get("username", ""),
        "avatar":     acc.get("avatar", ""),
        "created_at": acc.get("created_at"),
    }


class CreateAccountRequest(BaseModel):
    username:         str
    password:         str
    confirm_password: str


class UpdateAccountRequest(BaseModel):
    username:             Optional[str] = None
    current_password:     Optional[str] = None
    new_password:         Optional[str] = None
    confirm_new_password: Optional[str] = None


class LoginRequest(BaseModel):
    username: str
    password: str


def _validate_username(u: str) -> str:
    u = (u or "").strip()
    if len(u) < 2:
        raise HTTPException(400, "Username must be at least 2 characters")
    if len(u) > 32:
        raise HTTPException(400, "Username must be at most 32 characters")
    return u


def _validate_password(p: str) -> None:
    minimum = 12 if HARDENED else 4
    if not p or len(p) < minimum:
        raise HTTPException(400, f"Password must be at least {minimum} characters")
    if len(p) > 256:
        raise HTTPException(400, "Password too long (max 256 characters)")


@app.get("/api/account")
async def get_account():
    acc = _load_account()
    if not acc:
        return {"exists": False}
    return _public_account(acc)


@app.post("/api/account")
async def create_account(req: CreateAccountRequest, response: Response):
    if _load_account() or ACCOUNT_FILE.exists():
        raise HTTPException(400, "An account already exists or requires local recovery")
    username = _validate_username(req.username)
    _validate_password(req.password)
    if req.password != req.confirm_password:
        raise HTTPException(400, "Passwords do not match")
    h, salt = _hash_password(req.password)
    acc = {
        "username":      username,
        "password_hash": h,
        "password_salt": salt,
        "avatar":        "",
        "created_at":    time.time(),
    }
    _save_account(acc)
    logger.info("Account created for user %r", username)
    token = _create_session_token(username)
    response.set_cookie(
        key="streamrec_session",
        value=token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="lax",
    )
    res = _public_account(acc)
    res["token"] = token
    return res


@app.patch("/api/account")
async def update_account(req: UpdateAccountRequest):
    acc = _load_account()
    if not acc:
        raise HTTPException(404, "No account exists")

    if req.new_password is not None:
        if not req.current_password or not _verify_password(
            req.current_password, acc["password_hash"], acc["password_salt"]
        ):
            raise HTTPException(401, "Current password is incorrect")
        _validate_password(req.new_password)
        if req.new_password != (req.confirm_new_password or ""):
            raise HTTPException(400, "New passwords do not match")
        h, salt = _hash_password(req.new_password)
        acc["password_hash"] = h
        acc["password_salt"] = salt

    if req.username is not None:
        acc["username"] = _validate_username(req.username)

    _save_account(acc)
    if req.new_password is not None:
        _active_sessions.clear()
    return _public_account(acc)


@app.delete("/api/account")
async def delete_account(response: Response):
    if HARDENED:
        raise HTTPException(403, "Account removal is disabled in hardened mode")
    if ACCOUNT_FILE.exists():
        try:
            ACCOUNT_FILE.unlink()
        except Exception:
            pass
    for f in AVATAR_DIR.glob("avatar.*"):
        try:
            f.unlink()
        except Exception:
            pass
    _active_sessions.clear()
    response.delete_cookie(key="streamrec_session")
    return {"ok": True}


@app.post("/api/account/avatar")
async def upload_avatar(file: UploadFile = File(...)):
    acc = _load_account()
    if not acc:
        raise HTTPException(404, "No account exists")

    content = await file.read(MAX_AVATAR_SIZE + 1)
    if not content:
        raise HTTPException(400, "Empty file")
    if len(content) > MAX_AVATAR_SIZE:
        raise HTTPException(
            413, f"File too large — max {MAX_AVATAR_SIZE // 1024} KiB"
        )

    ext = ".png"
    if file.filename:
        suffix = Path(file.filename).suffix.lower()
        if suffix in _AVATAR_MIME:
            ext = suffix
    content_type = _AVATAR_MIME.get(ext, "image/png")

    # Wipe any previous avatar files before writing the new one
    for f in AVATAR_DIR.glob("avatar.*"):
        try:
            f.unlink()
        except Exception:
            pass
    try:
        (AVATAR_DIR / f"avatar{ext}").write_bytes(content)
    except Exception:
        pass  # data-URL is the source of truth; disk copy is best-effort

    acc["avatar"] = (
        f"data:{content_type};base64,"
        + base64.b64encode(content).decode("ascii")
    )
    _save_account(acc)
    return {"ok": True, "avatar": acc["avatar"]}


@app.delete("/api/account/avatar")
async def delete_avatar():
    acc = _load_account()
    if not acc:
        raise HTTPException(404, "No account exists")
    acc["avatar"] = ""
    for f in AVATAR_DIR.glob("avatar.*"):
        try:
            f.unlink()
        except Exception:
            pass
    _save_account(acc)
    return {"ok": True}


def _check_login_rate(client_ip: str) -> bool:
    """Return True if the IP is rate-limited (too many failed attempts)."""
    now = time.time()
    # Prune expired IPs so the map cannot grow unbounded on public deployments
    for ip in list(_login_attempts):
        _login_attempts[ip] = [t for t in _login_attempts[ip] if now - t < _LOGIN_WINDOW]
        if not _login_attempts[ip]:
            del _login_attempts[ip]
    return len(_login_attempts.get(client_ip, [])) >= _LOGIN_MAX_ATTEMPTS

def _record_login_attempt(client_ip: str):
    _login_attempts.setdefault(client_ip, []).append(time.time())

@app.post("/api/account/login")
async def login(req: LoginRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    if _check_login_rate(client_ip):
        # Reject immediately with Retry-After — never hold the event loop
        return JSONResponse(
            {"detail": "Too many login attempts — try again later"},
            status_code=429,
            headers={"Retry-After": str(_LOGIN_COOLDOWN)},
        )
    acc = _load_account()
    if not acc:
        raise HTTPException(404, "No account exists")
    # Always compute the hash check regardless of username match
    # to prevent username enumeration via timing side-channel
    user_matches = req.username.strip() == acc.get("username")
    pw_ok = _verify_password(req.password, acc["password_hash"], acc["password_salt"])
    if not user_matches or not pw_ok:
        _record_login_attempt(client_ip)
        # Deliberate short sleep to blunt naive brute force
        await asyncio.sleep(0.3)
        raise HTTPException(401, "Invalid credentials")
    token = _create_session_token(acc.get("username", ""))
    response.set_cookie(
        key="streamrec_session",
        value=token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="lax",
    )
    res = _public_account(acc)
    res["token"] = token
    return res


@app.post("/api/account/logout")
async def logout(request: Request, response: Response):
    token = _request_session(request)
    if token:
        _active_sessions.pop(token, None)
    response.delete_cookie(key="streamrec_session")
    return {"ok": True}


# ── yt-dlp management ────────────────────────────────────────────────────────

@app.get("/api/ytdlp-version")
async def get_ytdlp_version():
    """Get current and latest yt-dlp version."""
    current = "unknown"
    latest = None

    # Get current version
    try:
        result = await asyncio.create_subprocess_exec(
            "yt-dlp", "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await result.communicate()
        if result.returncode == 0:
            current = stdout.decode("utf-8").strip()
    except Exception as e:
        logger.warning("Failed to get yt-dlp version: %s", e)

    if HARDENED:
        return {"current": current, "latest": None, "updates_disabled": True}
    # Get latest version from GitHub
    try:
        result = await asyncio.create_subprocess_exec(
            "curl", "-sL", "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await result.communicate()
        if result.returncode == 0:
            import json
            data = json.loads(stdout.decode("utf-8"))
            latest = data.get("tag_name", "").lstrip("v")
    except Exception as e:
        logger.debug("Failed to fetch latest yt-dlp version: %s", e)

    return {"current": current, "latest": latest}


@app.post("/api/ytdlp-update")
async def update_ytdlp():
    """Update yt-dlp to the latest version."""
    if HARDENED:
        raise HTTPException(403, "Updates require rebuilding with a verified version and checksum")
    logger.info("Updating yt-dlp...")

    try:
        # Try pip update first (works for pip-installed yt-dlp)
        result = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pip", "install", "-U", "yt-dlp",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await asyncio.wait_for(result.communicate(), timeout=120)
        output = stdout.decode("utf-8", errors="replace")

        if result.returncode == 0:
            # Get new version
            version_check = await asyncio.create_subprocess_exec(
                "yt-dlp", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            ver_stdout, _ = await version_check.communicate()
            if version_check.returncode == 0:
                new_version = ver_stdout.decode("utf-8").strip()
                logger.info("yt-dlp updated to %s", new_version)
                return {"success": True, "version": new_version}
            else:
                logger.info("yt-dlp updated (version check failed)")
                return {"success": True, "version": "unknown"}
        else:
            # Pip failed, try downloading the binary directly (works in Docker)
            logger.info("pip update failed, trying direct download...")
            result = await asyncio.create_subprocess_exec(
                "curl", "-L", "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp",
                "-o", "/usr/local/bin/yt-dlp",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await asyncio.wait_for(result.communicate(), timeout=60)

            if result.returncode == 0:
                # Make executable
                chmod_proc = await asyncio.create_subprocess_exec("chmod", "+x", "/usr/local/bin/yt-dlp")
                await chmod_proc.wait()

                # Get new version
                version_check = await asyncio.create_subprocess_exec(
                    "yt-dlp", "--version",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                ver_stdout, _ = await version_check.communicate()
                if version_check.returncode == 0:
                    new_version = ver_stdout.decode("utf-8").strip()
                    logger.info("yt-dlp updated to %s (via direct download)", new_version)
                    return {"success": True, "version": new_version}

            error_msg = f"Update failed: {output[:500]}" if result.returncode != 0 else "Update failed"
            logger.warning(error_msg)
            return {"success": False, "error": error_msg}

    except asyncio.TimeoutError:
        logger.warning("yt-dlp update timed out")
        return {"success": False, "error": "Update timed out"}
    except Exception as e:
        logger.exception("yt-dlp update error")
        return {"success": False, "error": str(e)}


# ── Static files (must be last) ──────────────────────────────────────────────
@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(Path(_static_dir) / "index.html", media_type="text/html", headers={"Cache-Control": "no-store"})
