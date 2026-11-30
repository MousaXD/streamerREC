# Legacy first-upgrade admission audit

**Decision: no supported race-free, non-interrupting admission pause exists in the old recorder.** Do not treat a quiet health response, disabled automation, or the candidate's maintenance gate as proof that the running legacy process cannot start new work. The first replacement needs a separately authorized maintenance window and explicit acceptance of the remaining interruption/missed-capture risk; otherwise defer. This audit authorizes no live changes.

## Exact evidence

Source: `d18984c804a6b769f9f04f9abaed6c6aadba464d` (line references below are to this revision, not the candidate). Existing local image `streamerrec-streamrec:rollback-d18984c`, ID `sha256:5cc3855a9224b8b8836fa96860f592288bb309d3b0e18c00472c494c6aee259e`, contained `/app/main.py` with SHA-256 `7bb2843754615651297f5c646a17fa35652745d055ec9d465b7780e36699dd72`, identical to `git show d18984c:main.py`. `latest` pointed to that same image at audit time; this alone does not establish the identity or activity of a running container.

| Admission or activity | Legacy source evidence | Consequence |
|---|---|---|
| Common capture start | `main.py:1318–1351`: per-channel lock, existing recording pointer, disk reserve; no global admission gate or monitoring check. Creates a starting record and schedules `run_recording`. | Disabling monitoring is not a prohibition on starts. |
| Monitor | `2160–2228`: reads monitoring and `record_on_add` before `await probe_live` (2185); after await checks only channel identity and existing recording pointer (2197), then starts if live (2209–2216). `2231–2245` gathers checks for a previously selected set. | Probe begun before a pause can admit after it. |
| Retry | `1996–2030`: checks `auto_retry` and monitoring before sleeping; on wake checks channel presence and pointer only (2025–2027). | A scheduled retry can admit after both switches are disabled. |
| Manual / add / refresh | `2508–2521`, `2630–2637`: manual and bulk record ignore monitoring. `2433–2444`: background metadata auto-start checks monitoring, explicit `record_now` schedules unconditional admission. `2591–2600`: refresh checks flags after metadata await but common admission itself has no gate. | UI cooperation reduces risk but is not an admission barrier; previously queued tasks are not cancelled. |
| Reserved start | `1394–1431`, `1441–1461`: provider await checks stopping/channel/pointer, not monitoring. `1639–1664`: status becomes recording before subprocess creation returns. | A previously admitted start can proceed to capture after pause. |
| Disk reserve | `1284–1295`, `1328–1330`, **1705–1708**: common admission and running size poll use the same predicate; poll calls `_stop_rec` on insufficient free space. | Raising reserve to block starts is unsafe: it stops existing captures. |
| Backup | `3342–3365`: auto-sync gate before awaited cleanup validation; eviction branch rechecks policy, then falls through to pending sync without rechecking auto-sync. `3200–3228`, `3285–3291`: manual launch/resume has no global gate. | Automation switch cannot guarantee no new backup job, and existing work continues. |
| Transcription / clips | `4216–4243`: transcription checks active captures, awaits worker status, then reserves job; no maintenance gate. `4255+`: clip endpoint can admit independent FFmpeg work. | Neither is prevented by monitoring or backup switches. |
| Finalization | `1792–1819`: status can become terminal before finalization; `1820–1955` includes cleanup, remux/conversion and duration probe. `1955–1976`: pointer release and debounced save. `2783–2785` tracks finalization separately. | Zero active captures does not establish quiescence. |

## Supported controls and observations

`PATCH /api/channels/{id}` with monitoring false (`2492–2505`) and `PATCH /api/settings` (`4377–4384`) are preference updates, not barriers; their saves are debounced (`378–392`, `677–684`). `PUT /api/backup/settings` (`3413–3463`) validates the destination, refuses changes during a running backup and persists its update. `POST /api/backup/jobs/{id}/control` (`3264–3291`) supports pause/cancel at item boundaries: the job only checks pausing/cancelling before its next item (`3139–3165`, `3181–3197`). These controls are not authorized for production use by this audit. Stop/kill/delete controls are not equivalent to an admission pause: stop and kill explicitly call `_stop_rec` (`2338–2341`, `2524–2554`); deletion can stop an existing recording. Do not use those, disk exhaustion, reserve manipulation, process freezing, network disruption, hidden state edits, or live code injection as substitutes.

