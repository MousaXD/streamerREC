"""Optional local whisper.cpp adapter. No installation, downloads, or cloud calls."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from transcript_tools import MAX_TRANSCRIPT_BYTES, parse_subtitles, validate_cues


def configured_engine():
    cli=os.environ.get('STREAMREC_WHISPER_CLI','')
    model=os.environ.get('STREAMREC_WHISPER_MODEL','')
    if not cli or not model:
        return None
    executable=Path(cli).expanduser()
    weights=Path(model).expanduser()
    if not executable.is_absolute() or not weights.is_absolute() or not executable.is_file() or not os.access(executable,os.X_OK) or not weights.is_file():
        return None
    return str(executable.resolve()),str(weights.resolve())


def transcribe_file(media, language='auto', *, engine=None):
    engine=engine or configured_engine()
    if not engine:
        raise RuntimeError("Local whisper.cpp executable and model are not configured")
    if not isinstance(language,str) or not re.fullmatch(r'auto|[a-z]{2,3}',language):
        raise ValueError("Choose auto or a language code such as en or ar")
    path=Path(media)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Local recording required")
    probe=subprocess.run(['ffprobe','-v','error','-protocol_whitelist','file',
        '-format_whitelist','mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav',
        '-show_entries','format=duration','-of','json',str(path)],
        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=20,check=True)
    duration=float(json.loads(probe.stdout)['format']['duration'])
    if not math.isfinite(duration) or not 0<duration<=4*3600:
        raise RuntimeError("Transcription requires a measured recording of at most four hours")
    before=path.stat()
    cues=[]
    with tempfile.TemporaryDirectory(prefix='streamrec-transcribe-') as folder:
        root=Path(folder)
        if shutil.disk_usage(root).free<256*1024*1024:
            raise RuntimeError("Not enough temporary space for transcription")
        for start in range(0,math.ceil(duration),600):
            seconds=min(600,duration-start)
            if seconds<=0:break
            wav=root/'audio.wav';out=root/'result'
            prefix=['nice','-n','10'] if shutil.which('nice') else []
            subprocess.run([*prefix,'ffmpeg','-nostdin','-v','error','-n','-protocol_whitelist','file',
                '-format_whitelist','mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav',
                '-ss',str(start),'-i',str(path),'-t',str(seconds),'-map','0:a:0',
                '-vn','-ac','1','-ar','16000','-c:a','pcm_s16le','-threads','1',str(wav)],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=120,check=True)
            subprocess.run([*prefix,engine[0],'-m',engine[1],'-f',str(wav),'-l',language,
                '-t','2','-ovtt','-of',str(out),'-np'],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=1800,check=True)
            vtt=out.with_suffix('.vtt')
            with vtt.open('rb') as stream:
                payload=stream.read(MAX_TRANSCRIPT_BYTES+1)
            # Whisper may return a header-only file for silence.
            if payload.decode('utf-8-sig').strip()!='WEBVTT':
                for cue in parse_subtitles(payload,seconds):
                    if cue['start']>=seconds:continue
                    cues.append({'start':round(start+cue['start'],3),
                                 'end':round(start+min(seconds,cue['end']),3),'text':cue['text']})
            cues=validate_cues(cues,duration)
            wav.unlink();vtt.unlink()
    after=path.stat()
    if (before.st_ino,before.st_size,before.st_mtime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns):
        raise RuntimeError("Recording changed during transcription")
    return cues
