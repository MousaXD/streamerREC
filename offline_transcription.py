"""Optional local whisper.cpp adapter. No installation, downloads, or cloud calls."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from transcript_tools import MAX_TRANSCRIPT_BYTES, parse_subtitles, validate_cues

MAX_PROBE_BYTES = 64 * 1024
CHUNK_SECONDS = 600
MAX_DURATION = 4 * 3600
MAX_JOB_SECONDS = 46000  # below the bridge's 47000-second request deadline
MAX_WAV_BYTES = CHUNK_SECONDS * 16000 * 2 + 65536
_FORMATS = 'mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav'


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _engine_paths(cli, model):
    """Check availability, not model authenticity or compatibility."""
    try:
        executable, weights = Path(cli).expanduser(), Path(model).expanduser()
        if not executable.is_absolute() or not weights.is_absolute():
            return None
        executable, weights = executable.resolve(strict=True), weights.resolve(strict=True)
        for path in (executable, weights):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or not os.access(path, os.R_OK):
                return None
        if not os.access(executable, os.X_OK):
            return None
        return str(executable), str(weights)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _runtime_available():
    # The host bridge runs on Linux. Fail closed rather than silently dropping
    # file-size limits or descriptor-pinned input on unsupported installations.
    return (sys.platform.startswith('linux') and Path('/proc/self/fd').is_dir()
            and all(shutil.which(tool) for tool in ('prlimit', 'ffmpeg', 'ffprobe')))


def configured_engine():
    cli = os.environ.get('STREAMREC_WHISPER_CLI', '')
    model = os.environ.get('STREAMREC_WHISPER_MODEL', '')
    return _engine_paths(cli, model) if cli and model and _runtime_available() else None


def _run(args, *, folder, deadline, timeout, file_limit, stdout=subprocess.DEVNULL, pass_fds=()):
    """Bound each tool's lifetime and output file size without preexec_fn.

    prlimit is an exec wrapper, safe to use from the threaded host worker.
    Tool diagnostics are deliberately discarded; never return private paths,
    model errors, or command lines through the bridge.
    """
    remaining = min(timeout, deadline-time.monotonic())
    if remaining <= 0:
        raise RuntimeError('Local transcription deadline exceeded')
    # The configured executable is operator-trusted. Do not pass the host's
    # rclone configuration, credentials, proxy variables or other environment.
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'LC_CTYPE') if key in os.environ}
    env.update(HOME=str(folder), TMPDIR=str(folder), XDG_CONFIG_HOME=str(folder))
    prefix = ['nice', '-n', '10'] if shutil.which('nice') else []
    proc = None
    try:
        proc = subprocess.Popen(
            ['prlimit', f'--fsize={file_limit}:{file_limit}', '--', *prefix, *args],
            cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=stdout,
            stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=pass_fds)
        if proc.wait(timeout=remaining):
            raise RuntimeError('Local transcription tool failed')
    except subprocess.TimeoutExpired:
        raise RuntimeError('Local transcription tool timed out') from None
    except OSError:
        raise RuntimeError('Local transcription tool unavailable') from None
    finally:
        if proc is not None and proc.poll() is None:
            # Terminate the whole process group on timeout or interruption.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def _read_output(path, limit):
    """Reject symlinks, FIFOs, oversized outputs and changing files."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit:
        raise RuntimeError('Invalid local transcription output')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if _signature(opened) != _signature(before) or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise RuntimeError('Local transcription output changed')
        payload = stream.read(limit+1)
        if (len(payload) != before.st_size or _signature(os.fstat(stream.fileno())) != _signature(before)
                or _signature(path.lstat()) != _signature(before)):
            raise RuntimeError('Local transcription output changed')
    return payload


