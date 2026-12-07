# StreamRec autonomous audit — 2026-12-07

## Baseline and safety

- Started from clean `main` at `0ff6d05`, matching remote. Reviewed both GitHub workflows: routine pushes run integration checks; image publication is manually dispatched. Neither checked-in workflow deploys production.
- Recorder and ingress/egress reported healthy; recorder restart count zero. User-level backup service active. A bounded recorder log sample contained no matched traceback/error/warning markers. These are sampled health observations, not proof that every recording or upload is correct.
- Host was already using swap. Limit development to bounded synthetic tests in disposable offline containers and small host fixtures; defer heavy local builds when competing with recordings. No production configuration, recordings, database, mounts, backups or services changed.

## Phase C/H — reduce SQLite snapshot write amplification

Commit identifier: `Reduce SQLite snapshot write amplification` (use Git history for the exact hash).

Every save previously deleted and reinserted all entities, including immutable historical media metadata, regardless of changes. This added journal writes and synchronous I/O to routine recording checkpoints. `state_store.py` now takes the writer lock before comparing IDs, deletes only absent entities and conditionally upserts changed/new payloads. Revision, event append and orphan cleanup remain in one transaction. No schema migration or change to the legacy JSON export; it still serializes the full snapshot.

Validation: `tests/test_snapshot_write_efficiency.py` (2 passed, host synthetic fixtures); `tests/test_state_persistence.py` (10 passed, isolated existing runtime image, no network, synthetic temporary storage). Tests independently count INSERT/UPDATE/DELETE triggers and verify rollback of an unsuccessful journal append. Existing migration, backup job retention and SQLite/JSON error semantics passed.

Measured on the host with 1,500 synthetic recording entities, 80 samples per entity, five saves each changing one row. Baseline median 357.4 ms and 15,000 entity mutations total; candidate median 72.9 ms and 5 entity mutations. This trigger-instrumented microbenchmark is not an end-to-end or production latency measurement. Serialization and ID scanning still scale with library size. Existing SQLite schema and rollback reader remain compatible.

## Prioritized backlog

1. Capture finalization and restart recovery: avoid indexing private staged media as a normal backup source; preserve ownership evidence and historical artifacts, recover only through explicit authorization or verified normal crash handling.
2. Mounted backup receipt continuity and timestamp changes: keep quick operations metadata-only; distinguish mount evidence from cryptographic integrity and provider upload completion. No cloud durability attestation available from the mount alone.
3. Library backup actions: mixed-selection eligibility, clear skip reasons and safe confirmation, particularly favorites and backup-only media.
4. Security: review malformed origin handling, upload bounds and filesystem publication; review legacy non-hardened egress separately.
5. Broader integration and deployment review; provider-specific reliability, signer build, actual cloud upload completion, sustained load and browser coverage need separate evidence.

Deployment is deferred to the operator. Follow `docs/deployment-runbook.md`, preserving the current image, worker source and a fresh private state snapshot; never restore stale state automatically. No automatic deployment added.
