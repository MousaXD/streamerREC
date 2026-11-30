"""Container-side client for a narrowly scoped host backup worker."""
import asyncio
import json
import os
from pathlib import Path

SOCKET = Path(os.environ.get('STREAMREC_BACKUP_SOCKET','/backup-control/worker.sock'))

async def call_backup(op, timeout=120, **payload):
    writer=None
    try:
        async with asyncio.timeout(timeout):
            reader,writer=await asyncio.open_unix_connection(str(SOCKET),limit=20*1024*1024)
            writer.write(json.dumps({'op':op,**payload},ensure_ascii=False).encode()+b'\n');await writer.drain()
            response=json.loads(await reader.readline())
            if not response.get('ok'): raise RuntimeError(response.get('error','Backup failed'))
            return response
    except (OSError,ValueError,asyncio.TimeoutError):
        raise RuntimeError('Host backup worker is unavailable or timed out') from None
    finally:
        if writer:
            writer.close()
            try:await writer.wait_closed()
            except OSError:pass
