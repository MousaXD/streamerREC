"""Container-side client for a narrowly scoped host backup worker."""
import asyncio
import json
import math
import os
import random
from pathlib import Path

SOCKET = Path(os.environ.get('STREAMREC_BACKUP_SOCKET','/backup-control/worker.sock'))
MAX_REQUEST = 16 * 1024 * 1024
MAX_RESPONSE = 20 * 1024 * 1024

# Diagnostics only: never treat a failure frame as proof of remote absence
# or use these categories to authorize replacement, playback or cleanup.
_FAILURES = {
    'busy': ('The backup worker is busy.', True, 'Wait for the current operation.'),
    'worker_unavailable': ('The backup worker is unavailable.', True, 'Check the worker service and socket.'),
    'reply_uncertain': ('No complete backup reply arrived; publication is uncertain.', True, 'Recheck the same immutable objects before retrying.'),
    'timeout': ('The backup operation timed out.', True, 'Check worker and destination activity, then retry.'),
    'destination_changed': ('The approved destination identity could not be confirmed.', True, 'Unlock or reconnect the approved destination and recheck its identity.'),
    'destination_io': ('Storage did not complete a backup operation.', True, 'Check storage availability and worker service logs.'),
    'no_space': ('Storage quota or free space prevented the operation.', True, 'Check available space and provider quota without removing the sole copy.'),
    'permission': ('The worker could not access storage for this operation.', False, 'Check authorized mount access and storage permissions.'),
    'media_missing': ('Video not found at the saved backup path.', True, 'Check the original vault and cloud trash. Keep the receipt and any local copy.'),
    'object_missing': ('A required object was not observed.', True, 'Check both approved media and sidecar paths without assuming deletion.'),
    'metadata_invalid': ('The stored metadata could not be verified.', False, 'Inspect the sidecar and retry explicitly after reconciliation.'),
    'media_unverified': ('The media failed its required evidence check.', False, 'Verify the exact object and receipt; retain existing copies.'),
    'immutable_conflict': ('An existing immutable object did not verify.', False, 'Inspect the conflicting object without overwriting or removing it.'),
    'invalid_request': ('The worker rejected an invalid backup request or receipt.', False, 'Check the saved receipt and recorder/worker compatibility.'),
    'review_required': ('Backup authorization or recording evidence requires review.', False, 'Reconcile the recording and its saved evidence before retrying.'),
    'unexpected': ('The backup operation did not complete.', True, 'Inspect worker status and existing evidence before retrying.'),
}
_STAGES = {
    'sync': 'copy', 'sync_reuse': 'copy', 'sync_fast': 'copy', 'replicate': 'replication',
    'sync_metadata': 'metadata', 'sync_metadata_fast': 'metadata', 'check_metadata': 'metadata',
    'check_local': 'source', 'verify': 'verification', 'check_fast': 'verification',
    'check': 'verification', 'evict': 'cleanup', 'restore': 'restore', 'discard_stage': 'restore',
    'recover': 'recovery', 'catalog': 'catalog', 'catalog_record': 'recovery',
    'catalog_record_fast': 'recovery', 'validate': 'destination',
    'worker_status': 'worker', 'ping': 'worker',
}
RETRY_LIMIT = 5


class BackupOperationError(RuntimeError):
    """Legacy-compatible exception carrying bounded transport diagnostics."""

    def __init__(self, text, code, operation):
        super().__init__(text)
        self.code = code
        self.operation = operation


def backup_failure_details(exc, action):
    """Return sanitized diagnostics even for older workers and local guards."""
    if isinstance(exc, BackupOperationError) and isinstance(exc.code, str) and exc.code in _FAILURES:
        code = exc.code
    else:
        message = str(exc).lower() if isinstance(exc, RuntimeError) else ''
        if message.startswith(('backup worker busy', 'backup transfer already running', 'backup command capacity busy')):
            code = 'busy'
        elif message.startswith('host backup worker is unavailable or timed out'):
            code = 'worker_unavailable'
        elif 'destination filesystem changed' in message or 'vault marker' in message:
            code = 'destination_changed'
        elif 'timed out' in message:
            code = 'timeout'
        elif 'requires reconciliation' in message or 'manual review' in message:
            code = 'review_required'
        elif 'could not be verified' in message or 'failed verification' in message:
            code = 'media_unverified'
        else:
            code = 'unexpected'
    reason, retryable, next_action = _FAILURES[code]
    return {'code': code, 'stage': _STAGES.get(getattr(exc, 'operation', action), 'operation'),
            'retryable': retryable, 'reason': reason, 'next_action': next_action}


def backup_retry_state(previous, details, *, key, now, interval, jitter=None):
    """Five attempts per destination/evidence generation, bounded full history."""
    previous = previous if isinstance(previous, dict) and previous.get('key') == key else {}
    old_attempts = previous.get('attempts', 0)
    attempts = min(RETRY_LIMIT, max(0, old_attempts) + 1) if type(old_attempts) is int else 1
    # Bounded below and above including operator interval and jitter.
    base = min(1800, max(60, interval))
    delay = min(21600, base * 2 ** (attempts - 1))
    spread = random.uniform(.8, 1.2) if jitter is None else jitter
    retry_at = now + min(21600, delay * spread) if details['retryable'] and attempts < RETRY_LIMIT else None
    previous_history = previous.get('history')
    history = [event for event in previous_history[-3:] if isinstance(event, dict)] if isinstance(previous_history, list) else []
    return {'key': key, 'attempts': attempts, 'retry_at': retry_at,
            'history': [*history, {'at': now, **details}]}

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
    sent=False
    try:
        clock=asyncio.get_running_loop().time
        deadline=clock()+timeout
        async with asyncio.timeout_at(deadline):
            request=json.dumps({'op':op,**payload},ensure_ascii=False,allow_nan=False).encode()+b'\n'
            if len(request)>MAX_REQUEST: raise ValueError('Backup request too large')
            if clock()>=deadline: raise TimeoutError
            reader,writer=await asyncio.open_unix_connection(str(SOCKET),limit=MAX_RESPONSE)
            sent=True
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
                code=response.get('error_code')
                raise BackupOperationError(error if isinstance(error,str) else 'Backup failed', code, op)
            return response
    except (OSError,ValueError,asyncio.TimeoutError,RecursionError) as exc:
        code = 'reply_uncertain' if sent else ('invalid_request' if isinstance(exc, (ValueError, RecursionError)) else 'worker_unavailable')
        raise BackupOperationError('Host backup worker is unavailable or timed out', code, op) from None
    finally:
        if writer:
            # close()/wait_closed() flushes pending output and can hang after
            # a timed-out drain, outside the request deadline. This one-shot
            # connection has no further useful data to send on any exit.
            writer.transport.abort()
