"""Public Euler Stream WebSocket adapter. No TikTok session data is accepted."""
import asyncio
import json
import logging
import os
import re
import stat
import time
from pathlib import Path
from urllib.parse import urlencode

from engagement import METRICS, MAX_COUNT
from websockets.asyncio.client import connect

KEY_FILE = Path('/backup-control/euler.key')
WINDOW = 15
MAX_SEEN = 50000
MAX_FRAME = 1024 * 1024

def read_key(path=KEY_FILE):
    try:
        # Fixed read-only mount; reject symlinks, FIFOs, oversized secrets.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o007 or info.st_size > 513:
                return None
            key = stream.read(513).decode('ascii').strip()
        return key if re.fullmatch(r'[A-Za-z0-9_.~-]{8,512}', key) else None
    except (OSError, UnicodeError):
        return None

class NoRedirect(connect):
    def process_redirect(self, exc):
        return exc

def _number(value, maximum=MAX_COUNT):
    if type(value) is str and re.fullmatch(r'[0-9]{1,30}',value):
        value=int(value)
    return value if type(value) is int and 0<value<=maximum else None

class Accumulator:
    """Conservative v2 schema parser. Count only room-matched provider events
    with stable message IDs and fresh event timestamps. No user identities,
    comment content, provider payloads or secrets enter persisted records.
    """
    def __init__(self, room, media_start, connected_at, seen=None):
        self.room=str(room)
        self.media_start=media_start
        self.connected_at=connected_at
        self.seen=seen if seen is not None else {}
        self.buckets={}
        self.verified=False
        self.committed_end=0

    def frame(self, raw, now):
        data=json.loads(raw)
        messages=data.get('messages') if isinstance(data,dict) else None
        if not isinstance(messages,list) or len(messages)>5000:
            return
        for event in messages:
            if not isinstance(event,dict) or not isinstance(event.get('data'),dict):
                continue
            kind,payload=event.get('type'),event['data']
            if kind=='workerInfo':
                if payload.get('isLoggedIn') is True:
                    raise ValueError('Unexpected authenticated TikTok session')
                if payload.get('schemaVersion') not in (None,'v2'):
                    raise ValueError('Unexpected event schema')
            if kind=='room.status':
                room=payload.get('roomId')
                if room and str(room)!=self.room:
                    raise ValueError('Room changed')
                if payload.get('state') in ('reconnecting','offline','ended','error'):
                    raise ValueError('Event connection no longer continuous')
            if kind in ('tiktok.disconnect','decodeError'):
                raise ValueError('Event stream interrupted')
            if kind not in ('WebcastChatMessage','WebcastLikeMessage','WebcastGiftMessage','WebcastSocialMessage'):
                continue
            common=payload.get('common')
            if not isinstance(common,dict):
                continue
            if str(common.get('roomId'))!=self.room:
                if common.get('roomId') not in (None,'','0'):
                    raise ValueError('Room changed')
                continue
            msg=common.get('msgId')
            if not isinstance(msg,str) or not re.fullmatch(r'[1-9][0-9]{0,29}',msg):
                continue
            stamp=_number(common.get('createTime'),10**15)
            if stamp is None:
                continue
            if stamp>=10**12:
                stamp/=1000
            # Ignore initial history and delayed/replayed messages.
            if stamp<self.connected_at-1 or stamp<now-30 or stamp>now+2 or stamp<self.media_start:
                continue
            self.verified=True
            metric,count,group=None,None,None
            if kind=='WebcastChatMessage':
                metric,count='comments',1
            elif kind=='WebcastLikeMessage':
                metric,count='likes',_number(payload.get('likeCount'))
            elif kind=='WebcastGiftMessage':
                gift=payload.get('giftDetails')
                if not isinstance(gift,dict) or type(gift.get('giftType')) is not int or gift['giftType']<=0:
                    continue
                combo=gift['giftType']==1 or gift.get('combo') is True
                if combo:
                    if payload.get('repeatEnd')!=1 or type(payload.get('repeatEnd')) is not int:
                        continue
                    group=payload.get('groupId')
                    if not isinstance(group,str) or not re.fullmatch(r'[1-9][0-9]{0,29}',group):
                        continue
                metric,count='gifts',_number(payload.get('repeatCount'))
            elif kind=='WebcastSocialMessage':
                # The v2 schema provides explicit action and shareCount.
                action=payload.get('action')
                if action=='1':
                    metric,count='follows',1
                elif action in ('2','3','4','5'):
                    metric,count='shares',_number(payload.get('shareCount'))
            if metric is None or count is None:
                continue
            self.accept_count(metric,count,msg,stamp,now,group)

    def accept_count(self,metric,count,msg,stamp,now,group=None):
        """Shared count accumulator; caller validates the event schema and room."""
        if metric not in METRICS or type(count) is not int or not 0<count<=MAX_COUNT:
            return
        if stamp<self.connected_at-1 or stamp<now-30 or stamp>now+2 or stamp<self.media_start:
            return
        self.verified=True
        ids=[('msg',msg)]
        if group:
            ids.append(('gift',group))
        if any(i in self.seen for i in ids):
            return
        if len(self.seen)+len(ids)>MAX_SEEN:
            raise ValueError('Event deduplication capacity reached')
        for i in ids:
            self.seen[i]=now
        start=int((stamp-self.media_start)//WINDOW)*WINDOW
        if start<self.committed_end or self.media_start+start<self.connected_at:
            return
        row=self.buckets.setdefault(start,{m:None for m in METRICS})
        total=(row[metric] or 0)+count
        if total>MAX_COUNT:
            raise ValueError('Invalid event volume')
        row[metric]=total

    def drain(self, elapsed, previous_end):
        rows=[]
        for start in sorted(list(self.buckets)):
            # Wait for delayed events; only save fully captured intervals.
            if start+WINDOW>elapsed-30:
                continue
            values=self.buckets.pop(start)
            if start>=previous_end:
                rows.append(dict(start=start,end=start+WINDOW,room_id=self.room,**values))
        if rows:
            self.committed_end=rows[-1]['end']
        return rows

    def prune(self, now):
        for key,stamp in list(self.seen.items()):
            if now-stamp>180:
                del self.seen[key]

async def collect(handle, room, media_start, key, proxy, current, save, status, seen):
    """Single attempt. Caller manages bounded retry/backoff; never follows redirects."""
    if not re.fullmatch(r'[A-Za-z0-9_.]{1,64}',handle):
        raise ValueError('Invalid public handle')
    # Public handle and Euler API key only. No TikTok cookies/sessionId.
    uri='wss://ws.eulerstream.com/?'+urlencode({
        'uniqueId':handle,'apiKey':key,'features.schemaVersion':'v2','schemaVersion':'v2',
        'features.bundleEvents':'true','features.rawMessages':'false',
        'features.syntheticPresence':'false','features.enableTranscription':'false'})
    logger=logging.getLogger('streamrec.euler.transport')
    logger.disabled=True  # websocket exceptions may contain the key-bearing URL
    status('connecting')
    async with NoRedirect(uri,proxy=proxy or None,open_timeout=10,close_timeout=3,
                          ping_interval=20,ping_timeout=15,max_size=MAX_FRAME,max_queue=8,
                          compression=None,logger=logger) as ws:
        acc=Accumulator(room,media_start,time.time(),seen)
        status('waiting_for_room_events')
        last_frame=time.monotonic()
        while True:
            state=current()
            if state is None:
                return
            try:
                raw=await asyncio.wait_for(ws.recv(),timeout=5)
            except asyncio.TimeoutError:
                if time.monotonic()-last_frame>60:
                    return
            else:
                last_frame=time.monotonic()
                acc.frame(raw,time.time())
                if acc.verified:
                    status('receiving')
            state=current()
            if state is None:
                return
            elapsed,previous=state
            rows=acc.drain(elapsed,previous)
            if rows:
                save(rows)
            acc.prune(time.time())