def transcribe_file(media, language='auto', *, engine=None):
    if not isinstance(language, str) or not re.fullmatch(r'auto|[a-z]{2,3}', language):
        raise ValueError('Choose auto or a language code such as en or ar')
    if not _runtime_available():
        raise RuntimeError('Local transcription requires Linux, prlimit, FFmpeg and FFprobe')
    engine = configured_engine() if engine is None else _engine_paths(*engine)
    if not engine:
        raise RuntimeError('Local whisper.cpp executable and model are not configured')
    path = Path(media)
    fd = None
    try:
        before = path.lstat()
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or not stat.S_ISREG(before.st_mode) or before.st_size <= 0):
            raise ValueError('Local recording required')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if _signature(os.fstat(fd)) != _signature(before):
            raise RuntimeError('Recording changed during transcription')
        input_path = f'/proc/self/fd/{fd}'
        engine_signatures = [_signature(Path(name).lstat()) for name in engine]

        def check_inputs():
            if (_signature(path.lstat()) != _signature(before)
                    or _signature(os.fstat(fd)) != _signature(before)):
                raise RuntimeError('Recording changed during transcription')
            if [_signature(Path(name).lstat()) for name in engine] != engine_signatures:
                raise RuntimeError('Local transcription engine changed')

        deadline = time.monotonic() + MAX_JOB_SECONDS
        cues = []
        with tempfile.TemporaryDirectory(prefix='streamrec-transcribe-') as folder:
            root = Path(folder)
            probe_path = root/'probe.json'
            with probe_path.open('xb') as output:
                _run(['ffprobe', '-hide_banner', '-v', 'error', '-protocol_whitelist', 'file',
                      '-format_whitelist', _FORMATS, '-show_entries', 'format=duration',
                      '-of', 'json', '-i', input_path], folder=root, deadline=deadline, timeout=20,
                     file_limit=MAX_PROBE_BYTES+1, stdout=output, pass_fds=(fd,))
            try:
                value = json.loads(_read_output(probe_path, MAX_PROBE_BYTES))['format']['duration']
                duration = float(value) if type(value) in (str, int, float) else 0
            except (ValueError, TypeError, KeyError, OverflowError):
                raise RuntimeError('Recording duration could not be measured') from None
            if not 0 < duration <= MAX_DURATION:
                raise RuntimeError('Transcription requires a measured recording of at most four hours')
            check_inputs()
            for start in range(0, math.ceil(duration), CHUNK_SECONDS):
                seconds = min(CHUNK_SECONDS, duration-start)
                if seconds <= 0:
                    break
                check_inputs()
                if shutil.disk_usage(root).free < 256*1024*1024:
                    raise RuntimeError('Not enough temporary space for transcription')
                with tempfile.TemporaryDirectory(prefix='chunk-', dir=root) as chunk:
                    chunk = Path(chunk)
                    wav, out = chunk/'audio.wav', chunk/'result'
                    _run(['ffmpeg', '-nostdin', '-v', 'error', '-n', '-protocol_whitelist', 'file',
                          '-format_whitelist', _FORMATS, '-ss', str(start), '-i', input_path,
                          '-t', str(seconds), '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000',
                          '-c:a', 'pcm_s16le', '-threads', '1', str(wav)],
                         folder=chunk, deadline=deadline, timeout=120,
                         file_limit=MAX_WAV_BYTES, pass_fds=(fd,))
                    audio = wav.lstat()
                    if not stat.S_ISREG(audio.st_mode) or audio.st_nlink != 1 or not 44 < audio.st_size <= MAX_WAV_BYTES:
                        raise RuntimeError('Invalid extracted audio')
                    check_inputs()
                    _run([engine[0], '-m', engine[1], '-f', str(wav), '-l', language,
                          '-t', '2', '-ovtt', '-of', str(out), '-np'],
                         folder=chunk, deadline=deadline, timeout=1800,
                         file_limit=MAX_TRANSCRIPT_BYTES+1)
                    payload = _read_output(out.with_suffix('.vtt'), MAX_TRANSCRIPT_BYTES)
                    # Whisper may return a header-only file for silence.
                    try:
                        if payload.decode('utf-8-sig').strip() != 'WEBVTT':
                            for cue in parse_subtitles(payload, seconds):
                                if cue['start'] >= seconds:
                                    continue
                                begin, end = round(start+cue['start'], 3), round(start+min(seconds, cue['end']), 3)
                                if begin < end:
                                    cues.append({'start': begin, 'end': end, 'text': cue['text']})
                        cues = validate_cues(cues, duration)
                    except (ValueError, UnicodeError):
                        raise RuntimeError('Invalid local transcription subtitles') from None
                    check_inputs()
        return cues
    except OSError:
        raise RuntimeError('Local recording or transcription output unavailable') from None
    finally:
        if fd is not None:
            os.close(fd)
