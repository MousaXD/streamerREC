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

## Phase B — preserve mounted backup timestamp evidence on retry

Commit identifier: `Preserve mounted backup timestamp evidence on retry`.

`sync_fast` previously accepted the size of an existing content-addressed object and silently refreshed its timestamp, even when a previous receipt for the same logical object recorded a different timestamp. A local metadata/signature change could route a retry through this path, bypassing the continuity check used by `check_fast` and `sync_metadata_fast`. `backup_worker.py` now retains the expected timestamp when destination, media locator, digest and size match the prior receipt. Existing media with a changed timestamp fails before an rclone operation. Missing objects can be copied from local media; old receipts without timestamps and historical nested layouts remain supported. No new provider requests or video downloads were introduced.

Validation: `tests/test_backup_worker.py -k fast` (3 passed, isolated local directories and empty rclone config); regression covers root/nested destination, unchanged and changed timestamp, missing media, historical receipt, and asserts that no remote video hash is requested. This remains size-and-metadata evidence only, not a cryptographic verification or an attestation that Google Drive has uploaded encrypted content. Cloud completion needs a trustworthy provider-specific observation and a mapping to encrypted objects; a generic Cryptomator mount cannot attest it.

## Phase D/E — correct backup selection and action feedback

Commit identifier: `Make backup actions respect mixed selection eligibility`.

`index.html` previously disabled an entire restore selection if it contained any local recording, omitted some receipt-only recordings from the backup-only filter and could retain hidden selected IDs when opened from a particular library recording. Restore now submits only eligible backup-only receipts, explains skipped items, and displays counts for each action and hidden selection. Row actions share the dispatch eligibility checks, local/favorite states are explicit, and keyboard focus survives list refresh. Explicit full-check single favorite removal remains supported with a clear confirmation; bulk and quick removal retain favorite protection.

Validation: `node tests/smoke_backup_browser.mjs` passed with synthetic fixtures covering mixed payloads, skipped selection, backup-only filtering, focus, deep links and canceled favorite removal. `git diff --check` passed. No production browser, provider request or backup operation was used.

## Phase A/G — publish recovered captures safely

Commit identifier: `Publish verified recovered captures without exposing staging directories`.

The restart and collision fallback paths indexed private `.capture-*` media directly, making the host worker unable to access it. Resolved TikTok captures also lacked durable child-created inode evidence. `main.py`, `recovery.py`, `capture_evidence.py` and `tiktok_capture.py` now publish verified interrupted media to the normal dated parent using an exclusive hard link, with a deterministic alternate on collision. The source remains until the SQLite index and JSON export are durable; an interrupted publication can retry the same inode. New resolved TikTok capture writes ownership evidence before media bytes. No workspace permission changes, recursive removal or overwrite. Unknown artifacts remain for review. Historical finished entries are not automatically migrated: Operations offers explicitly confirmed publication for journal-verified candidates, and the backup dashboard and API exclude still-private paths from backup actions. Archive/restore cannot bypass that review. A publication request itself starts no backup; normal configured automatic backup can subsequently pick up the recording.

Validation: 64 capture/recovery/evidence/remux tests passed using isolated runtime dependencies (including real FFmpeg on synthetic FLV); final ownership (27) and backup API (30) regression tests passed. Both synthetic browser smoke tests passed, including stale candidate, cancellation, session invalidation and mixed backup selection. No production media was inspected or changed. Historical records without sufficient journal evidence or with occupied destinations require manual review; a retained staging link after export/cleanup failure can continue consuming disk space. No schema migration.

## Phase G/J — bound ingress connection lifetime

Commit identifier: `Release stalled and closed ingress connections`.

`ingress.py` previously waited for both relay directions after upstream EOF, allowing an idle client to hold one of the 64 connection slots indefinitely. It also waited for serial socket shutdown without a deadline. The relay now releases upstream-closed sessions promptly, preserves client half-close and response bytes, bounds stalled writes (120 seconds), idle sessions (600 seconds), and concurrent shutdown (5 seconds), and aborts transport on timed-out close. The idle allowance exceeds the existing five-minute backup range-read budget. These bounds may disconnect exceptionally slow or idle clients; no production ingress restart occurred.

