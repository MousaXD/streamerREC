# Offline metadata snapshot, migration and recovery

This is a local procedure for a **stopped, drained** recorder or disposable synthetic test. It never deploys anything, touches media, manages the host worker, or replaces a live metadata directory. Read the deployment runbook for operator-controlled drain, identity checking and upgrade sequencing. An offline lock and the persisted activity fields complement, but do not substitute for, a real drain: confirm no admitted capture, worker, repair or other process can continue work before any authorized upgrade.

## State set and compatibility

| File / schema | Requirement |
|---|---|
| `state.sqlite3` | Authoritative catalog, revisions, backup jobs and signer event journals. A surviving JSON export is not a substitute. |
| `state.json` | Ordinary rollback JSON. The tool will diagnose valid-but-stale JSON, but does not seal an inconsistent state set for migration or restoration. |
| `state.sqlite3.removals` | Exact, full removal chain, retained in the bundle when present. If removal/backup protections exist without it, stop for review. Do not copy a checkpoint tip into this file, truncate it, or edit matching state by hand. |
| `manifest.json` | Hashes and sizes for byte verification; not a signature or independent witness. The tool writes it last. |
| SQLite schema 0 | Existing supplied format. Candidate still reads/writes it. No startup schema upgrade hook was added. |
| SQLite schema 1 | Explicit offline migration on a new copy only. Adds recent-job and terminal-job SQLite indexes, preserving all logical contents and exact JSON/removal bytes. The candidate accepts it. The supplied older binary has not been qualified for this upgrade workflow; use the verified pre-migration set for rollback, never point an older binary at a newer or uncertain live store. |
| Version above 1 | Candidate refuses it; use a binary qualified for that schema or a verified coherent restore candidate. |

Owner lock files, temporary/SQLite transaction sidecars, media, accounts and other non-metadata files are intentionally not included. Preserve account files, cookies, host configuration, keys, worker identities, approved mounts, staging data, provider observations and other state through a **separate** approved private backup. The bundle contains the same private settings and journal payloads as the recorder database; do not upload it, paste it, or share it as a diagnostic. The JSON printed by the utility is aggregate only.

## Safe rehearsal

The following use only disposable test directories. A tip file, when required, must contain the caller-authenticated **current** tip in the checkpoint's JSON shape `{"schema":1,"sequence":<integer>,"sha256":"<64 hex characters>"}`, and be readable only by the current user. Getting the hash from the same bundle or from a local index being investigated does **not** make it independent. For offline fixture tests a generated test tip is used intentionally. Do not claim remote proof or deletion authorization from it.

1. Run the synthetic coverage from the project root:

   ```sh
   python -m unittest discover -s tests -p 'test_state_bundle.py' -v
   python -m unittest discover -s tests -p 'test_state_persistence.py' -v
   python -m unittest discover -s tests -p 'test_removal_checkpoint_witness.py' -v
   python -m unittest discover -s tests -p 'test_deployment_snapshot.py' -v
   python -m unittest discover -s tests -p 'test_deployment_continuity.py' -v
   ```

2. For an existing **stopped disposable fixture**, use a new destination name each time. Put the anchor option before the subcommand. When there is no removal chain the option can be omitted; snapshots can be inspected without an anchor but are explicitly labeled `local_only`.

   ```sh
   python scripts/state_bundle.py --anchor "$TEST_TIP" inspect "$FIXTURE_STATE"
   python scripts/state_bundle.py --anchor "$TEST_TIP" snapshot "$FIXTURE_STATE" "$PRIVATE_STAGE/pre-upgrade"
   python scripts/state_bundle.py --anchor "$TEST_TIP" verify "$PRIVATE_STAGE/pre-upgrade"
   python scripts/state_bundle.py --anchor "$TEST_TIP" migrate "$PRIVATE_STAGE/pre-upgrade" "$PRIVATE_STAGE/candidate"
   python scripts/state_bundle.py --anchor "$TEST_TIP" verify "$PRIVATE_STAGE/candidate"
   python scripts/state_bundle.py --anchor "$TEST_TIP" restore "$PRIVATE_STAGE/pre-upgrade" "$PRIVATE_STAGE/rollback-rehearsal"
   python scripts/state_bundle.py --anchor "$TEST_TIP" verify "$PRIVATE_STAGE/rollback-rehearsal"
   ```

   Expect pre-upgrade and rollback sets to have the same hashes, schema and recorded counts. Candidate should have schema 1, the same logical DB digest checked internally, identical JSON and removal journal bytes, and the same counts. `inspect` and `verify` are read-only (including no new application owner file). A stopped-stage directory is a **candidate**, not an authorization to run it with real paths or promote it. The utility leaves no deployment startup hooks.

3. Stop and preserve originals on any nonzero exit, missing or newer witness, changed inode or unexpected file, insufficient free space, unfinished mutating work, stale export, active owner, invalid journal, hot rollback journal/WAL sidecar, or unsupported schema. Keep uncertain sidecars with the database. If the operation fails after the final manifest link, it reports uncertain publication and tries to withdraw the manifest. Its presence then is **not** proof the final directory sync succeeded, and hashing alone cannot reconstruct that history. Do not use that destination for restore or rerun over it; start from the still-preserved original into a new destination after the storage fault is resolved.

4. For a later **operator-authorized** rollout, confirm versions, worker compatibility and drain readiness using the existing runbook; hold a separately verified rollback set. Before reverting confirm what the candidate has since written, including state unrelated to removals (an unchanged tip is not proof of unchanged catalog, preferences or jobs). If any newer writes exist, do not overwrite them with a stale snapshot. Review reconciliation and compatibility first. No live migration, restore, deployment or destructive test is authorized here.

## Removal journal growth

The application still rejects same-revision protection tampering and compares the complete bounded journal during publication. Packed fixed-width digests reduce in-memory overhead without giving up any historical anchor. Capacity counters signal warning at 75%, critical at 90%, or exhausted; the append rejection directs the operator to preserve the whole state set. The format, cap, complete prefix verification, append-before-SQLite ordering and strict external tip behavior are unchanged.

**No automatic compaction or rotation is enabled.** A safe bounded archive format would need an authenticated historical tip, an exact mapping of existing sequence numbers and historical export projections, a layout old readers cannot mistake for a valid shorter chain, atomic ownership and recovery across both archive and active journal, and end-to-end crash tests at every publication boundary. This implementation does not discard evidence or weaken the full append reread to claim the problem has been solved. Review capacity and storage ahead of time; at exhaustion keep the service from making new backup protection mutations and retain all three files. Never drop historical records, increase the cap by hand or use the tool to certify mounted-cloud durability.

## Database performance scope

Exact job lookups can use the existing primary key. Schema 1 adds optional recent and terminal job indexes for offline-staged upgrades. The store also contains a limited owner/revision/checkpoint-fenced playback delta operation with fixture coverage. It is **not** used by the existing playback endpoint: the durable playback batch must also flush pending unrelated metadata, and the current mutable dictionaries lack comprehensive dirty tracking. The full rollback export and removal projection checks remain. A production incremental snapshot path requires an explicit immutable/delta contract for all callers before disabling the existing full fallback.

Run comparable synthetic measurements with `python scripts/benchmark_state_metadata.py --code-root /path/to/input-source` and again with `--code-root .`. No measured storage outcome from this component benchmark implies a cloud transfer or runtime latency gain. First samples are not cold-cache results.
