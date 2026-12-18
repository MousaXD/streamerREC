#!/usr/bin/env python3
"""Offline API microbenchmark; use a verified baseline and a local candidate."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time


def series(samples):
    return {'n': len(samples), 'first_ms': round(samples[0], 3),
            'p50_ms': round(statistics.median(samples), 3), 'max_ms': round(max(samples), 3)}


async def time_with_loop_lag(operation):
    loop = asyncio.get_running_loop()
    lags = []
    async def timer():
        while True:
            target = loop.time() + .005
            await asyncio.sleep(.005)
            lags.append(max(0, loop.time() - target) * 1000)
    watcher = asyncio.create_task(timer())
    await asyncio.sleep(0)
    before = time.perf_counter()
    try:
        result = await operation()
        elapsed = (time.perf_counter() - before) * 1000
        await asyncio.sleep(.006)
        return result, elapsed, max(lags, default=0)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def sample(source, fixtures, iterations):
    sys.path.insert(0, str(source))
    import main
    results = {'python': platform.python_version(), 'platform': platform.platform(), 'disk': {}}
    candidate = hasattr(main, '_volume_telemetry')
    for fixture in sorted(fixtures.glob('volume-*')):
        main.RECORDINGS_DIR = fixture
        cold, warm, lags = [], [], []
        for _ in range(iterations):
            if candidate:
                main._volume_telemetry = main.VolumeTelemetry()
            else:
                main._disk_cache = {}
                main._disk_cache_ts = 0
            disk, elapsed, lag = await time_with_loop_lag(main.disk_usage)
            assert disk['free'] > 0
            cold.append(elapsed)
            lags.append(lag)
            start = time.perf_counter()
            cached = await main.disk_usage()
            assert disk['recordings_bytes'] == cached['recordings_bytes']
            warm.append((time.perf_counter() - start) * 1000)
        results['disk'][fixture.name] = {
            'cold': series(cold), 'warm': series(warm), 'lag': series(lags),
            'inventory_partial': disk.get('recordings_bytes_partial', False),
            'observed_logical_bytes': disk['recordings_bytes'],
            'inventory_entries_examined': disk.get('inventory_entries_examined'),
        }

    main.RECORDINGS_DIR = fixtures.resolve()
    media = fixtures / 'fixture.mp4'
    main.recordings = {'fixture': {'id': 'fixture', 'filepath': str(media), 'status': 'completed'}}
    main.channels = {}
    thumb, cached, probes = [], [], []
    for _ in range(iterations):
        if candidate:
            main._thumbnail_cache = main.ThumbnailCache()
        else:
            main._thumbnail_cache.clear()
        before = time.perf_counter()
        frame = await main.recording_thumbnail('fixture')
        thumb.append((time.perf_counter() - before) * 1000)
        assert frame.body.startswith(b'\xff\xd8')
        before = time.perf_counter()
        warm_frame = await main.recording_thumbnail('fixture')
        cached.append((time.perf_counter() - before) * 1000)
        assert frame.body == warm_frame.body
        before = time.perf_counter()
        probe = await main.probe_media(media)
        probes.append((time.perf_counter() - before) * 1000)
        assert probe['video_codec'] == 'h264' and probe['audio_codec'] == 'aac'
    results['media'] = {'thumbnail_cold': series(thumb), 'thumbnail_warm': series(cached),
                        'probe': series(probes), 'fixture_bytes': media.stat().st_size,
                        'probe_metadata': probe, 'frame_bytes': len(frame.body)}
    if sys.platform.startswith('linux'):
        results['maxrss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        results['max_child_rss_kib'] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--candidate', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--counts', type=int, nargs='+', default=[1000, 10000, 100000])
    parser.add_argument('--iterations', type=int, default=5)
    parser.add_argument('--sample-source', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--fixtures', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.iterations <= 100 or any(not 1 <= n <= 100000 for n in args.counts):
        parser.error('invalid fixture size or iterations')
    if args.sample_source and args.fixtures:
        print(json.dumps(asyncio.run(sample(args.sample_source, args.fixtures, args.iterations))))
        return
    if not args.baseline:
        parser.error('--baseline is required')
    versions = subprocess.check_output(['ffmpeg', '-version'], text=True).splitlines()[0]
    with tempfile.TemporaryDirectory(prefix='streamrec-media-bench-') as work:
        root = Path(work).resolve()
        for count in sorted(set(args.counts)):
            volume = root / f'volume-{count:06}'
            volume.mkdir()
            for chunk in range((count + 999) // 1000):
                directory = volume / str(chunk)
                directory.mkdir()
                for i in range(chunk * 1000, min(count, (chunk + 1) * 1000)):
                    with open(directory / f'{i}.mp4', 'xb') as f:
                        f.truncate(4096)  # sparse logical-size fixture, no media used
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=24',
                        '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=44100', '-t', '3',
                        '-threads', '1', '-c:v', 'libx264', '-c:a', 'aac', str(root / 'fixture.mp4')],
                       check=True, timeout=30)
        results = {'ffmpeg': versions, 'cold_note': 'Application cache reset only; OS page cache not purged.'}
        for label, source in [('baseline', args.baseline), ('candidate', args.candidate)]:
            home, recording_root = root / f'{label}-home', root / f'{label}-rec'
            home.mkdir()
            recording_root.mkdir()
            cmd = [sys.executable, str(Path(__file__).resolve()), '--sample-source', str(source.resolve()),
                   '--fixtures', str(root), '--iterations', str(args.iterations)]
            raw = subprocess.check_output(cmd, timeout=300, env={**os.environ, 'HOME': str(home),
                'RECORDINGS_DIR': str(recording_root), 'PYTHONDONTWRITEBYTECODE': '1'}, text=True)
            results[label] = json.loads(raw)
        print(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
