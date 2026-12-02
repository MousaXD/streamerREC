"""Client of the isolated, authenticated local engagement broker.

The broker receives public TikTok guest events. StreamRec receives only
validated counts and ephemeral deduplication IDs, never session cookies.
An explicitly requested v2 stream also carries bounded public comment text,
cumulative-like measurements and a provisional room-user wire gauge;
v1 remains strictly count-only.
"""
import asyncio
import hashlib
import json
import re
import time
from pathlib import Path

from engagement import MAX_COUNT, METRICS
from chat_replay import validate_chat
from euler_events import Accumulator, read_key as read_private_key, _number, MAX_FRAME, WINDOW

KEY_FILE = Path('/backup-control/local-signer.key')
ENDPOINT = 'http://local-signer:18081/v1/engagement'
READY_ENDPOINT = 'http://local-signer:18081/readyz'
FIELDS = {'room_id','msg_id','timestamp','metric','count','group_id'}
MAX_RESPONSE_HEADERS = 16 * 1024
REFUSAL_STATUSES = (401, 403, 429)


class BrokerRefusal(RuntimeError):
    """Explicit local broker refusal; not proof of an upstream provider refusal."""
    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__(f'Local broker refused the request (HTTP {status_code})')


async def _require_stream_response(reader):
    """Validate the HTTP response before accepting any engagement bytes.

    curl includes response headers on stdout but still handles HTTP body framing.
    Only the numeric status is exposed; never log headers, reasons or error bodies.
    """
    line = await reader.readline()
    match = re.fullmatch(rb'HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?\r\n', line)
    if not match or len(line) > MAX_RESPONSE_HEADERS:
        raise RuntimeError('Invalid local broker HTTP response')
    code = int(match.group(1))
    if code in REFUSAL_STATUSES:
        raise BrokerRefusal(code)
    if code != 200:
        raise RuntimeError('Local broker HTTP request unavailable')
    total = len(line)
    content_types = []
    while True:
        line = await reader.readline()
        total += len(line)
        if total > MAX_RESPONSE_HEADERS or not line.endswith(b'\r\n'):
            raise RuntimeError('Invalid local broker HTTP headers')
        if line == b'\r\n':
            break
        name, sep, value = line[:-2].partition(b':')
        if not sep or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise RuntimeError('Invalid local broker HTTP headers')
        if name.lower() == b'content-type':
            content_types.append(value.strip().split(b';', 1)[0].strip().lower())
    if content_types != [b'application/x-ndjson']:
        raise RuntimeError('Invalid local broker stream content type')


def read_key(path=KEY_FILE):
    key=read_private_key(path)
    return key if key and re.fullmatch(r'[0-9a-f]{64}',key) else None


async def probe_readiness():
    """Bounded local GET. /readyz reports startup readiness, not provider access.

    No credentials, redirects, provider requests or admission side effects.
    A malformed or oversize reply is unavailable, never proof of readiness.
    """
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            'curl', '-q', '--silent', '--noproxy', '*', '--proto', '=http',
            '--connect-timeout', '1', '--max-time', '2', '--max-filesize', '1024',
            '--write-out', '\n%{http_code}', '--', READY_ENDPOINT,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        async def bounded_response():
            try:
                await proc.stdout.readexactly(2048)
            except asyncio.IncompleteReadError as exc:
                return exc.partial, await proc.wait()
            raise ValueError('Oversize readiness response')
        data, code = await asyncio.wait_for(bounded_response(), 3)
        body, separator, status = data.rpartition(b'\n')
        if code or not separator:
            return 'unavailable'
        if status == b'503':
            return 'not_ready'
        if status == b'200':
            try:
                if json.loads(body) == {'status': 'ok'}:
                    return 'startup_ready'
            except ValueError:
                pass
        if re.fullmatch(rb'[1-5][0-9]{2}', status):
            return 'unexpected_response'
    except (OSError, ValueError, asyncio.TimeoutError):
        pass
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
    return 'unavailable'


