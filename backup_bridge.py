"""Container-side client for a narrowly scoped host backup worker."""
import asyncio
import json
import math
import os
from pathlib import Path

SOCKET = Path(os.environ.get('STREAMREC_BACKUP_SOCKET','/backup-control/worker.sock'))
MAX_REQUEST = 16 * 1024 * 1024
MAX_RESPONSE = 20 * 1024 * 1024

def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate backup response field')
        result[key] = value
    return result

def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('Invalid backup response number')
    return number

async def call_backup(op, timeout=120, **payload):
    writer=None
    try:
        clock=asyncio.get_running_loop().time
        deadline=clock()+timeout
        async with asyncio.timeout_at(deadline):
            request=json.dumps({'op':op,**payload},ensure_ascii=False,allow_nan=False).encode()+b'\n'
            if len(request)>MAX_REQUEST: raise ValueError('Backup request too large')
            if clock()>=deadline: raise TimeoutError
            reader,writer=await asyncio.open_unix_connection(str(SOCKET),limit=MAX_RESPONSE)
            writer.write(request);await writer.drain()
            line=await reader.readline()
            if not line.endswith(b'\n') or len(line)>MAX_RESPONSE: raise ValueError('Incomplete or oversized backup response')
            response=json.loads(line,object_pairs_hook=_unique_fields,
                                parse_constant=_finite_float,parse_float=_finite_float)
            # asyncio timeout callbacks cannot run during synchronous JSON
            # parsing, even if a complete frame was received on time.
            if clock()>=deadline: raise TimeoutError
            if not isinstance(response,dict) or type(response.get('ok')) is not bool:
                raise ValueError('Invalid backup response')
            if not response['ok']:
                error=response.get('error')
                raise RuntimeError(error if isinstance(error,str) else 'Backup failed')
            return response
    except (OSError,ValueError,asyncio.TimeoutError,RecursionError):
        raise RuntimeError('Host backup worker is unavailable or timed out') from None
    finally:
        if writer:
            # close()/wait_closed() flushes pending output and can hang after
            # a timed-out drain, outside the request deadline. This one-shot
            # connection has no further useful data to send on any exit.
            writer.transport.abort()
