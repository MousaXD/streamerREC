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


### Durable local removal admission and completion

The full checksum marker is committed with any new eviction receipt, and
before revalidating an existing receipt. Quick removal persists its pending
error before the local check; both the SQLite commit and rollback export
must be current before beginning that check. The already admitted quick
operation alone may inspect its own exact pending marker without treating it
as settled authorization. The quick local and remote proof identities must
agree, including absence on legacy workers; the previous remote-only sample
could miss a restart between local and remote checks.

No unresolved marker is cleared before the final worker sample or unlink.
The existing public receipt status/playback/selection checks see the marker.
A failed quick removal requires an explicit successful check before another
quick selection; an unresolved full check still cannot be downgraded to
quick mode. Each in-process recording admits at most one backup operation,
including direct internal callers, and retains the busy slot until cleanup.

On POSIX with the required descriptor interfaces, local removal checks the
exact file identity inside a pinned parent directory, unlinks that name,
syncs the directory and confirms absence and unchanged parent identity.
Only then does a durable completion transaction record local_removed_at
and clear the marker. A crash before unlink retains the file; a crash or
failed directory sync/state commit afterward may leave the local path
absent and the durable receipt unresolved. Reconcile via fresh explicit
verification or restore; never retry deletion of an unknown replacement.
An export failure after the completion SQLite commit may leave the older
JSON marker in place. This is conservative, not a successful rollback
export. Windows retains historical path-based unlink behavior, without a
claim of directory fsync durability. No new receipt fields or format.

Neither directory pinning nor the proof sample is an atomic lease against
an external writer, mount/provider change, arbitrary local same-user
attacker, multiple independent application processes, rollback of both
state stores, or uninterruptible kernel I/O. The owner must quiesce all
writers and reconcile persisted markers and loaded worker identity before
rollout/rollback. The old all-absent worker mode is weaker. The scope of
local-removal authorization is unchanged; no cloud deletion or independent
cloud-durability claim follows.

### Interrupted removal continuity and application ownership

The private recording index now retains one bounded latest removal witness,
`backup_removal`, alongside the existing unresolved error/checksum markers.
The witness commits the attempt, mode, canonical pathname, local file and
parent identities, primary/mirror receipt-set digest, and final worker
identity (or the explicitly legacy absent identity). Pending admission and
prepared removal are unresolved; neither is a reusable deletion grant.
Before unlink the application compares the prepared witness, committed
SQLite revision and recording fields, rollback export identity, worker
sample and elapsed deadline. A different revision/export stops the removal.
The final observation remains sampled: an external writer can still race
the last stat and unlink.

A full pending attempt may retry with the original present identity and a
new proof; prepared or quick-interrupted attempts require explicit
verification or restore. Checks record reconciled_present or
reconciled_absent without pretending that absence proves an unlink.
Restore of the exact absent recording records restored. Changed or
reappeared paths require manual review; no automatic adoption of a new
inode, symlinked descendant or replacement directory. Automatic sync and
backup playback do not clear unresolved evidence. Status reports only the
review observation, not its private path or inode fields. The latest
witness is retained, not an append-only forensic history. A later fresh
removal can replace a settled witness.

The application takes a persistent local advisory owner lock before
loading state or sweeping orphan recorders. A cooperating second process
cannot start over the same metadata. Never remove the lock file to recover
from contention. The lock is released by process exit; its identity and
the parent are rechecked. Owner-scoped SQLite writes compare the previously
loaded/committed revision under the write transaction. A competing commit
or invalid owner disables further state saves and admission rather than
allowing stale cleanup to overwrite it. Export publication checks its
own staging and final file identity; a successful database commit is not
by itself a successful export. Startup checks the export for conflicting
or newer removal witnesses before applying database state. A normal
SQLite-ahead publication window is permitted; an ambiguous disagreement
requires operator reconciliation, not import of a potentially stale
receipt. The startup check scans metadata only, parsing the export when
a witness is present (additional time and memory on large indexes).

These fences are for cooperating current applications on trusted local
storage. They are not distributed fencing, do not protect against a
malicious same-user owner replacing lock names, cannot prevent a legacy
binary bypassing the lock, and cannot detect rollback of both state
representations to matching older copies. Windows uses its local advisory
lock and historical pathname-based removal, not POSIX directory-fsync
semantics. Preserve both state representations and quiesce all writers
before any owner-approved rollback; older releases only understand the
existing error/checksum markers. The receipt/worker protocol remains
compatible. No fresh cloud durability, provider authentication, independent
authority or deletion authorization follows from any of these observations.

