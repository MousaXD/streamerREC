# Worker identity and quiescence review

This is an evidence procedure, not an installation, restart, or deployment
procedure. Exercise it on disposable workers first. Existing production
authorization, rollback, immutable image, private Compose, snapshot and
maintenance gates remain unchanged.

The opt-in `ping` identity response identifies a process instance and reports
the four-file startup source fingerprint. Ordinary ping is unchanged; an older
worker may ignore the additional request field. The fingerprint alone does not
establish the loaded Python code or native dependencies.

On Linux, `scripts/inspect_worker_identity.py` can correlate the actual Unix
socket peer UID/PID, process start ticks, source fingerprint, and hash of the
kernel-opened executable. Supply independently reviewed pins (not values
learned from the process being verified), and a separately approved local
socket path. Use a bounded outer timeout. The program reads no process command
line, environment, service configuration, recording, or mounted backup data.
It rejects missing or changed evidence and never authorizes deployment.

Example for an **approved disposable fixture only**:

```sh
timeout 20s python3 scripts/inspect_worker_identity.py \
  --socket "$FIXTURE_SOCKET" --expected-uid "$REVIEWED_UID" \
  --expected-source-sha256 "$REVIEWED_SOURCE_SHA256" \
  --expected-executable-sha256 "$REVIEWED_EXECUTABLE_SHA256"
```

A match does not independently attest Python imports, executable mappings,
native shared libraries, rclone/ffmpeg, service configuration, or the complete
runtime filesystem. A same-UID malicious peer could misreport its fingerprint.
Establish these separately from approved build inputs, immutable retained
artifacts and operator-controlled service configuration. Never substitute a
source match for the unresolved production image revision.

Worker status adds `active_work_requests`: admitted ordinary operations,
including discovery, catalog and response delivery, up to the existing limit
of five. Preflight treats an older worker's absent count as unknown, even if
the legacy transfer/transcription/playback flags are all false. An observation
of zero is not an admission barrier; accepted but unread requests and diagnostic
activity are not counted. Operator-controlled admission closure and verified
quiescence are still prerequisites. No blocked filesystem call is cancelled
by this reporting change.
