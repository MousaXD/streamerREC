"""Validate untrusted recovered metadata before inserting it in the local library."""
import re
import os
import posixpath
import stat
import time
from pathlib import Path
from recording_library import MEDIA_SUFFIXES
from network_policy import approved_url
from library_annotations import normalize_labels
from transcript_tools import validate_cues
from engagement import validate_windows
from live_features import validate_viewer_refusal
from recording_library import media_duration
from media_metadata import validate_media_metadata


def publish_recovered_capture(source, identity, target):
    """Publish verified staged media, retaining the source until index commit.

    The public destination may use the original name or the deterministic
    recovery suffix. An existing target is accepted only if it is the exact
    second link to the verified source (a retry after interrupted publication).
    """
    source, target = Path(source), Path(target)
    public_parent = source.parent.parent
    allowed_targets = (public_parent / source.name,
                       public_parent / (source.stem + '-recovered' + source.suffix))
    if (not source.is_absolute() or not source.parent.name.startswith('.capture-')
            or target not in allowed_targets
            or source.suffix.lower() not in MEDIA_SUFFIXES
            or not isinstance(identity, list) or len(identity) != 2
            or any(type(value) is not int for value in identity)):
        raise ValueError('Invalid recovery publication path or identity')

    def verify_workspace():
        info = source.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or source.parent.resolve(strict=True) != source.parent
                or (os.name != 'nt' and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077))):
            raise OSError('Invalid recovery workspace')
        return info.st_dev, info.st_ino

    workspace_identity = verify_workspace()

    def verified(info, links):
        return (stat.S_ISREG(info.st_mode) and info.st_size > 0
                and info.st_nlink == links and [info.st_dev, info.st_ino] == identity)

    def check_paths(links):
        if verify_workspace() != workspace_identity or not verified(source.lstat(), links):
            raise OSError('Recovery source changed')
        if links == 2 and not verified(target.lstat(), 2):
            raise OSError('Recovery publication target changed')

    flags = (os.O_RDWR if os.name == 'nt' else os.O_RDONLY)
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    # Reject special files before opening, including on platforms without
    # O_NONBLOCK. The descriptor check also detects replacement before open.
    before = source.lstat()
    if not any(verified(before, links) for links in (1, 2)):
        raise OSError('Recovery source is unverified')
    fd = os.open(source, flags)
    try:
        info = os.fstat(fd)
        if not any(verified(info, links) for links in (1, 2)):
            raise OSError('Recovery source changed')
        links = info.st_nlink
        check_paths(links)
        os.fsync(fd)
        if links == 1:
            check_paths(1)
            os.link(source, target, follow_symlinks=False)
        check_paths(2)
        if not verified(os.fstat(fd), 2):
            raise OSError('Recovery source changed during publication')
        if os.name != 'nt':
            directory_fd = os.open(target.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        check_paths(2)
        return os.fstat(fd).st_size
    finally:
        os.close(fd)

def recover_record(payload, root, *, allow_quick=False):
    if not isinstance(payload,dict) or not isinstance(payload.get('recording'),dict) or not isinstance(payload.get('ref'),dict):
        raise ValueError('Invalid recovery payload')
    raw,ref=payload['recording'],payload['ref']
    def number(x):return type(x) in (int,float) and 0<=x<=1e18
    if (type(ref.get('bytes')) is not int or not 0<ref['bytes']<=1e18 or
            not isinstance(ref.get('media'),str)):
        raise ValueError('Invalid backup receipt')
    quick=ref.get('verification_method')=='size_and_metadata'
    if quick:
        # This validates evidence from the host worker, not the host mount
        # itself. The caller must bind it to the approved destination/identity.
        destination=ref.get('destination')
        identity=ref.get('destination_identity')
        checked=ref.get('quick_checked_at')
        if (allow_quick is not True or ref.get('verified_at') is not None or ref.get('signature') is not None
                or not isinstance(destination,str) or not 0<len(destination)<=1024
                or not destination.startswith('/') or destination.startswith('//') or destination=='/'
                or posixpath.normpath(destination)!=destination or any(ord(c)<32 for c in destination)
                or not isinstance(identity,dict) or set(identity)!={'device','inode'}
                or any(type(v) is not int or v<0 for v in identity.values())
                or type(ref.get('remote_mtime_ns')) is not int or ref['remote_mtime_ns']<0
                or not number(checked) or not 0<checked<=time.time()):
            raise ValueError('Invalid quick backup receipt')
    elif not number(ref.get('verified_at')) or not ref['verified_at']:
        raise ValueError('Invalid backup receipt')
    rid=raw.get('id')
    if not isinstance(rid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',rid): raise ValueError('Invalid recording ID')
    if raw.get('status') not in ('completed','error','archived'): raise ValueError('Invalid recording state')
    filename=raw.get('filename') or Path(ref['media']).name
    if not isinstance(filename,str) or len(filename)>200 or Path(filename).name!=filename or '\\' in filename or any(ord(c)<32 for c in filename) or Path(filename).suffix.lower() not in MEDIA_SUFFIXES:
        raise ValueError('Unsafe recovered filename')
    # Reject malformed data rather than silently changing signed historical metadata.
    allowed_text={'id','channel_id','platform','account_display_name','account_username','filename','stream_title','status','quality','format','source_recording_id','url'}
    allowed_numbers={'created_at','started_at','media_started_at','ended_at','last_media_at','duration_seconds','bytes','clip_duration_seconds','viewer_attempts','viewer_misses','viewer_target_interval_seconds'}
    allowed_bool={'is_favorite','is_clip'}
    record={}
    for key in allowed_text:
        if key in raw:
            value=raw[key]
            if value is not None and (not isinstance(value,str) or len(value)>4096 or any(ord(c)<32 for c in value)):
                raise ValueError('Invalid text metadata')
            record[key]=value
    for key in allowed_numbers:
        if key in raw:
            value=raw[key]
            if value is not None and not number(value):raise ValueError('Invalid numeric metadata')
            record[key]=value
    for key in allowed_bool:
        if key in raw:
            if type(raw[key]) is not bool:raise ValueError('Invalid boolean metadata')
            record[key]=raw[key]
    if 'media_metadata' in raw:
        record['media_metadata']=validate_media_metadata(raw['media_metadata'])
        measured_duration=record['media_metadata'].get('duration_seconds')
        if measured_duration is not None and measured_duration!=record.get('duration_seconds'):
            raise ValueError('Inconsistent measured media duration')
    for key,metric in (('viewer_samples','viewers'),('like_samples','total')):
        if key not in raw:continue
        values=raw[key]
        if not isinstance(values,list) or len(values)>100000:raise ValueError('Invalid analytics history')
        for v in values:
            if not isinstance(v,dict) or not number(v.get('seconds')) or type(v.get(metric)) is not int or not number(v[metric]):raise ValueError('Invalid analytics observation')
            if key=='like_samples' and (not isinstance(v.get('room_id'),str) or not v['room_id']):raise ValueError('Invalid room identity')
            if any(k not in ('seconds',metric,'observed_at','source','room_id','field') or (k in ('observed_at',) and not number(x)) or (k in ('source','room_id','field') and (not isinstance(x,str) or len(x)>128)) for k,x in v.items()):raise ValueError('Invalid analytics metadata')
        record[key]=values
    if 'viewer_miss_reasons' in raw:
        reasons=raw['viewer_miss_reasons']
        if not isinstance(reasons,dict) or any(not isinstance(k,str) or len(k)>128 or type(v) is not int or not number(v) for k,v in reasons.items()):raise ValueError('Invalid miss history')
        record['viewer_miss_reasons']=reasons
    if 'viewer_refusal' in raw:
        if not (record.get('viewer_miss_reasons') or {}).get('access_refused'):
            raise ValueError('Viewer refusal diagnostic requires refusal history')
        record['viewer_refusal']=validate_viewer_refusal(raw['viewer_refusal'])
    for key in ('tags','collections'):
        if key in raw:
            if normalize_labels(raw[key])!=raw[key]: raise ValueError('Non-canonical labels')
            record[key]=raw[key]
    if 'engagement_windows' in raw:
        record['engagement_windows']=validate_windows(raw['engagement_windows'],duration=media_duration(record.get('duration_seconds')))
        source=raw.get('engagement_source','trusted_local_collector')
        if source not in ('trusted_local_collector','euler_stream','local_signer'):raise ValueError('Invalid engagement source')
        if 'engagement_source' in raw:record['engagement_source']=source
    if 'transcript' in raw:
        if raw.get('transcript_source') not in ('imported','local_whisper'):raise ValueError('Invalid transcript source')
        record['transcript']=validate_cues(raw['transcript'],media_duration(record.get('duration_seconds')))
        record['transcript_source']=raw['transcript_source']
        record['transcript_status']='completed'
    if record.get('url'): approved_url(record['url'])
    if type(record.get('bytes')) is not int or record['bytes']!=ref['bytes'] or not record.get('created_at'):raise ValueError('Invalid recorded size or date')
    path=Path(root)/'_recovered'/rid/filename
    try:
        # lstat also rejects dangling links, and a regular file occupying an
        # intermediate directory must not produce an unusable recovery entry.
        for directory in (path.parent.parent, path.parent):
            try: info=directory.lstat()
            except FileNotFoundError: continue
            if not stat.S_ISDIR(info.st_mode):raise ValueError('Recovery directory is unsafe')
        if path.resolve()!=path:raise ValueError('Recovery path is unsafe')
        try: path.lstat()
        except FileNotFoundError: pass
        else: raise ValueError('Recovery path is already occupied')
    except (OSError,RuntimeError) as exc:
        raise ValueError('Recovery path is unsafe') from exc
    record.update(filepath=str(path),filename=filename,backup=ref)
    if quick:
        record['catalog_recovered_at']=ref['quick_checked_at']
    else:
        record['local_removed_at']=ref['verified_at']
    return record
