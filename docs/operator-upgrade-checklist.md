# Operator checklist — first recorder / host-worker upgrade

**Planning only.** No step here authorizes a live change. The running legacy
recorder (source `d18984c`, retained image `rollback-d18984c`) has no maintenance
gate. The new dashboard gate is available only after the recorder upgrade.
Use [the deployment runbook](deployment-runbook.md) for artifact, snapshot and
continuity procedures. An advisory preflight cannot authorize replacement.

## 1. Obtain authorization and preserve preferences

- [ ] Operator explicitly approves a window, temporary admission pause (new
  streams may be missed), exact recorder/worker versions and separate
  replacement actions. Agree who can release the pause. No interruption of
  existing captures; no concurrent operators, automated clients, manual
  captures, backup/restore, clip, transcription, configuration or playback
  activity during the window. If that coordination is impossible, defer.
- [ ] Privately record current effective values from authenticated
  `GET /api/settings`, `GET /api/channels` and `GET /api/backup`
  (the latter uses safe worker ping). For journal checks use an approved
  read-only SQLite query; legacy `GET /api/backup/jobs` returns only the
  latest 100 jobs and uses the ordinary database connection helper, not
  a guaranteed read-only connection. Do not invoke an unverified worker
  status operation.
  Record only the preference values needed below, including each channel's
  original monitoring flag, global auto-record/retry, backup auto/cleanup,
  interval, destination and mirrors if relevant. Keep identifiers and
  destination details private; never export or print whole settings or
  credentials. Record each authorized change and check its actual response.
- [ ] Verify candidate, preserved running image, isolated topology, available
  disk headroom (preflight minimum 20 GiB), and private worker source/config
  rollback materials. Do not start dependency builds, prune or remove media.

## 2. Legacy controls: reduce new admissions, then wait

These are supported controls, **not a drain lock**. Apply only with the
operator's separate explicit approval and only if needed.

| Existing control | Verified behavior and limitation |
| --- | --- |
| Settings → General → **Auto-Record All** | Maps to `record_on_add`. When true, overrides paused channels. The legacy page's toggle only changes CSS: `saveSettings()` is defined but has no UI caller. Do not invent a Save button. Authorized operator can use the supported authenticated `PATCH /api/settings` with only `{"record_on_add":false}`; verify the value by readback. |
| Settings → Recording → **Auto-Retry on Drop** | Same unsaved-toggle limitation. Supported narrow `PATCH /api/settings` with only `{"auto_retry":false}` prevents new retry decisions. An already scheduled retry sleeps, then can start without checking these flags again. |
| Dashboard channel **Active / Paused** switch | `PATCH /api/channels/{id}` with `{"monitoring":false}`; does not stop that channel's active recording. Turn off global override first, then pause only previously enabled channels; verify every flag. An admitted live probe can still start a capture after awaiting its result. |
| Settings → Recording backup → **Automatic sync**, **Automatic verified local cleanup**, **Save destination** | If already disabled, leave unchanged. If enabled, the supported `PUT /api/backup/settings` requires the saved destination and preferences; disabling sync requires disabling cleanup too. It refuses running backup work and revalidates the primary and supplied mirrors, which can contact the provider. Do not clear destinations, change receipts, or perform validation during this review. If an authorized later window cannot disable automation without prohibited provider contact, defer. |
| **Backup job history**, current job controls | Read journal status, including all unfinished jobs. **Pause after current file** is not terminal completion; cancel/resume changes job state and may affect previously approved removal. Do not use either to manufacture readiness. Let admitted work finish naturally; unresolved jobs require separate operator review. |

- [ ] Never use Stop, Kill, deletion, retention, raised disk reserve,
  shortened duration or stalled-capture policy as a drain. Raising the
  reserve can stop existing captures and may trigger automatic cleanup.
  Do not press Record now, Check live status now, Add Channel, Sync now,
  Check all backups, recovery or other work-start controls. Do not use bulk
  record or refresh APIs, config import, direct DB/JSON edits, or fabricate
  a persisted maintenance flag. Do not alter network or signer policy.
- [ ] Verify the temporary settings both in memory and persisted state:
  legacy setting/channel PATCH saves are debounced, so a successful
  response alone is not durability evidence. Ensure no further changes.
  Wait for every admitted capture, start/probe/retry, finalizer, metadata
  task, clip, transcription and backup/worker activity to end naturally.
  Health `active=0` counts only starting/recording; a zero sample, fixed
  sleep or paused monitoring is not positive proof of quiescence.