class SignerAccumulator(Accumulator):
    def __init__(self, room, media_start, connected_at, seen=None, *, details=False, journal=False):
        super().__init__(room, media_start, connected_at, seen)
        self.details = details
        self.journal = journal and details
        self.pending_details = {}
        self.pending_gauges = {}
        self.gauge_committed_end = 0

    def _journal_row(self, metric, count, msg, group, seconds):
        identity = ('gift',group) if group else ('msg',msg)
        key=hashlib.sha256((self.room+':'+identity[0]+':'+identity[1]).encode('ascii')).hexdigest()
        return {'event_key':key,'room_id':self.room,'seconds':seconds,'metric':metric,'count':count}

    def frame(self,raw,now):
        rows=json.loads(raw)
        if not isinstance(rows,list) or len(rows)>8192:
            raise ValueError('Invalid broker batch')
        events=[]
        details={}
        first_rows={}
        gauges={}
        for row in rows:
            if (not isinstance(row,dict) or not FIELDS.issubset(row)
                    or set(row)-FIELDS-({'comment_text','total_likes','gift_kind'} if self.details else set())):
                raise ValueError('Invalid broker event')
            if row['room_id']!=self.room:
                raise ValueError('Room changed')
            msg,group,metric,count=row['msg_id'],row['group_id'],row['metric'],row['count']
            gauge=self.details and metric=='room_user_total'
            if (not isinstance(msg,str) or not re.fullmatch(r'[1-9][0-9]{0,29}',msg)
                or (metric not in METRICS and not gauge) or type(count) is not int
                or not (0 if gauge else 1)<=count<=MAX_COUNT):
                raise ValueError('Invalid broker count')
            if metric=='gifts':
                if 'gift_kind' in row:
                    if row['gift_kind']!='standalone' or group is not None or count!=1:
                        raise ValueError('Invalid standalone gift')
                elif not isinstance(group,str) or not re.fullmatch(r'[1-9][0-9]{0,29}',group):
                    raise ValueError('Missing gift streak identity')
            elif 'gift_kind' in row or group is not None or (metric in ('comments','shares','follows') and count!=1):
                raise ValueError('Invalid broker event units')
            stamp=_number(row['timestamp'],10**15)
            if stamp is None:
                raise ValueError('Invalid broker timestamp')
            if stamp>=10**12:
                stamp/=1000
            if self.details:
                previous=first_rows.setdefault(msg,row)
                if previous!=row:
                    raise ValueError('Conflicting broker message')
            if gauge:
                if group is not None or set(row)!=FIELDS:
                    raise ValueError('Invalid room-user measurement')
                seconds=round(stamp-self.media_start,3)
                if stamp>=now-30 and stamp<=now+2 and stamp>=self.media_start:
                    start=int((stamp-self.media_start)//WINDOW)*WINDOW
                    if start>=self.gauge_committed_end and self.media_start+start>=self.connected_at:
                        key=('msg',msg)
                        value={'seconds':seconds,'room_user_total':count}
                        if self.journal:
                            value['journal_event']=self._journal_row(metric,count,msg,None,seconds)
                        previous=self.pending_gauges.get(key)
                        if previous is not None and previous!=value:
                            raise ValueError('Conflicting room-user measurement')
                        if key not in self.pending and key not in self.seen:
                            gauges[key]=value
                continue
            detail={}
            if 'comment_text' in row:
                text=row['comment_text']
                if metric!='comments':
                    raise ValueError('Unexpected broker comment text')
                validate_chat([{'seconds':0,'text':text}],1)
                detail['text']=text
            if 'total_likes' in row:
                total=row['total_likes']
                if metric!='likes' or type(total) is not int or not 0<total<=10**12:
                    raise ValueError('Invalid broker cumulative likes')
                detail['total']=total
            if self.journal:
                detail['journal_event']=self._journal_row(metric,count,msg,group,round(stamp-self.media_start,3))
            if detail:
                detail['seconds']=round(stamp-self.media_start,3)
                # The first eligible event wins, as for count deduplication.
                details.setdefault(('msg',msg),detail)
            events.append((metric,count,msg,stamp,group))
        # The pinned broker emits [] after filtering a decoded upstream batch.
        # That proves transport activity, not a fresh room-matched observation.
        if len(self.pending_gauges.keys()|gauges.keys())>2048:
            raise ValueError('Room-user pending capacity reached')
        if any(('msg',msg) in self.pending_gauges for _,_,msg,_,_ in events):
            raise ValueError('Conflicting broker metric')
        old=set(self.pending)
        confirmed=self.accept_batch(events,now)
        self.pending_gauges.update(gauges)
        if gauges:
            self.verified=True
        for key in self.pending.keys()-old:
            if key in details:
                self.pending_details[key]=details[key]
        return confirmed or bool(gauges)

    def drain(self, elapsed, previous_end, save=None, save_details=None):
        # Gauges are not additive events and must never create count windows
        # or synthetic zero metrics. Persist them with any mature count rows.
        mature={k:v for k,v in self.pending_gauges.items()
                if (int(v['seconds']//WINDOW)+1)*WINDOW<=elapsed-30}
        attempted=False
        saved=False
        def commit(rows):
            nonlocal attempted,saved
            attempted=True
            if save_details is None:
                return save(rows) if save else True
            starts={r['start'] for r in rows}
            details=[self.pending_details[k] for k,(start,_) in self.pending.items()
                     if start in starts and k in self.pending_details]
            details.extend(mature.values())
            details.sort(key=lambda d:d['seconds'])
            saved=save_details(rows,details) is not False
            return saved
        rows=super().drain(elapsed,previous_end,commit)
        if mature and save_details is not None and not attempted:
            saved=save_details([],sorted(mature.values(),key=lambda d:d['seconds'])) is not False
        if mature and saved:
            self.gauge_committed_end=max(self.gauge_committed_end,
                max((int(v['seconds']//WINDOW)+1)*WINDOW for v in mature.values()))
            for key in mature:
                self.pending_gauges.pop(key,None)
        self.pending_details={k:v for k,v in self.pending_details.items() if k in self.pending}
        return rows


async def collect(handle,room,media_start,key,current,save,status,seen,accepted=None,save_details=None):
    """One bounded public-room connection, no direct or external fallback.

    curl handles HTTP framing. The local bearer key is passed on stdin, not
    argv, environment, logs, or the URL. The endpoint is fixed.
    """
    if (not re.fullmatch(r'[A-Za-z0-9_.]{1,64}',handle)
        or not re.fullmatch(r'[1-9][0-9]{0,29}',str(room))
        or not re.fullmatch(r'[0-9a-f]{64}',key)):
        raise ValueError('Invalid local broker configuration')
    status('connecting')
    proc=await asyncio.create_subprocess_exec(
        'curl','-q','--silent','--include','--http1.1','--no-buffer','--noproxy','*',
        '--proto','=http','--connect-timeout','5','--speed-time','70',
        '--speed-limit','1','--header','@-','--header','Content-Type: application/json',
        '--header','Expect:',
        *(['--header','X-Streamrec-Event-Schema: 2'] if save_details is not None else []),
        '--data-binary',json.dumps({'uniqueId':handle,'roomId':str(room)}),
        '--',ENDPOINT,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,limit=MAX_FRAME+1)
    try:
        proc.stdin.write(('Authorization: Bearer '+key+'\n').encode('ascii'))
        await proc.stdin.drain()
        proc.stdin.close()
        last_frame=time.monotonic()
        await asyncio.wait_for(_require_stream_response(proc.stdout), timeout=75)
        status('waiting_for_room_events')
        acc=None
        confirmed_at=None
        while current() is not None:
            try:
                raw=await asyncio.wait_for(proc.stdout.readline(),timeout=5)
            except asyncio.TimeoutError:
                pass
            else:
                if not raw:
                    if await proc.wait()!=0:
                        raise RuntimeError('Local broker connection unavailable')
                    return
                if time.monotonic()-last_frame>75:
                    raise RuntimeError('Local broker timed out')
                # Broker limits the JSON payload before adding its newline.
                if len(raw)>MAX_FRAME+1:
                    raise ValueError('Broker batch exceeds limit')
                if not raw.endswith(b'\n'):
                    raise ValueError('Incomplete broker batch')
                now=time.time()
                candidate=acc
                if candidate is None:
                    # Do not treat connection setup or the initial partial window
                    # as measured time.
                    candidate=SignerAccumulator(room,media_start,now,seen,details=save_details is not None,
                                                journal=save_details is not None)
                pending_before=len(candidate.pending)+len(candidate.pending_gauges)
                confirmed=candidate.frame(raw,now)
                # A syntactically valid filtered batch keeps the transport
                # alive even during a quiet room; it never matures windows.
                last_frame=time.monotonic()
                if confirmed:
                    acc=candidate
                    confirmed_at=now
                    if acc.verified:
                        status('receiving')
                    # Only newly staged, deduplicated events qualify. Empty,
                    # stale, replayed or initial partial-window frames do not.
                    if accepted is not None and len(acc.pending)+len(acc.pending_gauges)>pending_before and current() is not None:
                        accepted(now)
            if time.monotonic()-last_frame>75:
                raise RuntimeError('Local broker timed out')
            state=current()
            if state is None:
                return
            if acc:
                elapsed,previous=state
                # A read timeout is not evidence that the broker is still
                # delivering events. Only mature windows through the last
                # complete frame, even if the recording has advanced.
                acc.drain(min(elapsed,confirmed_at-media_start),previous,save,save_details)
    finally:
        if proc.returncode is None:
            async def reap():
                # A rejected HTTP response may already have filled the pipe.
                # Discard bytes without parsing or retaining the error body.
                while await proc.stdout.read(65536):
                    pass
                await proc.wait()
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(reap(),timeout=3)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await reap()
