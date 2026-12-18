#!/usr/bin/env python3
"""Compare full state saves, warm library pages/search and local planner CPU/I/O.

Run this same file against each clean tree; no provider, account, or worker.
All rows are synthetic backup-only entries; no transfer is attempted.
"""
import argparse
import asyncio
import json
import math
import os
import platform
from pathlib import Path
import resource
import sqlite3
import statistics
import sys
import tempfile
import time


def proc_io():
    if not Path('/proc/self/io').is_file():
        return {}
    return {k: int(v) for k, v in (row.split(':', 1) for row in Path('/proc/self/io').read_text().splitlines())
            if k in ('rchar', 'wchar', 'read_bytes', 'write_bytes')}


def measure(function, repeats):
    elapsed, cpu = [], []
    before = proc_io()
    for _ in range(repeats):
        c, t = time.process_time(), time.perf_counter()
        function()
        elapsed.append(round((time.perf_counter()-t)*1000, 3))
        cpu.append(round((time.process_time()-c)*1000, 3))
    after = proc_io()
    ordered = sorted(elapsed)
    quantile = lambda q: ordered[math.ceil(len(ordered)*q)-1]
    return {"first_ms": elapsed[0], "samples_ms": elapsed,
            "p50_ms": statistics.median(elapsed), "p95_ms": quantile(.95) if repeats >= 20 else None,
            "p99_ms": quantile(.99) if repeats >= 100 else None,
            "cpu_ms": cpu, "total_process_io_delta": {key: after[key]-before[key] for key in before}}


def run(root, n, repeats):
    sys.path.insert(0, str(root))
    app = __import__('main')
    app.recordings.clear(); app.channels.clear()
    app.settings.update(backup_destination='fixture:archive',
                        backup_destination_kind='direct_cloud')
    for i in range(n):
        rid = f'{i:032x}'
        app.recordings[rid] = {
            'id': rid, 'status': 'completed', 'created_at': 1_750_000_000 + i,
            'channel_id': f'ch-{i % 27:02}', 'account_username': f'fixture-{i % 27:02}',
            'filename': f'event-{i:06}.mp4', 'bytes': 4096, 'platform': 'bigo',
            'duration_seconds': 60+i%60, 'backup': {
                'destination': 'fixture:archive', 'path': f'fixture:archive/event-{i:06}.mp4',
                'bytes': 4096, 'verified': True},
        }
    app._state_load_failed = False
    assert app._save_state_sync(durable=True), 'initial fixture commit failed'
    state_files = {p.name: p.stat().st_size for p in app.RECORDINGS_DIR.iterdir() if p.is_file()}

    def save():
        app.recordings['0'*32]['bench_touch'] = time.monotonic()
        assert app._save_state_sync(durable=True), 'fixture update failed'

    def load():
        data = app.state_store.load(app.STATE_FILE)
        assert len(data['recordings']) == n

    def page(q):
        row = asyncio.run(app.library_page(q=q))
        assert 0 < len(row['recordings']) <= 48

    return {
        'rows': n, 'files_after_seed_bytes': state_files,
        'warm_open_and_load': measure(load, repeats),
        'durable_single_row_change_full_save': measure(save, repeats),
        'library_first_page': measure(lambda: page(''), repeats),
        'library_search': measure(lambda: page('event-0001'), repeats),
        'backup_planner': measure(app._sync_queue, repeats),
        'process_max_rss_platform_units': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        'python': platform.python_version(), 'sqlite': sqlite3.sqlite_version, 'os': platform.platform(),
        'note': 'First timed call follows seeding; OS caches were not dropped. Reads/writes are process counters, not media transfers.',
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', required=True, type=Path)
    parser.add_argument('--rows', type=int, choices=(1000, 10000, 100000), required=True)
    parser.add_argument('--repeats', type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error('repeats must be in [1, 100]')
    with tempfile.TemporaryDirectory(prefix='streamrec-bench-') as root:
        os.environ['RECORDINGS_DIR'] = root
        print(json.dumps(run(args.tree.resolve(), args.rows, args.repeats), indent=2))