- [ ] **Stop here if uncertain.** Legacy health and worker ping alone cannot
  establish all in-flight work has finished. The legacy host worker may reap
  stage files while executing otherwise status-like operations; use only
  the reviewed safe ping, not legacy `transcription_status` or an unsupported
  `worker_status`. Even opening a finished recording in the legacy
  player can automatically request `/api/transcription/status`, so keep
  players closed. Confirm all activity by an approved non-mutating method
  or defer. Require the upgraded worker's safe ping to advertise
  `worker_status_protocol:1` before requesting `worker_status`; verify its
  source identity and idle activity after a separately authorized worker
  upgrade. Do not rely on candidate-only status or transcription features
  while still using the legacy worker.

## 3. Controlled replacement and verification

- [ ] Recheck actual readiness, source/image identity, disk and admission
  restrictions immediately before replacement. Legacy absence of durable
  drain and new worker identity will block advisory preflight; do not fake
  readiness or treat that report as a first-upgrade bypass. If any safety
  condition is unverified, leave the existing service running.
- [ ] Create a fresh private online SQLite backup and verify it per the
  runbook; preserve the current JSON compatibility export and prior snapshot.
  Recheck no new work before acting. Only the explicitly authorized operator
  may replace the reviewed recorder and separately coordinate the idle host
  worker. Keep the temporary preferences in effect across startup: the
  first candidate starts without a drain if none was previously persisted.
  Do not restart the signer or recreate unrelated services.
- [ ] Sign in to the upgraded dashboard. **Maintenance drain → Enable drain**
  requires explicit confirmation. This is a new action, not a legacy control.
  The authenticated `GET /api/operations/maintenance` supplies current
  generation; `POST` requires `enabled`, `confirm:true` and
  `expected_generation`. On conflict or uncertain response refresh; never
  retry automatically. Wait for reported ready, zero active/starting,
  finalizing, backup, transcription, clip and metadata work; separately
  confirm new worker source/protocol and idle transfer/transcription/playback,
  no unfinished jobs and no concurrent requests. The gate is not a
  cross-process lock. Unknown, stale or failed status means defer.
- [ ] Verify state loading/export status, private post-startup snapshot and
  continuity comparison (channel/recording identities and primary/secondary
  receipt identities), health, isolation, and authorized behavior checks.
  No live provider test is authorized by this checklist. The synthetic
  cross-version rehearsal is not a production integrity check.

## 4. Restore preferences, release, or defer

- [ ] With the gate confirmed enabled, compare the private preference record
  against fresh settings. Restore only temporary changes with operator
  approval, preserving each original channel flag (including channels that
  were paused), global auto-record/retry and backup policy. Use narrow
  authenticated APIs and readback, not the broad unsaved Settings helper;
  backup policy restoration needs the same destination-validation and cleanup
  consent review. Verify durability. If a value changed independently,
  reconcile with the operator instead of overwriting it.
- [ ] Only after validation and explicit approval, **Release drain** with
  fresh generation and confirmation. It persists across restarts until
  released. Confirm effective preferences and gate status; do not silently
  enable monitoring or automatic sync. If the upgrade is deferred before
  replacement, explicitly review restoration of temporary legacy preferences
  and report any unresolved change, rather than leaving a hidden pause.
- [ ] On failure, keep work paused if authorized and preserve the latest
  state and media. Review rollback separately with fresh evidence; do not
  restart legacy code into a newer gate expecting it to honor that gate.
  Never automatically restore a stale SQLite/JSON snapshot or old settings
  over newer user data. If the candidate has written newer state, check
  compatibility and continuity before any rollback. If safety cannot be
  established, defer and document the remaining blocker.

### Source verification and current decision

Legacy source `d18984c:index.html` (`tgl`, `tglMon`, `saveSettings`,
`saveBackup`) and `d18984c:main.py` (`_check_one_channel`,
`monitor_loop`, `_start_recording_for_channel`, retry branch,
`backup_settings`, `_backup_monitor`, `health`) establish the controls
above. Candidate `ce93a8f:index.html` also has no caller for
`saveSettings()`; its actual maintenance panel uses a separate endpoint.
Candidate `main.py` (`_maintenance_status`, `maintenance_control`) supplies
the authenticated gate. See `DEVELOPMENT_HANDOFF.md` for verified release
artifacts and prior rehearsal. The first upgrade remains an explicit
operator decision; source review cannot establish live quiescence.
