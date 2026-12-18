"""Offline synthetic dashboard projection benchmark. No app lifespan or network."""
import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


async def run(app):
    channels = {f"c{i}": {"id": f"c{i}", "created_at": 100,
                "url": "https://example.invalid", "platform": "Example"} for i in range(27)}
    for size in (1000, 10000, 100000):
        rows = {f"r{i}": {"id": f"r{i}", "channel_id": f"c{i%27}",
                "created_at": i+100, "status": "completed"} for i in range(size)}
        with patch.object(app, "channels", channels), patch.object(app, "recordings", rows):
            samples = []
            for _ in range(8):
                t = time.perf_counter()
                data = await app.list_channels()
                samples.append((time.perf_counter()-t)*1000)
                assert len(data) == 27
            print(json.dumps({"metric": "channels_listing_ms", "recordings": size,
                  "first": samples[0], "warm_median": statistics.median(samples[1:]),
                  "warm_samples": samples[1:]}), flush=True)


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="streamrec-dashboard-bench-") as temp:
        home, recordings = Path(temp)/"home", Path(temp)/"recordings"
        home.mkdir(); recordings.mkdir()
        os.environ.update(HOME=str(home), RECORDINGS_DIR=str(recordings))
        sys.path.insert(0, str(root))
        import main
        asyncio.run(run(main))