### Local checkpoint continuity and directory ownership

The current application additionally locks the POSIX metadata directory
itself, alongside the compatible owner filename. A replacement owner name
cannot admit another cooperating process on that directory. The observed
database inode is checked throughout ownership and around SQLite operations;
new databases are created privately, and unsafe existing names, links or
permissions are refused rather than changed through a potentially substituted
pathname. Windows retains the filename-based lock and sampled identities.
Neither mechanism excludes a hostile same-UID writer, directory replacement
or an old binary that does not participate.

The separate private local state.sqlite3.removals file contains a versioned
header and at most 65,536 fixed 72-byte records (less than 4.8 MiB). Each
record commits its sequence, previous chain digest and a canonical projection
of the current removal witnesses, relevant errors, local paths and unresolved
receipt sets. It is not a full metadata or recording archive. The application
appends and fsyncs a changed projection before committing SQLite, and binds the
current tip in the internal _removal_checkpoint setting. Unchanged projections
do not append. An initial legacy baseline is permitted. A torn, substituted,
exhausted or inconsistent journal, missing journal with surviving marker, or
journal-ahead interruption requires manual review rather than silent reset.
SQLite/export rollback to matching old copies is detected while the newer
journal survives. Both metadata representations and the journal must be
preserved for owner-approved recovery; do not truncate the journal to make
startup succeed. The added scan is proportional to the library and serializes
only removal projections, with a per-row limit; changed projections cost a
durable write. Capacity exhaustion intentionally refuses further changes.

The isolated tip()/require_anchor() interface checks an independently retained
and authenticated chain-prefix commitment. It does not fetch or authenticate
an external authority. An old anchor alone cannot establish the latest state;
rollback of all local copies can evade local detection. No protected monotonic
authority is installed. The additional owner/checkpoint observations also
fence backup playback, jobs, catalog recovery, retention, direct deletion and
moves, and narrow (not eliminate) the final stat/unlink race. No evidence
here authorizes a deletion or an actual production rollback.

### Receipt projection continuity (twenty-fourth continuation)

Projection v2 commits primary/mirror receipts, checksum-required and error
invalidations, removal witnesses, removal timestamps, recording IDs, paths
and sizes, even for records without an eviction attempt. The existing
72-byte chain framing and historical v1 digests are unchanged. A v1 tip can
be verified under its original domain; the next successful authoritative
save appends a v2 projection, preserving all previous chain entries. Earlier
v1 entries still attest only their narrower projection.

Under the SQLite writer transaction, the revision CAS and the previously
committed protected projection are checked before appending new intent.
A same-revision conflicting receipt or stale writer cannot bless a new
chain entry. An append followed by a failed metadata commit still requires
reconciliation; it is never truncated automatically. A rollback export
must match the projection at its own known tip, not merely contain a valid
tip string. Unmarked legacy exports can match the initial baseline only.
Startup parses a stable regular export with duplicate-key rejection and
a 128 MiB byte limit, including escaped field names. An export carrying a
checkpoint cannot automatically recreate a missing authoritative database:
SQLite-only job and event history would be lost. Preserve all artifacts.

Current worker sync, metadata update, and mirror publication additionally
sample the returned instance/epoch before committing the receipt. Restore
publication and each remote range delivery check the actual committed
recording fields (bounded SQLite read contention) as well as the in-memory
receipt and worker identity. A committed conflict stops further metadata
writes; a late displaced parent is rejected before the final unlink.
Legacy workers with absent proof identities retain their weaker protocol.
Local collector ownership refusal preserves its existing 409 contract.

The extra projection validation scans the library on save and startup;
per-range checks read one SQLite row, not the whole library. These checks
trade some I/O and stricter availability for continuity. Neither the byte
limit nor the SQLite busy timeout bounds kernel/FUSE stalls; no throughput
or same-UID atomicity claim follows. A hostile writer able to replace all
local artifacts still needs an independently protected current anchor to
be detected. Quiesce old binaries before migration/rollback; old v1-only
implementations cannot validate the new v2 tip. No deletion authorization.