Validation: all 6 synthetic ingress tests passed on the host, covering EOF, half-close, cancellation, idle, blocked write and blocked shutdown. No network service was contacted. No schema change; ingress image needs separate operator-controlled build/replacement to activate.

## Phase G — reject malformed origins and bound upload reads

Commit identifier: `Reject malformed browser origins and bound upload reads`.

The hardened middleware parsed attacker-supplied Origin/Referer without handling URL parse failures. It now shares an authority validation helper with cookie-authenticated requests; malformed URLs, userinfo, invalid ports, non-HTTP schemes and foreign authorities fail closed. Native clients without Origin/Referer and same-authority TLS termination retain their prior behavior. Cookie and avatar uploads now read at most their existing size limit plus one byte, instead of materializing an arbitrary spooled upload in memory before rejecting it. This does not impose a transport-level multipart size cap, so oversized requests can still consume temporary disk before endpoint validation.

Validation: all 9 API security tests passed in a disposable offline runtime container, including malformed Origin, TLS-terminated same authority, and oversized bounded reads. No production requests, account data or settings used.

## Phase F — preserve measured like intervals when clipping

Commit identifier: `Preserve millisecond precision in engagement analytics`.

The canonical like sampler stores milliseconds, but binary floating-point subtraction rejected some exact coverage-limit intervals and clipping rounded observations to tenths of seconds, sometimes turning an unobserved gap into a measured interval. `live_features.py` now compares elapsed integer milliseconds and shifts clipped observations by a common millisecond offset. Measured zero remains zero; missing intervals remain missing. Previously rounded historical clips cannot regain lost precision. No provider or analytics schema change.

Validation: 3 new precision tests and 22 existing like, engagement and live-feature tests passed with the isolated runtime dependencies. No fabricated or live provider data was used.

## Phase C — avoid expensive historical receipt scans on discovery ticks

Commit identifier: `Skip historical receipt work between scheduled backup sweeps`.

The 30-second discovery tick previously re-stat'ed media and regenerated metadata digests even for already-receipted and failed records that could not qualify for a fresh upload. `main.py` now skips them before eligibility and receipt status work until the periodic sweep. New completed and interrupted captures still qualify immediately; periodic retry and cleanup gates are unchanged. The regression in `tests/test_reliability_upgrade.py` counts receipt status calls and checks both the fresh and periodic job contents. All 15 reliability tests passed in isolated runtime dependencies. For a 1,000-entry historical library with no new candidates, this eliminates 1,000 unnecessary receipt status evaluations per discovery tick (operation count, not measured wall-clock throughput); the inexpensive dictionary scan remains.

## Phase J — verify candidate build storage headroom

Commit identifier: `Check candidate storage on the local Docker daemon`.

`scripts/build_candidate.py` previously checked free space only at the checkout, although temporary build context and Docker data can live on different filesystems. New builds require 20 GiB free at each location, validate a local Linux Docker Unix socket and accessible daemon data root, and fail with a sanitized diagnostic if headroom cannot be established. File verification containers use `--pull=never`; existing candidate revalidation does not require new-layer headroom. This is advisory point-in-time headroom, not a reservation or proof against a deliberately forwarded socket/custom remote builder.

Validation: 11 candidate-build and 7 deployment-preflight mock tests passed, including inaccessible filesystem and endpoint cases. No live preflight or image build was executed. The running recorder image has a revision label that is not present in the local Git history, so it cannot currently be used as a source-verified deployment base. Do not bypass that provenance gate.

## Phase E/B — bounded mounted-backup playback

Commit identifier: `Stream mounted backup ranges without full-video checks in quick mode`.

Mounted playback previously hashed an entire video before returning the first range and after the five-minute full-check cache expired. The new explicit worker protocol `read_range_fast` uses only the requested media range, current file size and recorded timestamp, pinned file identities, approved mount identity, and a bounded metadata digest. A separate 64-entry metadata verification cache expires after 60 seconds (no sliding expiry), invalidates on change or error, and never populates the full-media cache. The API selects this path only for bandwidth-saving mode with a current compatible quick receipt, checks worker capability by legacy-safe ping, and fails closed on missing receipt evidence or unsupported worker. Full-check mode and remote provider range behavior remain unchanged. The player explains the selected verification mode and lack of whole-video or cloud durability proof. Range headers are bounded before integer parsing.

