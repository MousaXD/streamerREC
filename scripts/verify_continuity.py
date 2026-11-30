"""Compare two private, verified deployment snapshots without emitting IDs or data."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

try:
    from .snapshot_database import _read_only, _summary
except ImportError:
    from snapshot_database import _read_only, _summary


def receipt_identity(receipt):
    if not isinstance(receipt, dict):
        raise ValueError('Invalid receipt')
    # Changes to verification timestamps and local file signatures are allowed;
    # changes to any remote locator, digest or size must be investigated.
    keys=('destination','destination_identity','media','metadata','md5','bytes','metadata_md5','metadata_bytes')
    if not isinstance(receipt.get('media'),str) or not isinstance(receipt.get('md5'),str):
        raise ValueError('Incomplete receipt')
    return json.dumps([receipt.get(k) for k in keys],sort_keys=True,separators=(',',':'),allow_nan=False)


def receipts(record):
    result=set()
    primary=record.get('backup')
    if primary:
        result.add(receipt_identity(primary))
    copies=record.get('backup_copies',[])
    if not isinstance(copies,list):
        raise ValueError('Invalid receipt list')
    for copy in copies:
        result.add(receipt_identity(copy))
    return result


def read_snapshot(path):
    with closing(_read_only(Path(path))) as db:
        db.execute('BEGIN')
        summary=_summary(db)
        channels=set()
        recordings={}
        for kind,key,payload in db.execute("SELECT kind,id,payload FROM entities WHERE kind IN ('channels','recordings')"):
            if kind=='channels': channels.add(key)
            else: recordings[key]=receipts(json.loads(payload))
        return summary,channels,recordings


def compare(before, after):
    old,old_channels,old_recordings=read_snapshot(before)
    new,new_channels,new_recordings=read_snapshot(after)
    missing_channels=len(old_channels-new_channels)
    missing_recordings=len(old_recordings.keys()-new_recordings.keys())
    missing_receipts=sum(len(known-new_recordings.get(key,set())) for key,known in old_recordings.items())
    return {'before':old,'after':new,'missing_channels':missing_channels,
            'missing_recordings':missing_recordings,'missing_or_changed_receipts':missing_receipts,
            'identity_continuity_ok':not (missing_channels or missing_recordings or missing_receipts),
            'remote_integrity_verified':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before',type=Path)
    parser.add_argument('after',type=Path)
    args=parser.parse_args()
    try:
        result=compare(args.before,args.after)
        print(json.dumps(result,sort_keys=True))
        return 0 if result['identity_continuity_ok'] else 2
    except (OSError,ValueError,TypeError,sqlite3.Error):
        print(json.dumps({'identity_continuity_ok':False,'error':'snapshot_comparison_unverified'}))
        return 2


if __name__=='__main__':
    raise SystemExit(main())