### Final local namespace and committed-witness fences

The current protected row and the exact checkpoint marker are compared using
strict JSON and type-sensitive canonical encodings, not Python's numeric
equality (which equates true and 1). Startup commits an initial protected
legacy baseline and v2 projection before making receipts available. The
rollback export is parsed and checked against the exact prepared row and
current checkpoint before verified removal; its pathname stamp alone does
not establish its content. A substituted export cannot authorize unlink.

A short SQLite BEGIN IMMEDIATE transaction on the existing database holds
the final committed-row/revision/tip check through the local eviction unlink
and directory synchronization, and through the final verified restore
publication. No remote await or recursive metadata save occurs under that
transaction. This excludes other SQLite writers on that database, not raw
file edits, a displaced database, a hostile same-UID rename, or a remote
provider/worker revocation after its sampled proof. SQLite contention is
bounded at acquisition; filesystem and kernel stalls are not bounded.
A failed publication or ambiguous destructive outcome retains the relevant
review/invalidations rather than claiming success.

Existing-receipt sync jobs durably mark the proof unresolved before worker
admission; full checksum-required invalidations survive primary and mirror
receipt commits until successful job completion. Cancellation or failure
cannot leave an older settled receipt merely because the primary transfer
returned. Ordinary retention, pruning and direct deletion share a canonical
regular-file/path check, reject descendant symlinks, shared indexed names,
multiply linked files and backup/capture protection (including an
invalidation with no surviving receipt). A committed-row writer fence
prevents a stale in-memory omission of a receipt from bypassing protection.
Unmanaged deletion still has no cross-system atomic transaction; a crash
or failed fsync can leave a missing indexed file requiring reconciliation.
Legacy non-POSIX pathname semantics have weaker guarantees.

The optional require_current_anchor() interface checks an independently
obtained exact tip rather than merely a chain prefix. It refuses both a
rolled-back local chain and a local suffix that the supplied current anchor
does not confirm. The caller must establish authentication, monotonicity and
freshness; this local comparison installs no protected external authority.
Neither a prefix nor an exact tip is deletion authorization.

### Shared local names and committed removal policy

Verified eviction, ordinary deletion and restore publication now reject another
indexed recording claiming the same normalized pathname. The final SQLite writer
fence examines other committed path values, including escaped JSON keys. Verified
eviction also checks the rollback export for competing names and the exact
selected backup/removal settings, including absent keys, and rejects multiply
linked media at admission and the final inode sample. Restore does not acquire
exclusive ownership merely because its target is absent. These scans are
linear in index size and confined to destructive or publishing operations, not
playback ranges. Lexical normalization is not a complete filesystem alias
detector; a hostile same-UID process and races after the last sample remain
outside the guarantee. Failure after unlink or publication requires
reconciliation, not an assertion that local media was retained.

Queued sync of an existing receipt now preserves its durable invalidation until
primary, migration and mirror positive proofs agree on one worker ticket and
a final post-publication sample succeeds. A failed mirror verification may
invalidate the generation, making a subsequent successful copy insufficient
until retry/check. All-absent legacy tickets remain compatible; mixed tickets
fail closed. No lease or remote deletion authority is created.

### Owned synchronization admission, restart and catalog publication

Queued sync now acquires the per-recording operation owner before saving a
pending marker, even for a first upload with no existing receipt. The job
runner no longer clears admission outside that owner or overwrites the
record's invalidation with a stale failure message. Error details remain in
the job. Pause/cancel continues to drain an already admitted sync file;
task cancellation or a lost proof leaves pending state. A competing owner
retains its busy marker. Current path (including absence), local inode
identity, selected policy, receipt and metadata samples must agree through
mirror work and final ping. Every queued sync receipt publication and
completion compares selected committed policy under the SQLite writer
transaction, after durable admission; the last committed receipt and
checkpoint are sampled before completion. Existing checkpoint projection CAS
remains active. No second unguarded sync save occurs after completion.
All-absent legacy worker tickets remain weaker historical behavior; modern
tickets must agree, and a new attempt needs fresh evidence. A sampled ticket
does not lease remote state or exclude raw/same-UID writers.

