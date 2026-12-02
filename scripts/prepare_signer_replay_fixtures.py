"""Prepare independent, offline capture fixtures for the Rust signer audit.

Input is a local checkout of PirateTok/live-testdata, not a URL. The script
does not contact TikTok or retain event text in logs. Keep the output private
and outside the recordings directory; decompressed batches contain raw events.
"""
import argparse
import gzip
import io
import json
import struct
from pathlib import Path

MAX_BATCH = 16 * 1024 * 1024
MAX_CAPTURE = 64 * 1024 * 1024


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError("Truncated varint")
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            raise ValueError("Overflowing varint")
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid varint")


def fields(data):
    offset = 0
    while offset < len(data):
        tag, offset = varint(data, offset)
        field, wire = tag >> 3, tag & 7
        if not 0 < field < 2**29:
            raise ValueError("Invalid field number")
        if wire == 0:
            value, offset = varint(data, offset)
        else:
            if wire == 2:
                size, offset = varint(data, offset)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("Unsupported wire type")
            if size > len(data) - offset:
                raise ValueError("Truncated field")
            value = data[offset:offset + size]
            offset += size
        yield field, value


def prepare(source, output):
    paths = sorted((source / "captures").glob("*.bin"))
    if len(paths) != 3:
        raise ValueError("Expected the three pinned public captures")
    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    for number, path in enumerate(paths, 1):
        if path.stat().st_size > MAX_CAPTURE:
            raise ValueError("Oversize capture")
        raw = path.read_bytes()
        offset = frames = batches = 0
        manifest = json.loads(
            (path.parent / "manifests" / (path.stem + ".json")).read_text()
        )
        with (output / f"{number}.bin").open("xb") as dest:
            while offset < len(raw):
                if len(raw) - offset < 4:
                    raise ValueError("Truncated frame length")
                size = struct.unpack_from("<I", raw, offset)[0]
                offset += 4
                if size > MAX_BATCH or size > len(raw) - offset:
                    raise ValueError("Invalid frame size")
                frame = {}
                for key, value in fields(raw[offset:offset + size]):
                    if key in (7, 8):
                        if key in frame or not isinstance(value, bytes):
                            raise ValueError("Ambiguous frame payload")
                        frame[key] = value
                offset += size
                frames += 1
                if frame.get(7) != b"msg":
                    continue
                payload = frame[8]
                if payload.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as stream:
                        payload = stream.read(MAX_BATCH + 1)
                if len(payload) > MAX_BATCH:
                    raise ValueError("Oversize decompressed batch")
                dest.write(struct.pack("<I", len(payload)))
                dest.write(payload)
                batches += 1
        if frames != manifest["frame_count"]:
            raise ValueError("Capture frame count differs from manifest")
        expected = {
            "message_count": manifest["message_count"],
            "message_types": manifest["message_types"],
            "likes": [[row["wire_count"], row["wire_total"]]
                      for row in manifest["like_accumulator"]["events"]],
        }
        (output / f"{number}.json").write_text(json.dumps(expected))
        print(f"Capture {number}: {frames} frames, {batches} event batches")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    prepare(args.source, args.output)