Validation: 13 fast playback and 8 worker diagnostics tests, 16 reliability API tests, and viewer browser fixture passed. Synthetic tests prove exact requested range reads, no full-video hash or rclone invocation, metadata cache reuse/expiry/invalidation, mode and receipt checks, capability mismatch, and no fallback. Real FUSE/cloud bandwidth and latency were not measured; OS or mount readahead and uninterruptible filesystem calls remain possible. Same-size, preserved-timestamp corruption is outside quick-check assurance. Host worker and recorder require coordinated upgrade.

## Phase B/E — recover mounted backup catalogs without downloading video

Commit identifier: `Recover mounted backup catalogs with metadata-only evidence`.

Previously, bandwidth-saving mode disabled catalog recovery because the only worker operation verified every video's complete contents. `backup_worker.py` now implements an explicit `catalog_record_fast` protocol. It pins and bounds the small JSON read, verifies its receipt digest and content-addressed path, checks the approved mount identity and video size/current timestamp without opening the video, and rejects changes during the operation. `recovery.py` accepts this evidence only through explicit quick recovery; recovered entries are backup-only, have no invented full verification or local removal timestamp, and retain validated recording metadata and analytics. `main.py` binds the job to the approved root or historical nested destination, persists its verification mode, rechecks policy before and after requests, and rejects unsupported worker versions without falling back to a full checksum. Existing full verification and historical journal jobs remain supported. The UI adds the approved historical catalog selector, explicit confirmation, disabled reasons and stale-response protection. Historical capture publication now also honors maintenance and state-load failure before creating a link.

Validation: all 50 worker tests passed locally with isolated rclone configuration; 34 backup API, 19 recovery validation and 27 capture ownership tests passed in disposable offline runtime containers; backup browser fixture passed, including historical scope, explicit confirmation, missing capability, cancellation, and stale responses. Tests assert the worker never opens video in quick recovery, and reject changed mount, metadata, size, or identity. No live mount, media or provider was accessed. Quick catalog recovery establishes a currently observed timestamp because an absent index has no previous receipt to compare; it does not detect prior same-size modification or prove Google Drive upload completion. Both worker and recorder need coordinated upgrade. No schema migration.

## Phase I — repair stale end-to-end HTTP fixture

Commit identifier: `Exercise viewer HTTP status validation in offline media smoke`.

The complete offline recording smoke recorded and finalized real synthetic MP4 but failed its expected room-info/likes assertions. The fixture curl executable supplied JSON without the HTTP/proxy status emitted by curl's `--write-out`; the existing production probe correctly rejected this incomplete evidence and fell back to yt-dlp. `tests/smoke_live_features.py` now emits the successful synthetic status and timing fields. No production probe, refusal handling or test assertion was relaxed. Rerun passed pairing/replay protection, actual FFmpeg recording, concurrent viewer and like observations, authenticated range playback, drain with active media, restart persistence and generation-matched release. No external provider contacted.

## Prioritized backlog

1. Capture finalization and restart recovery: avoid indexing private staged media as a normal backup source; preserve ownership evidence and historical artifacts, recover only through explicit authorization or verified normal crash handling.
2. Mounted backup receipt continuity and timestamp changes: keep quick operations metadata-only; distinguish mount evidence from cryptographic integrity and provider upload completion. No cloud durability attestation available from the mount alone.
3. Library backup actions: mixed-selection eligibility, clear skip reasons and safe confirmation, particularly favorites and backup-only media.
4. Security: review malformed origin handling, upload bounds and filesystem publication; review legacy non-hardened egress separately.
5. Broader integration and deployment review; provider-specific reliability, signer build, actual cloud upload completion, sustained load and browser coverage need separate evidence.

Deployment is deferred to the operator. Follow `docs/deployment-runbook.md`, preserving the current image, worker source and a fresh private state snapshot; never restore stale state automatically. No automatic deployment added.
