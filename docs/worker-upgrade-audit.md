# Host worker upgrade and rollback audit

2026-11-30, cycle 8. Source baseline `ce93a8f1815b6065c971bb50b525313244844b6f`.
This is evidence for an operator decision, not authorization or a completed deployment.

## Actual service provenance (read-only observation)

* User service `streamrec-backup.service` was active/running, PID 405068,
  started 19:55:21 +04; NeedDaemonReload=no. Filtered process argument
  inspection confirmed the worker script and cwd are in the project root.
  The Unix socket peer PID matched that service PID and did not change during
  the observation. No environment, raw command line, configuration values,
  credentials, backup object names or media contents were inspected or emitted.
* Only `ping` was sent to the live worker. It returned ok=true, busy=false,
  without `worker_status_protocol`. This establishes sampled legacy transfer
  idleness, not transcription or playback idleness.
* The current project checkout at observation was `ce93a8f`; all four worker
  files on disk differed from the historical rollback source. The service
  started before that checkout existed. Restarting the current service as-is
  would not restore the old source.
* The latest commit on the original recorder baseline's lineage before service
  startup is `bfff29e0c98c781d02741f264a7471dfce927454` (19:43:06 +04).
  All four runtime blobs are identical to
  `d18984c804a6b769f9f04f9abaed6c6aadba464d` (21:02:28 +04):

| Source | Git blob ID |
| --- | --- |
| backup_worker.py | 164d371fe8e6d0ccfdabe6e4d946e20ebfd93830 |
| offline_transcription.py | 663340fcee06447a058d8731e6362ba079a4e85b |
| recording_library.py | ba8d2893aaaac70585e37d131cc7cb1265c55e4e |
| transcript_tools.py | 64c448e701978b3cf7591582263775c427bd3eb4 |

All four historical blobs were present and exported successfully to a
disposable fixture. This is a plausible, exact **committed** rollback source
set, not proof that the running legacy process loaded these exact bytes.
No evidence establishes a clean working tree at its original startup.
Service configuration preservation and operator approval remain prerequisites.

## Release blocker: diagnostic requests must not mutate legacy staging

The historical worker calls its mtime-based stage cleanup before dispatching
execute requests. Both unsupported `worker_status` and supported
`transcription_status` enter that path. A successful recent restore may
carry an old source mtime; age alone is not proof that a stage is abandoned.
The historical ping handler does **not** enter execute.

The candidate adds `worker_status_protocol: 1` to ping. Callers must check
that the value is exactly integer 1 (not bool) on a successful ping before
requesting worker_status or transcription_status for diagnostics. Missing,
malformed, failed or unknown capability means unavailable/unknown, not idle.
Do not probe an unsupported operation to discover support. Do not send
legacy transcription_status as a fallback. If the peer changes between
requests, discovery is no longer evidence for the new peer; maintenance
coordination must exclude concurrent service replacement. Existing explicit
backup actions are not made read-only by this capability check.

## Disposable protocol rehearsal

`tests/test_release_worker_compatibility.py` runs the actual historical and
candidate worker entry points on a unique temporary Unix socket, with the
same synthetic media and local Rclone destination across restarts. The four
historical source files are exported from Git; candidate files are copied
from the tested checkout. Child processes receive a minimal environment,
empty temporary Rclone config and disposable HOME. No actual remote is used.

* Legacy sync and verification -> candidate receipt verification, range
  playback, restore, staging status and metadata update -> legacy verification,
  catalog recovery and restore all passed; media bytes match the fixture.
* Legacy ping did not reap a historical-mtime synthetic token. Legacy
  worker_status (unsupported) and transcription_status each reaped such a
  token in the fixture, confirming the safety blocker. Candidate capability,
  status and unsupported-operation requests retained it.
* Candidate reports the exact independently calculated SHA256 of the four
  exported files and three idle activity flags. No runtime attestation is
  implied.
* Both new compatibility tests passed (2.241 s); all 19 existing host
  worker tests passed (15.251 s), including actual local Rclone transfers,
  candidate activity diagnostics and transfer concurrency. Host tests use
  sanitized environment and explicit local destinations; they are not
  container-network-isolated because the available app image lacks Rclone.
  No real cloud transfer, production stage enumeration, Whisper inference,
  live service restart or live mutation occurred.

## Upgrade decision and rollback constraints

1. Do not proceed while a capture, finalization, backup/restore, transcription
   or playback is active or unverifiable. Obtain explicit permission for a
   coordinated admission pause and allow current recordings to finish
   naturally. Legacy transfer-idle ping cannot attest all-activity idleness.
   Do not infer quiescence from a momentary zero count.
2. Preserve exact historical worker files and the existing service/config
   securely in the approved maintenance window before replacing anything;
   preserve fresh consistent application metadata and rollback image as
   separate prerequisites. Do not export secrets in diagnostics. The source
   availability check is not an already-created private rollback package.
3. Prevent new manual, automatic and playback requests during the worker
   transition. Wait for outstanding restore consumers and stages to be
   reconciled; do not delete ambiguous or old-mtime stages. Legacy rollback
   may resume age-reaping on ordinary execute requests. If stage safety or
   host-worker quiescence is unknown, defer rollback/upgrade for operator
   reconciliation.
4. After an authorized worker replacement, verify safe ping capability,
   candidate source fingerprint and all three busy flags against the
   expected revision. Only then use new diagnostics and evaluate the
   recorder deployment gates. Worker status is sampled, not a lock that
   prevents new requests. Source fingerprint is not binary attestation.
5. Rollback rehearsal demonstrates receipt compatibility for synthetic
   fixtures, not general backward schema compatibility or production data
   continuity. A rollback must restore the intended worker source and
   preserve current metadata/media, not restore a stale database over
   newer state. No live rollback was attempted.

**Remaining decision:** the operator must authorize and coordinate a
quiescent maintenance window and verify worker rollback/config preservation.
Absent verified quiescence and authorization, production replacement remains
blocked. No service restart or admission mutation was performed.
