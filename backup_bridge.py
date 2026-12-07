"""Container-side client for a narrowly scoped host backup worker."""
import asyncio
import json
import os
from pathlib import Path

SOCKET = Path(os.environ.get('STREAMREC_BACKUP_SOCKET','/backup-control/worker.sock'))
MAX_REQUEST = 16 * 1024 * 1024
MAX_RESPONSE = 20 * 1024 * 1024

async def call_backup(op, timeout=120, **payload):
    writer=None
    try:
        async with asyncio.timeout(timeout):
            request=json.dumps({'op':op,**payload},ensure_ascii=False,allow_nan=False).encode()+b'\n'
            if len(request)>MAX_REQUEST: raise ValueError('Backup request too large')
            reader,writer=await asyncio.open_unix_connection(str(SOCKET),limit=MAX_RESPONSE)
            writer.write(request);await writer.drain()
            line=await reader.readline()
            if not line.endswith(b'\n') or len(line)>MAX_RESPONSE: raise ValueError('Incomplete or oversized backup response')
            response=json.loads(line)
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
