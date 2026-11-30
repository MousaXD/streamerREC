"""Bounded SRT/WebVTT import, validation and export; no external services."""
import re

MAX_TRANSCRIPT_BYTES = 1024 * 1024
MAX_CUES = 10000
_TIMESTAMP = r"(?:\d{1,3}:)?[0-5]\d:[0-5]\d[.,]\d{3}"
_TIMING = re.compile(rf"^({_TIMESTAMP})\s+-->\s+({_TIMESTAMP})(?:\s+.*)?$")


def _seconds(text):
    parts=text.replace(',','.').split(':')
    return round(sum(float(v)*60**i for i,v in enumerate(reversed(parts))),3)


def validate_cues(cues, duration=None):
    if not isinstance(cues,list) or len(cues)>MAX_CUES:
        raise ValueError("Too many subtitle cues")
    size=0
    previous=-1
    result=[]
    for cue in cues:
        if not isinstance(cue,dict) or set(cue)!={'start','end','text'}:
            raise ValueError("Invalid subtitle cue")
        start,end,text=cue['start'],cue['end'],cue['text']
        if (type(start) not in (float,int) or type(end) not in (float,int)
                or not 0<=start<end<=100*365*86400
                or duration is not None and end>duration+2):
            raise ValueError("Invalid subtitle timestamps")
        start,end=round(start,3),round(end,3)
        if start<previous or start>=end:
            raise ValueError("Invalid subtitle timestamps")
        if (not isinstance(text,str) or not text.strip() or len(text)>4000
                or any(ord(c)<32 and c not in '\n\t' for c in text) or '\x7f' in text):
            raise ValueError("Invalid subtitle text")
        size+=len(text.encode('utf-8'))+64
        if size>MAX_TRANSCRIPT_BYTES:
            raise ValueError("Subtitle data exceeds 1 MiB")
        previous=start
        result.append({'start':start,'end':end,'text':text})
    return result


def parse_subtitles(data, duration=None):
    if not isinstance(data,bytes) or len(data)>MAX_TRANSCRIPT_BYTES:
        raise ValueError("Subtitle file exceeds 1 MiB")
    text=data.decode('utf-8-sig').replace('\r\n','\n').replace('\r','\n').strip()
    lines=text.split('\n')
    if lines and lines[0].startswith('WEBVTT'):
        lines=lines[1:]
        # The header may contain metadata; do not interpret it.
        first=0
        while first<len(lines) and lines[first].strip() and '-->' not in lines[first]:
            first+=1
        lines=lines[first:]
    blocks=re.split(r'\n[ \t]*\n','\n'.join(lines).strip())
    cues=[]
    for block in blocks:
        rows=block.splitlines()
        if not rows or not block.strip():
            continue
        if rows[0].startswith(('NOTE ','STYLE','REGION')) or rows[0]=='NOTE':
            continue
        timing=next((i for i,row in enumerate(rows[:2]) if _TIMING.fullmatch(row.strip())),None)
        if timing is None:
            raise ValueError("Expected an SRT or WebVTT timing line")
        start,end=_TIMING.fullmatch(rows[timing].strip()).groups()
        caption='\n'.join(rows[timing+1:]).strip()
        # The application treats captions as text, not markup or script.
        if caption:
            cues.append({'start':_seconds(start),'end':_seconds(end),'text':caption})
            if len(cues)>MAX_CUES:
                raise ValueError("Too many subtitle cues")
    if not cues:
        raise ValueError("No subtitle cues found")
    return validate_cues(cues,duration)


def _timestamp(seconds):
    ms=round(seconds*1000)
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02}.{ms%1000:03}"


def render_vtt(cues):
    # Escape WebVTT markup so user-provided text cannot become tags.
    from html import escape
    return 'WEBVTT\n\n'+''.join(
        f"{_timestamp(c['start'])} --> {_timestamp(c['end'])}\n{escape(c['text'],quote=False)}\n\n"
        for c in validate_cues(cues))