`GET /api/health` (`4642–4651`) counts only starting/recording status. `GET /api/channels` (`2454–2487`) includes current pointers and status, which can help observe finalization while the pointer remains; it does not enumerate queued monitor probes or sleeping retries. `GET /api/backup` (`3368–3394`) reports app progress and worker ping, not all queued or independent host activity. Terminal recording rows and worker status are observations, not a lock. The duration backfill (`2702–2713`), clip tasks, viewer/event collectors, deferred saves and host activity are not represented by the health count. A fixed quiet interval is not a proof: the monitor's subprocess timeout occurs **after** semaphore acquisition (`1108–1112`, `843–848`), and probes may have multiple awaited stages. Retry delays are configurable. Repeated snapshots can increase confidence, but cannot provide an atomic handoff.

Legacy shutdown itself is not a natural drain (`103–155`): it cancels backup/transcription and background tasks, calls `_stop_rec` for active recorders with PIDs, clears unspawned starts, waits only briefly for active statuses, and saves. Startup sweeps orphan recorders (`104–108`). A restart during a race can therefore interrupt a capture or finalization. The new maintenance gate can protect admissions **after** the upgraded app is running; it cannot be invoked on the old process. No supported legacy maintenance endpoint exists.

## Isolated reproduction

Four characterization tests passed against the exact rollback image. No subprocess captured media, no external RPC or provider request was performed, and all mutable state was synthetic. The tests assert the observed legacy behavior, not a desired fixed behavior:

1. Suspend monitor probe with an event; use legacy preference handlers to disable monitoring, `record_on_add` and `auto_retry`; observe health active=0; release the synthetic live result; observe one admitted auto recording.
2. With those preferences disabled, a manual recording request still creates a starting record.
3. Suspend automatic cleanup validation; change synthetic auto-sync/cleanup flags; release result; observe an attempted sync launch (mocked).
4. A terminal recording in `_finalizing_ids` produces health active=0.

Reproduce from the repository root with the already-present rollback image, no build, no production mounts:

```sh
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,size=32m \
  --mount type=bind,src="$PWD/tests",dst=/audit-tests,readonly \
  -e RECORDINGS_DIR=/tmp/fixture -e STREAMREC_HARDENED=0 \
  -e STREAMREC_LEGACY_AUDIT=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -e PYTHONPATH=/app:/audit-tests -w /app --entrypoint python \
  streamerrec-streamrec:rollback-d18984c -m unittest test_legacy_admission -v
```

The opt-in test is skipped on normal candidate discovery and asserts the exact legacy source hash when enabled. Retry, reserve, shutdown and other paths above are source-audited, not live fault-injection tests. No production activity snapshot was collected by this worker; a current zero count, if obtained independently, would not remove the race.

## Additional cross-version diagnostic blocker

Legacy `backup_worker.py:413–419` age-reaps matching stage files **before** inspecting the requested operation. Unknown operations therefore are not safe capability probes. The real socket handler's `ping` branch (`535–536`) bypasses that dispatcher; `transcription_status` (`541–542`) does not. Candidate storage review and transcription status must use only `ping` against a legacy worker and call the respective status operation only after an exact integer protocol advertisement. A malformed or missing advertisement means staging is unavailable, not empty, and transcription status returns HTTP 503 rather than guessing the engine is unconfigured. Separate RPCs do not create an atomic worker-version lock; mixed-version replacement must follow the coordinated upgrade/rollback runbook, not be performed concurrently with diagnostics.

## Remaining decision

There is no verified zero-interruption first-upgrade path under current constraints. Keep production unchanged unless the operator explicitly authorizes a first-upgrade maintenance window, including how to handle late starts, active captures and unfinished work, and accepts the risk that the legacy process cannot be atomically drained. The candidate's persisted admission gate is useful for later upgrades but is not retroactive. This is a release/activation decision, not a request to change legacy settings now.
