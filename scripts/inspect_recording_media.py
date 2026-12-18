#!/usr/bin/env python3
"""Read-only StreamRec local media probe and bounded sample decode."""
import argparse
import asyncio
import json
from pathlib import Path

from media_metadata import MAX_DURATION, validate_media_sample


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--file', type=Path, required=True, help='Explicitly authorized regular local file')
    parser.add_argument('--at', type=int, default=0, help='Offset in seconds, default 0')
    args = parser.parse_args()
    if not 0 <= args.at < MAX_DURATION:
        parser.error('--at must be a nonnegative timestamp within the supported range')
    observation = asyncio.run(validate_media_sample(args.file, at=args.at))
    print(json.dumps({**observation, 'whole_file_verified': False}, sort_keys=True))
    return 0 if observation['state'] == 'sample_decoded' else 2


if __name__ == '__main__':
    raise SystemExit(main())
