#!/usr/bin/env python3
"""Offline review or optional lossless join of two *copies*. Never edit the app.

Linux; FFmpeg + ffprobe; ordinary local H.264/AAC MP4 only. See
docs/capture-continuity.md. Byte matching assumes a trusted operator-supplied
export and digest for each ID; it is not authentication of external evidence.
"""
from __future__ import annotations

import argparse
from array import array
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recording_library import broadcast_key

MiB = 1024 * 1024
MAX_FILE = 2048 * MiB
MAX_PROBE_OUTPUT = 80 * MiB
FORMATS = ("mov", "mp4", "m4a", "3gp", "3g2", "mj2")


class ReviewError(ValueError):
    """A fail-closed decision. Error text does not include file paths or secrets."""


def finite(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        n = float(value)
        if not math.isfinite(n):
            raise ValueError
        return n
    except (TypeError, OverflowError, ValueError):
        raise ReviewError("A required numeric timestamp or duration is missing") from None


def stamp(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def read_index(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 64 * MiB:
            raise ReviewError("Supply a regular, bounded index or an offline two-row extract")
        content = f.read(64 * MiB + 1)
        if stamp(before) != stamp(os.fstat(fd)) or len(content) != before.st_size:
            raise ReviewError("Index changed during read")
    try:
        data = json.loads(content)
    except (ValueError, UnicodeError, RecursionError):
        raise ReviewError("Index is not a valid JSON object") from None
    if not isinstance(data, dict) or not isinstance(data.get("recordings"), dict):
        raise ReviewError("Index lacks recordings mapping")
    return data["recordings"]


def selected(index, spec):
    rid, name, digest = spec
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rid) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ReviewError("Each segment needs a valid recording ID and a trusted lowercase SHA-256")
    rec = index.get(rid)
    if (not isinstance(rec, dict) or rec.get("id") != rid or rec.get("status") not in ("completed","error","archived")
            or rec.get("stopping") or rec.get("capture_journal") or rec.get("capture_recovery_review") or rec.get("capture_stage_review")):
        raise ReviewError("An input is absent, active, unresolved, or not a finished indexed recording")
    path = Path(name)
    if path.suffix.lower() != ".mp4" or path.name != rec.get("filename"):
        raise ReviewError("Supply a staged MP4 copy with the indexed filename")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or type(rec.get("bytes")) is not int or
            not 0 < info.st_size == rec["bytes"] <= MAX_FILE):
        raise ReviewError("Indexed size does not match a supported regular staged copy")
    try:
        key = broadcast_key(rec)
    except (TypeError, ValueError, AttributeError, KeyError):
        key = None
    if not key:
        raise ReviewError("No unambiguous same-account TikTok room evidence; do not join")
    start, end = finite(rec.get("media_started_at")), finite(rec.get("last_media_at"))
    if not 0 < start < end:
        raise ReviewError("Required first and last observed media times are missing or reversed")
    return {"key":key,"id":rid,"path":path,"digest":digest,"stamp":stamp(info),"start":start,"end":end}


def copy_verified(item, target):
    fd = os.open(item["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as source, target.open("xb") as output:
        if stamp(os.fstat(fd)) != item["stamp"]:
            raise ReviewError("Source changed before copying")
        remaining = item["stamp"][2]
        while remaining:
            block = source.read(min(MiB, remaining))
            if not block:
                raise ReviewError("Source ended during copy")
            remaining -= len(block)
            output.write(block)
            h.update(block)
        if source.read(1) or stamp(os.fstat(fd)) != item["stamp"] or stamp(item["path"].lstat()) != item["stamp"]:
            raise ReviewError("Source changed during copy")
    if h.hexdigest() != item["digest"]:
        raise ReviewError("SHA-256 does not match the declared recording; do not join")


def command(args, directory, *, output_limit=2*MiB, timeout=120, consumer=None):
    """Run strictly local tools with bounded output files, no stdin or raw diagnostics."""
    import resource
    def cap():
        for which, requested in ((resource.RLIMIT_FSIZE, output_limit),
                                 (resource.RLIMIT_CPU, timeout)):
            soft, hard = resource.getrlimit(which)
            limit = min([requested]+[v for v in (soft,hard) if v != resource.RLIM_INFINITY])
            resource.setrlimit(which,(limit,limit))
    with tempfile.TemporaryFile(dir=directory) as capture:
        try:
            proc = subprocess.run(args, cwd=directory, stdin=subprocess.DEVNULL, stdout=capture,
                                  stderr=subprocess.DEVNULL, timeout=timeout, preexec_fn=cap, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise ReviewError("Local media tool unavailable or timed out") from None
        if proc.returncode:
            raise ReviewError("Local media tool rejected input or exceeded a bound")
        capture.seek(0)
        return consumer(capture) if consumer else None


def packet_stats(stream, track_types):
    stats = {k:{"count":0,"first":math.inf,"end":-math.inf,"dts":None,"first_dts":None,"last_duration":None,"pts_list":array("d"),"dts_list":array("d")} for k in track_types}
    for raw in stream:
        if len(raw)>4096:
            raise ReviewError("Oversized packet metadata")
        try:
            row=dict(chunk.split("=",1) for chunk in raw.decode("ascii").strip().split("|") if "=" in chunk)
        except (UnicodeError, ValueError):
            raise ReviewError("Malformed packet metadata") from None
        if "stream_index" not in row:
            continue
        track=stats.get(row["stream_index"])
        if track is None:
            raise ReviewError("Unexpected track")
        dts, pts, dur = (finite(row.get(k)) for k in ("dts_time","pts_time","duration_time"))
        if dur <= 0 or dur > 1 or abs(pts)>7202 or abs(dts)>7202:
            raise ReviewError("Unsupported packet timing")
        if not track["count"] and track_types[row["stream_index"]]=="video" and "K" not in row.get("flags",""):
            raise ReviewError("Segment does not begin with an independently decodable video keyframe")
        if track["dts"] is not None and not 0 < dts-track["dts"] <= max(.25, 2*dur+.02):
            raise ReviewError("Timeline has invalid decode ordering or a material packet gap")
        if track["count"] >= 400000:
            raise ReviewError("Packet count exceeds bounded inspection")
        track["pts_list"].append(pts); track["dts_list"].append(dts)
        track.update(count=track["count"]+1, first=min(track["first"],pts),
                     end=max(track["end"],pts+dur),dts=dts,first_dts=(dts if not track["count"] else track["first_dts"]),last_duration=dur)
    if any(not x["count"] for x in stats.values()):
        raise ReviewError("Missing packets")
    if (max(x["first"] for x in stats.values())-min(x["first"] for x in stats.values())>.15 or
        max(x["end"] for x in stats.values())-min(x["end"] for x in stats.values())>.25):
        raise ReviewError("Audio and video timing is not sufficiently aligned")
    return stats


def inspect(name, directory):
    info_args = ["ffprobe","-v","error","-max_alloc","134217728","-protocol_whitelist","file",
                 "-format_whitelist","mov","-f","mov","-enable_drefs","0","-max_streams","2"]
    layout = ("index,codec_type,codec_name,codec_tag_string,profile,level,width,height,pix_fmt,"
              "sample_rate,channels,channel_layout,time_base,r_frame_rate,extradata_hash")
    def read_json(f):
        try:
            return json.load(f)
        except (ValueError,UnicodeError):
            raise ReviewError("Invalid probe metadata") from None
    data = command(info_args+["-show_data_hash","sha256","-show_entries","stream="+layout+
                              ":stream_side_data=rotation:format=format_name,duration,start_time","-of","json",name],
                   directory,consumer=read_json)
    tracks=data.get("streams",[])
    if (not isinstance(tracks,list) or not 1<=len(tracks)<=2 or
        Counter(t.get("codec_type") for t in tracks) not in ({"video":1},{"video":1,"audio":1})):
        raise ReviewError("Only one normal H.264 video and optional AAC audio are supported")
    for track in tracks:
        if (track.get("codec_name") != {"audio":"aac","video":"h264"}[track["codec_type"]] or
                not re.fullmatch("SHA256:[0-9a-f]{64}",str(track.get("extradata_hash"))) or
                track.get("side_data_list")):
            raise ReviewError("Unsupported codec, rotation, or missing codec configuration")
    if not set(data.get("format",{}).get("format_name","").split(",")).issubset(FORMATS):
        raise ReviewError("Unsupported container")
    duration=finite(data.get("format",{}).get("duration"))
    if not 0 < duration <= 7200:
        raise ReviewError("Unsupported duration")
    types={str(t["index"]):t["codec_type"] for t in tracks}
    stats=command(info_args+["-show_packets","-show_entries","packet=stream_index,pts_time,dts_time,duration_time,flags",
                             "-of","compact=p=0:nk=0",name],directory,
                  output_limit=MAX_PROBE_OUTPUT,consumer=lambda f:packet_stats(f,types))
    return tracks, duration, stats, finite(data["format"].get("start_time"))


def review(index_path, specs, output=None, confirm=False, work_dir=None):
    if not sys.platform.startswith("linux"):
        raise ReviewError("This bounded offline tool requires Linux")
    if len(specs)!=2 or (output is not None and not confirm):
        raise ReviewError("Provide exactly two segments; writing requires explicit acceptance of boundary gaps")
    rows=read_index(index_path)
    a,b=(selected(rows,spec) for spec in specs)
    if a["id"]==b["id"] or a["digest"]==b["digest"] or a["stamp"][:2]==b["stamp"][:2] or a["key"]!=b["key"]:
        raise ReviewError("Segments are duplicated or lack the same verified room and account")
    gap=b["start"]-a["end"]
    if gap<0 or gap>1800:
        raise ReviewError("Overlapping, reversed or excessively separated observed media intervals")
    if output is not None:
        output=Path(output)
        if output.suffix.lower()!=".mp4" or os.path.lexists(output):
            raise ReviewError("Output must be a new MP4 file; nothing is replaced")
    work=output.parent if output is not None else Path(work_dir or tempfile.gettempdir())
    work_identity=work.lstat()
    if not stat.S_ISDIR(work_identity.st_mode):
        raise ReviewError("Scratch/output parent must be a real directory")
    total=a["stamp"][2]+b["stamp"][2]
    if shutil.disk_usage(work).free < (total * (2 if output is not None else 1) + 64*MiB):
        raise ReviewError("Insufficient scratch headroom")
    with tempfile.TemporaryDirectory(prefix=".streamrec-segment-check-",dir=work) as d:
        stage=Path(d)
        for item,name in [(a,"a.mp4"),(b,"b.mp4")]:
            copy_verified(item,stage/name)
        first,second=(inspect(n,d) for n in ("a.mp4","b.mp4"))
        if first[0]!=second[0] or first[1]>3600 or second[1]>3600:
            raise ReviewError("Codec/sample layout differs or segment exceeds one hour")
        # Independent AAC encoders may have negative priming DTS. Do not let
        # the muxer silently rewrite overlapping timestamps. Reserve only the
        # measured decode interval, up to 100 ms, documenting any boundary pad.
        boundary = max(first[1], *(row["dts"] + row["last_duration"] - first[3]
            - (second[2][k]["first_dts"] - second[3]) for k,row in first[2].items()))
        pad = max(0.0, boundary-first[1])
        if pad > .1:
            raise ReviewError("Decoder timing requires over 100 ms of boundary adjustment")
        if pad > 0:
            boundary += .0001  # round safely across FFmpeg and track time bases
        result={"schema":1,"decision":"eligible_for_offline_join", "recording_ids":[a["id"],b["id"]],
                "broadcast_key":a["key"],"observed_boundary_gap_seconds":round(gap,3),
                "gap_precision":"approximate observer times, not media timestamps",
                "presentation_join_seconds":round(boundary,4),"mux_boundary_pad_seconds":round(boundary-first[1],4),"sources_retained":True}
        if output is None:
            return result
        # Static manifest: original names, strings from media, or remote URLs
        # are never interpreted as ffconcat directives.
        (stage/"inputs.ffconcat").write_text(f"ffconcat version 1.0\nfile a.mp4\nduration {boundary:.6f}\nfile b.mp4\n",encoding="ascii")
        command(["ffmpeg","-nostdin","-v","error","-xerror","-threads","1","-protocol_whitelist","file",
                 "-format_whitelist","concat,mov","-f","concat","-safe","1","-i","inputs.ffconcat",
                 "-map","0:v:0","-map","0:a:0?","-c","copy","-map_metadata","-1","-map_chapters","-1",
                 "-metadata","comment=StreamRec offline derivative; observed boundary gap %.3f s, not continuous coverage"%gap,
                 "-movflags","+faststart","-n","result.mp4"],d,output_limit=total+32*MiB,timeout=180)
        out=inspect("result.mp4",d)
        # FFprobe's nominal r_frame_rate is derived from packet intervals: a
        # documented seam can change it even for unchanged copied frames.
        # Check actual *every-packet* timing below, not this inferred rate.
        def codec_layout(layout):
            return [{k:v for k,v in track.items() if k!="r_frame_rate"} for track in layout]
        if codec_layout(first[0])!=codec_layout(out[0]) or abs(out[1]-(boundary+second[1]))>.25:
            raise ReviewError("Output layout or duration validation failed")
        shifts = [[],[]]
        for k,statrow in out[2].items():
            wanted=first[2][k]["count"]+second[2][k]["count"]
            if wanted!=statrow["count"]:
                raise ReviewError("Output packet count differs from input; no publication")
            base = 0
            for i,original in enumerate((first,second)):
                src=original[2][k]
                shift=statrow["dts_list"][base]-src["dts_list"][0]
                shifts[i].append(shift)
                for kind in ("pts_list","dts_list"):
                    if any(abs(statrow[kind][base+j]-ts-shift)>.002 for j,ts in enumerate(src[kind])):
                        raise ReviewError("Packet presentation/decode timeline changed; no publication")
                base+=src["count"]
        if any(max(row)-min(row)>.005 for row in shifts):
            raise ReviewError("Relative audio/video alignment changed across the join")
        # Decode the whole new object (not merely a header or sample) before publication.
        command(["ffmpeg","-nostdin","-v","error","-xerror","-threads","1","-protocol_whitelist","file",
                 "-format_whitelist","mov","-f","mov","-enable_drefs","0","-i","result.mp4",
                 "-map","0:v:0","-map","0:a:0?","-threads","1","-f","null","-"],d,timeout=180)
        candidate=stage/"result.mp4"
        candidate.chmod(0o600)
        with candidate.open("rb") as f:
            os.fsync(f.fileno())
            digest=hashlib.file_digest(f,"sha256").hexdigest()
        if any(stamp(row["path"].lstat())!=row["stamp"] for row in (a,b)):
            raise ReviewError("Input changed while validating; no output published")
        parent_fd=os.open(output.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            pi=os.fstat(parent_fd)
            if (pi.st_dev,pi.st_ino)!=(work_identity.st_dev,work_identity.st_ino):
                raise ReviewError("Output directory changed before publication")
            os.link(candidate,output.name,dst_dir_fd=parent_fd,follow_symlinks=False)
            try:
                os.fsync(parent_fd)
            except OSError:
                raise ReviewError("Output link exists but directory durability was not confirmed; inspect before retry") from None
        finally:
            os.close(parent_fd)
        result.update(decision="validated_derivative",output_sha256=digest,output_bytes=candidate.stat().st_size)
        return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--index",type=Path,required=True)
    p.add_argument("--segment",action="append",nargs=3,metavar=("RECORDING_ID","STAGED_MP4","EXPECTED_SHA256"),required=True)
    p.add_argument("--output",type=Path,help="new local derivative only (default: inspect without publication)")
    p.add_argument("--accept-boundary-gap",action="store_true",help="acknowledge real time between segments is not reconstructed")
    p.add_argument("--work-dir",type=Path,help="scratch for preflight only")
    args=p.parse_args()
    try:
        result=review(args.index,args.segment,args.output,args.accept_boundary_gap,args.work_dir)
    except (ReviewError,OSError) as exc:
        # Filesystem errors can contain private source paths.
        print(json.dumps({"decision":"blocked","reason":str(exc) if isinstance(exc,ReviewError) else type(exc).__name__}),file=sys.stderr)
        return 2
    print(json.dumps(result,sort_keys=True));return 0


if __name__=="__main__":
    raise SystemExit(main())
