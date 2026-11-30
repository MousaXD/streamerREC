# Coordinated recorder and host-worker upgrade

This runbook does not authorize an upgrade or activate maintenance. The
currently deployed legacy recorder cannot enforce the new maintenance gate
until it has itself been upgraded. A momentary zero active count is not a
safe admission lock. Do not interrupt active recordings or silently change
monitoring settings to bootstrap the first upgrade.

For the optional monorepo signer profile, use the separate
[unified signer deployment plan](unified-signer-deployment.md). Staging
that service does not start it or change the recorder upgrade procedure.

## Preconditions

1. Verify a clean integration branch and its tested candidate source commit.
   Keep the running image under a named rollback tag. The candidate must be
   built and checked with `scripts/build_candidate.py` (or a validated canonical
   build if dependencies changed), and pass offline lifecycle and capture tests.
2. Run the read-only advisory preflight using the actual candidate and rollback
   revisions. It checks image files/layers/configuration, the recorder's current
   isolation and expected mounts, SQLite integrity, runtime and persisted active
   counts, pending jobs, backup/transcription idle status, free space and a
   persisted maintenance gate. Worker discovery uses legacy-safe `ping` only;
   `worker_status` is requested only when ping advertises integer
   `worker_status_protocol: 1`. On an unidentified legacy worker, transcription,
   playback and source identity are unknown. Do not probe unsupported status
   operations: the old dispatcher may age-delete staged media before returning
   a response. It cannot authorize deployment or prove runtime
   quiescence. It returns exit status 2 for a blocker or unverifiable result.

   ```sh
   python3 scripts/deployment_preflight.py \
     --candidate-revision <tested-source-commit> \
     --rollback-image <preserved-running-image-tag> \
     --rollback-revision <running-source-commit>
   ```

3. For a release that already supports the maintenance endpoint, an authorized
   authenticated operator may explicitly enable drain, after accepting that
   new broadcasts will not be captured while it is enabled. Current captures
   must finish naturally. Wait for the runtime maintenance status to report
   ready, and separately verify the host worker is idle and no other operators
   are making mutations. The gate stays on across restart until explicitly
   released. A paused/interrupted backup job may still need separate review.
4. For the **first** upgrade from the legacy recorder, coordinate a maintenance
   window with the operator to prevent new admissions using supported existing
   controls; verify all captures, starts, finalizers and jobs have ended before
   replacing the container. Turning off monitoring and automatic retry is not
   an admission lock: old probes or retry sleeps can complete after settings
   change, and manual routes remain available. Do not raise the free-space
   reserve to inhibit admission; the old capture loop uses it to stop active
   recordings and the backup monitor can trigger cleanup. See
   `docs/legacy-admission-audit.md` for the exact legacy races. Do not assume the new drain is already available,
   write a hidden state flag to the live database, or forcibly stop recordings.
   If admission cannot be safely prevented, defer the upgrade. Never alter the
   isolated network or signer restart policy to make the upgrade possible.

## Private snapshot and rollback

Create a fresh online SQLite backup immediately before the authorized upgrade.
The source database can contain sensitive settings; never print its bytes,
copy it into a public test fixture or commit it. Use a private ignored folder
with mode 0700, umask 077, an exclusive destination, and redirect the stream
directly to disk. Verify with `scripts/snapshot_database.py <file> --check` and
ensure the output has mode 0600. Preserve the prior backup. A failed or partial
stream must not be used. Preserve the exact running host-worker source and
service configuration privately as well: its Python files execute on the host,
not from the recorder image, and a running worker may predate the checkout.
Do not run the worker installer merely to inspect its state; it restarts the
worker.

The service's source files in the current checkout may no longer be the files
loaded by the running legacy process. Git retains the historical source set,
but without an import-time fingerprint that is not proof of the loaded code.
Preserve known-good source and reviewed service configuration before restarting.

## Replacement and post-checks

Use an explicitly reviewed Compose image override or equivalent controlled
local image selection for only the recorder service, with no dependency
recreation or network/mount/security configuration changes. Confirm exact image
IDs, source revision and rollback path before applying it. Coordinate host
worker restart only when it has no active backup or transcription. Verify
startup health, worker protocol, database integrity, active counts and actual
configured service topology. Do not restart the signer as part of the recorder
upgrade. Preserve maintenance until checks finish, and explicitly release it
only with operator approval. Never restore a stale snapshot over newer state
as an automatic rollback.

Take a second private verified snapshot after startup, and compare:

```sh
python3 scripts/verify_continuity.py <before.sqlite3> <after.sqlite3>
```

The comparison reports only aggregate counts of missing channel/recording IDs
and missing or changed remote receipt identities, including secondary copies.
Changed verification timestamps and local signatures are not receipt identity
changes. An equal count alone is insufficient. Any difference requires review;
this is not proof of remote data integrity or an authorization to delete media.
Confirm genuine recording/playback and applicable backup behavior before
synchronizing a verified deployment to the remote repository. If a safe
deployment cannot be achieved, preserve the candidate and document the blocker.