Catalog recovery rechecks prospective local path safety and exclusive name
after the final worker ping. New index publication requires the ID absent and
no conflicting committed pathname under the same SQLite writer transaction,
before appending checkpoint intent. A competing committed row is preserved,
and stale metadata ownership requires reconciliation. No full-media reads
or extra filesystem walks on playback. These checks are linear in the index
at publication, not an atomic lease of a future filesystem pathname.

### Completion preimages and authenticated current-tip lookup

The short SQLite writer fence through physical unlink or restore publication
does not extend across the following metadata commit. That commit now has
an exact selected recording preimage, revision, selected policy and exclusive
pathname precondition checked in the new writer transaction before journal
append. Queued synchronization completion checks its own committed recording
preimage after the final worker sample (without an index-wide path scan).
Restore and eviction completion sample the previous rollback export before
commit and before replacing it. A conflict after irreversible unlink leaves
the prepared removal witness, or, if SQLite already committed completion,
the completed witness and conflicting export for review. Never infer local
retention after unlink. Restore preserves the verified published output.
Database UID/private-mode checks now apply at owner and read/writer fences,
not only writes; an exposed inode is not silently chmod-repaired.

Each actual removal-checkpoint append now rereads and hashes the entire
bounded journal on the opened descriptor (up to about 4.5 MiB), compares
the prior-byte digest plus exact entry, and samples its identity. A valid
tail alone was insufficient to detect a concurrent prefix modification.
No change to the on-disk chain format, no truncation or auto-repair. This
adds bounded synchronous I/O on actual projection changes and requires
capacity review; ordinary playback does not reread the journal.

The offline scripts/removal_checkpoint_witness.py interface optionally
checks a fresh independently pinned Ed25519 response to a current-tip
lookup. It binds the installation identifier, nonce and exact tip under a
separate domain, and compares against the unchanged local tip. The
callback receives no proposed tip to endorse. The operator must independently
authenticate the installation identifier and key/rotation policy and supply
an external service with genuinely protected monotonic state. Synthetic
signatures, local journal comparisons and callback timeouts do not establish
this service or a provider lease. The interface is not wired to production
deletion, and its results explicitly grant no deletion authorization.

### Prepared restore and staged-removal continuity

A restore now commits a bounded schema-2 removal witness before linking
the verified output to its public pathname. The witness includes the
prepared file and parent identities, receipt-set digest, attempt, worker
ticket and the previous schema-1 witness if present. The prepublication
worker sample is repeated after durable admission; exact rollback export,
committed protected row, exclusive pathname and policy are checked before
linking. A successful link returns the final one-link inode identity rather
than resampling an arbitrary public name to construct the receipt. Completion
commits that identity and the new receipt signature together, and checks
the named output, indexed record and committed/export evidence again after
asynchronous stage cleanup. An interruption, ambiguous output or failed
commit leaves a quarantine, not authorization to adopt or delete either
file. Even a crash before publication can require explicit reconciliation.
There is no automatic cleanup/adoption of unknown restore stages.

Historical schema-1 restored rows are accepted with their recorded legacy
three-field post-restore receipt signature and matching parent/path, not
the pre-removal inode; this does not strengthen that historical signature
into a five-field observation. New schema-2 rows retain the exact final
five-field identity. Old binaries do not understand schema 2 and must be
quiesced; actual-image rollback and review remain necessary.

Linux removal additionally moves the staged name into a fresh private
exclusive inner directory, using no-replace move, then samples the original
open inode and both directories before final unlink. Substitution at the
first predictable private name is retained rather than unlinked. This is
still sampled: an uncooperative same-UID writer can race the final stat and
unlink, and ctime changes during a legitimate rename/link. No conditional
unlink, external lease or automatic stage reconciliation is implied.

Owner locks must remain private regular single-link files at every sampled
owner check. Committed SQLite guards reject journal-mode drift rather than
attempting repairs. Channel-limit pruning yields after each attempted durable
deletion, recomputes eligible records and checks channel identity/limit and
policy before proceeding, with one in-process owner per channel and an
initial index-size attempt bound. A transaction or kernel operation can
still block the event loop; this is not a throughput or absolute elapsed
time guarantee. Interrupted pruning may require a subsequent capture or
retention pass. The stronger restore fences also add synchronous bounded
export and committed-state reads and can refuse on intervening saves.
