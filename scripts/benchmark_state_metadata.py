#!/usr/bin/env python3
"""Reproducible, synthetic metadata measurements for two source trees.

The script measures real disk SQLite/rollback activity on disposable files,
not file-system cold-cache behavior, a web request or remote transfers.
Use --code-root to repeat the same workload with the supplied baseline.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
import tracemalloc


def sample(work, n):
    timings = []
    for i in range(n):
        start = time.perf_counter_ns()
        work(i)
        timings.append((time.perf_counter_ns() - start) / 1_000_000)
    ordered = sorted(timings)
    stats = {'samples': n, 'first_ms': round(timings[0], 3),
             'p50_ms': round(statistics.median(timings), 3), 'max_ms': round(max(timings), 3)}
    for percentile, minimum in ((.95, 20), (.99, 100)):
        if n >= minimum:
            stats[f'p{int(percentile * 100)}_ms'] = round(ordered[math.ceil(n * percentile) - 1], 3)
    return stats


def entry_counts(size, runs, root, store, library):
    directory = root / str(size)
    directory.mkdir(mode=0o700)
    path = directory / 'state.json'
    export_path = directory / 'export.json'
    temp_export = directory / 'export.tmp'
    tracks = {'channels': {'test': {'display_name': 'Fixture'}}, 'settings': {'fixture': True},
              'recordings': {}}
    for i in range(size):
        rid = f'record-{i:06d}'
        row = {'id': rid, 'status': 'completed', 'url': 'https://www.bigo.tv/synthetic',
               'channel_id': 'test', 'filename': f'fixture-{i:06d}.mp4',
               'account_username': 'fixture', 'account_display_name': 'Fixture',
               'duration_seconds': 50 + (i % 60), 'created_at': 10_000 + i,
               'bytes': 1_000 + i, 'stream_title': ('échantillon' if i % 11 == 0 else 'sample'),
               'tags': ['synthetic', 'odd' if i % 2 else 'even'],
               'viewer_samples': [{'seconds': j * 10, 'viewers': (i + j) % 30} for j in range(5)]}
        if i % 20 == 0:
            row['backup'] = {'destination': 'synthetic', 'bytes': row['bytes']}
        tracks['recordings'][rid] = row
    checkpoint = store.RemovalCheckpoint(path)
    rec = tracks['recordings']['record-000000']
    stages = {}
    with store.application_owner(path) as owner:
        saved = store.save(path, tracks, owner=owner, checkpoint=checkpoint)

        def change(full):
            def work(i):
                nonlocal saved
                previous = {key: rec[key] for key in ('playback_position', 'last_played_at', 'playback_revision') if key in rec}
                after = {'playback_revision': previous.get('playback_revision', 0) + 1,
                         'playback_position': i / 10.0, 'last_played_at': 12345.0}
                rec.update(after)
                if full:
                    saved = store.save(path, tracks, owner=owner, checkpoint=checkpoint, expected_revision=saved)
                else:
                    saved = store.save_playback_positions(path, [('record-000000', previous, after)],
                                                          owner=owner, checkpoint=checkpoint, expected_revision=saved)
            return work

        def export(_):
            with temp_export.open('w', encoding='ascii') as out:
                store.write_snapshot_json(path, out, saved=saved)
                out.flush()
                os.fsync(out.fileno())
            temp_export.replace(export_path)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

        def query(q):
            return library.query_library(tracks['recordings'].values(), q=q, tag='synthetic', sort='recent', page_size=48)

        stages['logical_index_load'] = sample(lambda _: store.load(path, owner=owner), runs)
        stages['full_save_one_playback_change'] = sample(change(True), runs)
        if hasattr(store, 'save_playback_positions'):
            stages['explicit_playback_delta'] = sample(change(False), runs)
        stages['durable_rollback_export'] = sample(export, runs)
        stages['protected_projection'] = sample(lambda _: store.removal_projection(tracks), runs)
        stages['library_page_unfiltered'] = sample(lambda _: query(''), runs)
        stages['library_page_filtered'] = sample(lambda _: query('échantillon'), runs)
    first = query('échantillon')
    return {'entries': size, 'sqlite_bytes': path.with_suffix('.sqlite3').stat().st_size,
            'export_bytes': export_path.stat().st_size, 'filtered_matches': first['total'],
            'stages': stages}


def checkpoint_counts(entries, runs, root, store):
    directory = root / 'journal'
    directory.mkdir(mode=0o700)
    path = directory / 'state.json'
    data = {'channels': {}, 'recordings': {}, 'settings': {}}
    projection = store.removal_projection(data)
    journal = store.RemovalCheckpoint(path).path
    fd = os.open(journal, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as out:
        previous = bytes(32)
        out.write(store._REMOVAL_MAGIC)
        for sequence in range(1, entries + 1):
            raw = store._REMOVAL_RECORD.pack(sequence, previous, projection)
            previous = hashlib.sha256(store._REMOVAL_MAGIC + raw).digest()
            out.write(raw)
    loading = sample(lambda _: store.RemovalCheckpoint(path), runs)
    tracemalloc.start()
    try:
        checkpoint = store.RemovalCheckpoint(path)
        _, traced = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    data['settings'][store.REMOVAL_CHECKPOINT_KEY] = checkpoint.tip()
    checkpoint.verify(data)
    def append(i):
        data['recordings']['r'] = {'id': 'r', 'backup_error': f'synthetic-{i}'}
        checkpoint.advance(data)
    initial = journal.stat().st_size
    append_times = sample(append, runs)
    checkpoint.verify(data)
    return {'initial_entries': entries, 'initial_bytes': initial,
            'append_validated_bytes_min': initial + store._REMOVAL_RECORD.size,
            'startup_python_traced_peak_bytes': traced, 'journal_load': loading, 'verified_append': append_times}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--code-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--sizes', type=int, nargs='+', default=[1000, 10_000, 100_000])
    parser.add_argument('--runs', type=int, default=7)
    parser.add_argument('--journal-entries', type=int, default=72_166)
    args = parser.parse_args()
    if (not 1 <= args.runs <= 100 or not 2 <= args.journal_entries <= 100_000
            or any(not 1 <= n <= 100_000 for n in args.sizes) or len(set(args.sizes)) != len(args.sizes)):
        parser.error('Use distinct sizes up to 100000, 1–100 runs, and 2–100000 journal entries')
    sys.path.insert(0, str(args.code_root.resolve(strict=True)))
    import state_store
    import recording_library
    with tempfile.TemporaryDirectory(prefix='streamrec-local-benchmark-') as tmp:
        root = Path(tmp)
        result = {'python': platform.python_version(), 'kernel': platform.release(),
                  'platform': platform.machine(), 'sqlite': sqlite3.sqlite_version,
                  'cache': 'OS cache uncontrolled; first sample follows seeding, not a cold-cache claim',
                  'root_fs_block_bytes': os.statvfs(root).f_bsize,
                  'catalog': [entry_counts(n, args.runs, root, state_store, recording_library) for n in args.sizes],
                  'checkpoint': checkpoint_counts(args.journal_entries, args.runs, root, state_store)}
        print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
