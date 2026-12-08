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


## Optional proof identity (not a lease or cloud attestation)

A current worker responds to `proof_identity: true` on ping and successful
proof operations with exactly `schema: 1`, the 32-character lowercase hex
process instance, and a nonnegative integer proof epoch. Ordinary requests
retain their legacy reply shapes. A negative local/metadata verification
revokes all three playback caches, even when returned as an ordinary false
result. Positive proofs and opted-in ping replies are fenced after serialization.

The application requests identities for playback ranges, final full/quick
local-eviction verification and explicit receipt checks. It rejects malformed
identities, changed instances/epochs, and missing or mixed identities after
one is observed. A bounded ping rechecks the proof before delivery of each
buffered range and before final receipt/eviction admission; receipt, policy,
ownership and elapsed-time checks still apply. Full eviction retains its
durable checksum-required marker until the final proof set passes.

An all-absent response sequence still permits the previous legacy protocol
for backward compatibility. A historical worker cannot supply the
cross-process revocation fence, so the stronger guarantee requires the
matching reviewed worker. The ping is a sampled fence, not an atomic lease
across processes, durable state fsync, unlink, or socket send. Bytes already
sent cannot be revoked; a mutation after the last sample remains possible.
The extra local IPC round trip per range is deliberate and not a throughput
improvement claim. No provider durability, encryption, or cloud-deletion
authorization follows from a proof identity. Production rollout and rollback
must separately reconcile pending proofs and independently verify loaded
worker identity; no new diagnostic operation is sent to a legacy worker.


### Publication and recovery fences

Current workers also supply opted-in identities for restore and catalog
record recovery. The application checks the identity after local restore
preparation but before final-link publication, and after catalog validation
but before recovered-index publication. Recheck the original job, receipt
and owner after the awaited sample. Legacy workers that omit the opt-in
field preserve their historical behavior; malformed identities do not
fall back to legacy.

Full and quick eviction recheck the same identity after durable receipt
publication and successful rollback export, before unlinking local media.
A failed or cancelled sample retains local media and invalidates the
matching just-published receipt (also reinstates the full checksum marker
for full eviction), with a durable save attempt. A replaced receipt is
not overwritten by this cleanup. Cancellation propagates after the save
attempt. The additional check does not atomically lock the worker or mount;
a crash before the final sample may leave the earlier receipt committed,
but has not yet removed local media. Failed invalidation persistence
requires operator reconciliation, not automatic reliance on old proofs.
The existing legacy all-absent compatibility limitation remains. No
claim of cloud durability or authorization to delete cloud objects follows.
