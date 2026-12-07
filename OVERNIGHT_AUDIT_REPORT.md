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

## Second pass — bounded multipart intake

Commit identifier: `Bound multipart upload intake before parsing`.

FastAPI parsed multipart bodies and allocated temporary spool files before the endpoint-level file limits could run. `main.py` now places an ASGI upload admission guard inside authentication and trusted-host checks. Cookie, avatar and platform uploads accept at most their existing file limit plus 64 KiB multipart overhead. Declared over-limit or ambiguous lengths are rejected before reading; chunked bodies are counted, with four concurrent admissions and a 30-second intake deadline. Complete bounded bodies are replayed to the parser; rejected/disconnected bodies never reach it. The same guard limits other API multipart content. The existing file limits still apply. This deliberately trades a bounded in-memory copy for preventing parser spool allocation on rejected bodies; it is not a general JSON-body cap or a complete HTTP server resource limit. Slow legitimate uploads may need retrying.

Validation: four new synthetic ASGI tests and all nine API security tests passed in an offline disposable runtime container. Tests cover declared/chunked oversize, malformed framing, disconnect, timeout, cancellation, concurrency, successful real multipart routing, and authentication before body admission. No production requests. No schema or image recipe change.

## Second pass — stream SQLite snapshot serialization

Commit identifier: `Stream entity serialization into SQLite snapshots`.

Conditional UPSERT reduced disk writes in the first pass, but `_save_snapshot` still materialized a list of all encoded historical recording payloads. `state_store.py` now streams each JSON entity into executemany, keeping reconciliation, writer lock, revision, signer append and rollback semantics. No schema change.

Validation: four snapshot tests passed, including bounded peak allocation and late encoding failure rollback. Old/new/old source compatibility on synthetic SQLite and job journal passed with integrity check. On 512 synthetic recordings with 400 observations each (10.6 MB encoded payload), median of three one-row saves changed from 128.66 to 112.49 ms (~12.6% lower). Separate tracemalloc peak incremental Python allocation fell from 10,777,700 to 116,883 bytes (~98.9% lower). These figures exclude the already-resident library and SQLite native memory. Full JSON export and serialization CPU still scale with total history; production latency was not measured.

## Second pass — close the recorder Docker context gap

Commit identifier: `Include chat replay in the restricted Docker build context`.

Hosted integration run `47898484186` at `763fb98` succeeded in source review, signer and Windows jobs but failed at the recorder Docker build: `/chat_replay.py` was missing from the context. `chat_replay.py` is tracked and explicitly copied by Dockerfile, but `.dockerignore` omitted it. Added the exact filename to the closed allowlist and a regression checking every explicit COPY input for recorder, ingress and egress recipes; broad inclusion rules remain forbidden. The new test passed. No runtime directory, credentials or recordings were added to the context. A later run `47899926957` reported startup failure with no jobs, so hosted validation of this correction is still required. Canonical build was not rerun on the production host.

## Second pass — preserve approved mount identity throughout backup work

Commit identifier: `Keep backup verification bound to the approved mount identity`.

Worker operations first checked a receipt's expected filesystem identity, then independently sampled the mount and could inadvertently accept a different filesystem as the new baseline. Reproduced synthetically with expected identity A followed by B/B. `backup_worker.py` now binds the initial snapshot to the approved identity and rechecks after final media/metadata observations for verification, catalog, restore, sync, legacy reuse and replication. Both replication endpoints remain bound; checksum playback cache keys include mount identity and pinned-path checks surround range reads. Remote-range operation rejects mounted paths, avoiding accidental bypass. Metadata-only consistency checks now validate receipt and both generated digest and length, without claiming remote verification. Quick operations still do not hash the remote video. Legacy receipts without an identity retain their initial observation semantics. These checks cannot make mount identity atomic across an external rclone subprocess or detect an A-to-B-to-A transition between observations.

Validation: all 58 host worker tests passed (19.245 s), including eight new regression methods across mount drift, full/quick playback, catalog, replication, metadata and final stat; empty temporary HOME/rclone configuration, synthetic local aliases, two permitted CPUs, bounded timeout. No actual remote or production mount access. No worker protocol or schema change.

## Second pass — bind publication to the reviewed inode and size

Commit identifier: `Pin capture publication and preserve historical authorization`.

Staged publication previously re-opened a pathname after ownership validation, and a completed historical entry retaining a capture journal could be published automatically at startup. `main.py`, `recovery.py` and `capture_evidence.py` now bind recovery to the journal workspace identity and reviewed byte count, keep the Linux media descriptor open through exclusive procfd/linkat publication and fsync, validate destination directory identity, and recheck the exact two links before retiring staging. Source removal precedes removal of verified evidence; unknown sidecars/artifacts remain. Ordinary capture/remux publication also links the opened inode on Linux. Finished journals are retired to explicit review rather than auto-published; interrupted active captures retain normal recovery. `tiktok_capture.py` handles short writes and errors on no progress rather than dropping bytes. No directory permission changes or historical production modifications. Non-Linux retains checked pathname fallback, and no local checks constitute an atomic defense against an unrelated process with write access to the same directories.

Validation: 29 ownership, 12 evidence, 22 recovery validation, 5 private TikTok and 18 BIGO integration tests (86 total) passed in isolated runtime containers. Synthetic cases cover file swaps at link, changed reviewed bytes, missing public link, unlink failure, exact two-link proof, short writes, failed index commit and historical completed journal authorization. Initial new fixture had a stale channel recording pointer and rejected before reaching its intended race; corrected fixture and asserted publication call. No live provider or production recording used.

## Second pass — discard superseded backup status polls

Commit identifier: `Prevent stale backup polls from replacing saved settings`.

An earlier GET of backup status could complete after a successful settings PUT and replace the newly saved destination/policy in the browser. Cold-start polling also bypassed the busy guard, and an explicit post-job refresh could be silently dropped. `index.html` now uses abort/generation invalidation, a single-flight poll guard even before initial data, explicit refresh supersession, save-time admission, stale state on failed save, and logout cancellation. Unsaved draft values survive ordinary polling. The server's existing authoritative mutation checks remain necessary; aborting a browser request does not prove server-side work stopped.

Validation: real headless Chrome synthetic fixture `node tests/smoke_backup_browser.mjs` passed, including held responses before/after save, cold poll overlap, refresh precedence, draft preservation and logout. Node syntax check and scoped diff check passed. No production browser. Full status payload is still fetched on the visible pane's normal interval; reducing that workload without weakening action eligibility remains a separate task.

## Second pass — reuse observations within backup status responses

Commit identifier: `Reduce repeated backup dashboard receipt evaluation`.

The dashboard polled each eligible recording's local path up to eight times and reconstructed/hashed its receipt metadata repeatedly. The response also assembled rows before awaiting the worker ping, so a concurrent settings change could mix an old row decision with a new destination. `main.py` now observes the local path and metadata once per row, tallies status counts in the same pass, and constructs the rows after the ping. Working rows do not advertise quick-removal readiness. Destructive action admission retains independent live eligibility, signature and receipt checks; no inter-request cache was introduced.

Validation: all 36 backup API tests passed, including new call-count, working-row, changed-metadata and concurrent-policy regressions. In the same CPU-limited isolated runtime, a synthetic 251-row library (250 rows with 400 viewer samples each), no worker/network, five measured calls per version: median status computation 484.67 ms before versus 131.42 ms after (72.9% lower in this fixture); local path evaluations 2,008 to 251 and metadata evaluations 753 to 251. This is not a production latency or bandwidth measurement. Full payload serialization and full library traversal remain; no receipt/schema change.

## Second pass — enforce the restricted build context before hosted builds

Commit identifier: `Gate hosted builds on the Docker context regression`.

The context regression added in the earlier phase must run before the Docker build, rather than only inside an image after successful compilation. The existing GitHub-hosted, read-only `source-review` job now runs it before the dependent build jobs. No new trigger, privilege, runner, publication, deployment or production connection was added. The release workflow remains manual with reviewed-SHA and successful-CI gates. The static test passed, and a network-disabled scratch Docker context export using only an archived source tree matched all 24 explicit recorder/ingress/egress COPY inputs byte-for-byte. This validates actual build-context handling, not a canonical runtime build.

## Second pass — locked dependency advisory review and signer URL fix

Commit identifier: `Update signer URL parser to patched release`.

On 2026-12-07 the public OSV query returned no matching advisories for the 41 locked Python package/version pairs or the separately pinned yt-dlp 2026.11.23. Only public dependency identifiers were submitted. The locally cached RustSec database (2026-12-01) identified RUSTSEC-2026-0592 in `url` 2.5.8 (stack overflow in nested blob URL origin evaluation). A targeted Cargo update changed only `url` to 2.5.9 and `form_urlencoded` to 1.2.3, including their registry checksums; the repeat RustSec scan found zero matching vulnerabilities or warning groups. Yank checks were disabled for the offline advisory scan. No provider requests or production installation occurred. A zero-match scan is not evidence that all packages, transitive bundled binaries, base images or OS packages are secure.

Validation: locked targeted registry resolution and network-disabled compilation succeeded for the signer `ttl-live-events` emote test target on Rust 1.97.1, using a disposable archive, one compilation job and bounded resources. Thirteen tests passed, including URL host/obfuscation validation; eight failed because the required `.pb` fixture files are absent from the tracked source tree. This is an existing fixture availability limitation, not a green signer suite. The targeted patched dependencies compiled successfully; full broker and canonical signer image builds remain unverified. Separate signer build/review is required before any future signer deployment.

## First-pass integration review (historical)

- Tested committed engineering source at `4ba0640` using `git archive` in a disposable container with the existing runtime dependencies. No network, no production volumes, read-only root, dropped capabilities, CPU/memory/process limits and private temporary files. Python discovery: **611 tests, 573 passed, 38 skipped, zero failures**. Skips include host-tool-dependent tests, optional signer fixtures and legacy-specific cases. This was not a newly built candidate image or a production test.
- All **50** host backup-worker tests passed separately with an empty isolated rclone configuration. These overlap the Python suite and are not additional unique tests. Full worker paths were exercised on synthetic files, not the real mount.
- Four standalone frontend tests passed: backup controls, library/session/operations, viewer/playback and responsive frontend design. The separate account browser smoke requires a dedicated browser debug port and disposable server/account; a bare invocation failed before connecting because the required port was absent. It was not run against production. Account and API security unit tests and isolated pairing/media HTTP smoke passed.
- Hardened startup/HTTP health, graceful shutdown and empty SQLite integrity passed. Full recording/analytics/restart smoke passed after correcting the stale curl fixture, committed as `e361496`. No production response, cookie or provider data was used.
- Reviewed the combined source diff, compatibility of full/quick receipts and persisted jobs, maintenance admission, no schema migrations, and worker capability negotiation. `git diff --check` passed with the repository's CRLF convention. No Dockerfile, dependency, Compose or GitHub Actions changes. No secrets or runtime data staged. Hosted CI completion, canonical image build, cross-version image rehearsal, signer build and live-provider behavior have not been established.
- Final read-only production sample: recorder container ID and start timestamp match the initial sample; recorder healthy with zero restarts, ingress and egress healthy, host backup user service active. Last 200 recorder log lines within ten minutes had zero matched warning/error/critical/traceback markers. Root filesystem had approximately 45 GiB free and host retained several GiB available memory; swap was still in use. These are point-in-time observations, not an uninterrupted recording or upload guarantee. No production service, configuration, database, recording, encrypted backup, or mount was restarted, redeployed, edited, transferred or moved by this audit.

## First-pass commit ledger

| Commit | Independently validated improvement |
| --- | --- |
| `9f931b9` | SQLite snapshot write amplification |
| `cccea59` | Preserve mounted timestamp evidence on retry |
| `d4645fc` | Mixed backup selection and action eligibility |
| `d0057e0` | Safe recovered capture publication and historical review |
| `4856d55` | Ingress relay shutdown and idle bounds |
| `533dbc4` | Malformed origin handling and bounded uploads |
| `5e319a5` | Millisecond analytics precision |
| `05f5a09` | Avoid expensive historical checks between backup sweeps |
| `a88e6b4` | Candidate build local-daemon storage headroom |
| `471a2f0` | Mounted backup range playback without full-video checks |
| `4ba0640` | Metadata-only mounted catalog recovery |
| `e361496` | Correct offline viewer HTTP status fixture |

Each listed commit was pushed without force and remote `main` was checked against the committed revision. The handover documentation commit follows these engineering commits.

## Second-pass integration review — 2026-12-07

- Reconciled clean local and remote `main` at `763fb98` before starting. The source revision recorded on the running recorder image does not resolve in the shallow local repository; it was not present in the inspected local reflog or advertised remote refs. An exact bounded `git fetch --no-tags --depth=1 origin <recorded-revision>` was rejected by the remote with `not our ref`. This does not establish that the original source is irretrievable from an operator's independent archive. Do not manufacture a matching label or assume the runtime image corresponds to a nearby commit.
- Full Python discovery at `e01d2e7`: **642 tests, 604 passed, 38 skipped, zero failures**, 38.861 seconds, from a Git archive mounted read-only in the existing runtime dependency image, network none, CPU/memory/PID caps, private tmpfs. All 58 host-worker tests also passed (19.245 s), using synthetic local files/aliases and empty isolated rclone configuration. These overlap the Python suite; they are not additional unique tests. No real backup destination, provider credentials or production data were used.
- Targeted recording/ownership/evidence/recovery/TikTok/BIGO integration suites: 86 tests passed. Multipart and API-security targeted suites: 13 passed. Backup API: 36 passed. Snapshot tests: 4 passed. These overlap full discovery. The backup browser regression passed in headless Chrome, including stale-response and explicit-refresh races.
- Closed the earlier account-browser gap: the actual account-chip click, password confirmation, password change, old-session/password rejection and new-password login all passed against a fresh disposable hardened server. The backend ran network-none with a private Unix socket; a loopback relay and headless browser ran inside a separate user/network namespace. No published host port, production account, existing browser profile or real provider was involved. Fixture container and temporary files were cleaned up.
- Source-level upgrade/rollback rehearsal passed for `763fb98` -> `e01d2e7` -> `763fb98`: three network-none containers with archived source overlays, one disposable synthetic recording directory, and the same existing dependency runtime. Authenticated library access, backup-only receipt entries, local HTTP range playback, maintenance gate, SQLite continuity, all original receipt identities and generated media SHA-256 passed. This is a useful compatibility result, not a rehearsal of the unknown running-image source or separately built canonical images.
- The restricted Docker context now includes all 24 explicit COPY inputs, verified with the static regression and a scratch Docker context export. The pre-build hosted gate passed locally; source-tree review and both source-review unit tests passed. Combined CRLF-aware diff check passed. No runtime data, private fixtures, credentials, or deployment files were staged. Only the source-review step changed in the push-triggered CI workflow. The manual, reviewed-SHA image publication workflow is unchanged and neither checked-in workflow connects to or deploys production.
- Pinned dependency advisory results: Python lock and standalone yt-dlp pin returned no matching OSV advisory; the targeted RustSec URL-parser patch removed the one detected advisory. Signer dependency compilation passed; 13/21 targeted tests passed and eight reported missing binary fixture files absent from the tracked tree. This is not a full signer pass. Canonical recorder/ingress/egress/signer images were not rebuilt on this host; no production tag was replaced. Hosted CI is not green: first-pass run `47898484186` failed at the missing `chat_replay.py` Docker context input; that source cause is fixed. Subsequent runs `47899926957`, `47900298753`, and `47900772957` concluded `startup_failure`; `47900231301` was still queued at the final inspection. No success on the current exact revision was established. Do not infer the cause of the startup failures or waive the release gate.
- Final bounded read-only production check: original recorder container and start time (18:10:12 UTC) unchanged, zero restarts, recorder/ingress/egress healthy, host backup user service active. Last 190 recorder log lines within ten minutes had zero warning/error/critical/traceback matches. Root filesystem had about 44 GiB free; approximately 7,988 MiB available RAM and 3,268 MiB used swap. The audit used disposable constrained workloads and did not restart, deploy, alter, move, remove, or upload production recordings, state, backup objects, mounts, service configuration or credentials. Point-in-time health is not a recording-by-recording or cloud durability guarantee.

## Second-pass commit ledger

| Commit | Independently validated improvement |
| --- | --- |
| `b839c32` | Bound multipart intake before parsing |
| `1826145` | Stream SQLite entity serialization |
| `b770ff8` | Include chat replay in restricted Docker context |
| `52db07f` | Bind backup checks to approved mount identity |
| `b112ab3` | Pin capture publication and preserve historical authorization |
| `e0c7d58` | Reject stale backup status polls |
| `d0aaf21` | Reduce repeated dashboard receipt evaluation |
| `e82a49b` | Run Docker context regression before hosted builds |
| `e01d2e7` | Patch signer URL parser dependencies |

All nine engineering commits were pushed individually without force and verified against remote `main`. This integration/handover documentation is the subsequent commit.

## Google Drive upload-completion evidence design

Current quick checks observe mounted plaintext-path size, timestamps, local signatures, mount identity and metadata receipt consistency. None attests that the encrypted objects have reached Drive. Google Drive's documented `files` resource exposes server-side object ID, size, MD5 (binary content where available), SHA-256 (where available) and `headRevisionId` for binary files: https://developers.google.com/workspace/drive/api/reference/rest/v3/files . A future opt-in evidence mechanism could consume a trustworthy uploader completion event with exact encrypted object identifiers, expected ciphertext lengths/hashes and revision linkage, then obtain provider metadata for those exact objects without fetching the video. A complete recording also depends on the required encrypted metadata/directory objects. Plaintext receipt MD5 cannot be compared directly with encrypted cloud-object MD5. The current mount interface supplies no reliable mapping or atomic commit signal for that set; matching a filename, empty queue, elapsed time, mtime or mount health is insufficient. Missing identity/revision/hash evidence, stale events, partial object sets or unavailable provider metadata must result in `unknown`, not durable. A local directory identity observation also cannot rule out all remount races (including an A-B-A transition). No production Drive/API calls, new credentials, uploader integration or automatic removal policy were introduced. Preserve explicit operator confirmation for quick removal, and separately authorize any future end-to-end nonproduction cloud validation.

## Third pass — stop ownership and silent recorder shutdown

Commit identifier: `Keep capture startup ownership until bounded stop completes`.

Shutdown previously marked pre-spawn recordings completed and released their channel without telling the asynchronous startup task to stop. Cancellation during provider resolution also bypassed the child/finalizer cleanup, and an already spawned silent process could ignore a graceful stop indefinitely while its stdout iterator blocked. `main.py` now records stop intent during shutdown, rejects released/stopped starts before provider lookup and after asynchronous resolution, and retires only the still-owned startup pointer on cancellation. A separate watchdog escalates a requested stop after ten seconds while the child remains live; the recorder task retains responsibility for reaping and publishing owned media. Background poll, duration and stop tasks are joined before finalization. POSIX process groups now use `start_new_session=True` rather than the unsafe threaded-process `preexec_fn`. No production process was signaled.

Validation: seven targeted Python suites passed (97 tests before the two additional real-child/early-stop cases), then all 21 reliability tests passed including a real isolated Python child ignoring SIGTERM, forced termination/reaping, no signal after observed exit, pre-spawn cancellation and no provider call after stop. The watchdog is intentionally not an unconditional stall-stop policy: existing user-selected stall and storage-stop policies remain authoritative. If an OS-level uninterruptible child cannot be reaped, no guarantee of prompt termination is made. Windows behavior still requires a successful hosted Windows job.

## Third pass — bound ordinary JSON request intake and streaming deadlines

Commit identifier: `Bound JSON request intake without blocking empty controls`.

FastAPI model routes previously read an unbounded JSON body before validation; capability/collector streaming routes had byte limits but no total intake deadline. The existing upload middleware now limits ordinary API mutation bodies to 8 MiB (account requests 64 KiB), rejects ambiguous/oversize framing and slow intake, and releases JSON intake slots before long-running endpoint work. Empty HTTP controls such as recording stop remain available independently of the intake pool. Existing multipart per-file/overhead caps and parser cleanup are retained. The pairing and collector routes authenticate before their own bounded streaming read; they now have a 30-second total deadline, check size before extending the buffer and reject recursive malformed pairing JSON. This is not a complete server-level connection quota; already-parsed body objects and ASGI transport buffering are additional memory. Large config imports above the new cap require splitting, not a bypass.

Validation: 46 targeted tests passed across upload admission, API security, chat replay, engagement and live features. New tests cover declared and chunked JSON oversize before parser admission, empty stop with a saturated intake pool, slot release before handler work, invalid capability before intake, and stalled raw-stream deadline. No production API requests.

## Third pass — backup frame integrity and pinned restore publication

Commit identifier: `Require complete backup frames and pin restored media before publication`.

An EOF-terminated but syntactically valid JSON request could reach the host worker mutation dispatcher without its LF delimiter. A per-recv timeout also permitted indefinitely drip-fed frames, while the bridge's final wait_closed could block trying to flush cancelled output beyond the deadline. The worker now requires a bounded complete frame within an absolute 30-second read deadline and rejects recursive input; the bridge bounds request/response size, validates LF and a strict boolean success field and aborts the one-shot transport on exit. An already admitted complete request may still finish after its client disconnects; no unsafe cancellation of a committed remote operation is implied.

Restore previously closed its verified media descriptor and reopened a pathname before publishing a stage token. It now keeps the verified inode pinned, uses descriptor-based chmod/fsync and Linux procfd/linkat publication with a pinned stage directory, and checks identity/size/timestamp and link count before/after publication. Existing tokens are never overwritten; ambiguous failure leaves any public token for review, not automatic deletion. Non-Linux has a guarded pathname fallback; no claim against arbitrary same-UID external mutations or transient mount swaps.

Validation: 61 host backup worker tests and four new socket-bridge tests passed using local synthetic aliases, private empty rclone config, two CPUs and bounded process memory/time. New cases cover incomplete and drip-fed frames, blocked-socket timeout and cancellation, invalid response, pre-publication path replacement and replacement exactly at link. No production cloud/mount requests, transfers or receipt changes; no protocol-version or schema migration.

## Third pass — accessible player dialog and stale playback-request cancellation

Commit identifier: `Own player dialog focus and abort superseded viewer requests`.

The player declared aria-modal but did not move focus, prevent background keyboard interaction or restore the opener. Closing/reopening also only invalidated the viewer request token without aborting the expensive GET, and an old transcript-search continuation could seek a newly reopened same-ID player. The frontend now focuses Close, temporarily marks background siblings inert, wraps Tab/Shift+Tab, restores the connected opener or active navigation control, clears the modal without stale focus on logout, aborts superseded viewer requests, and guards the exact player generation before deferred seeks. It retains the existing 10-second request timeout. Browser cancellation is not proof that server-side work was interrupted.

Validation: updated real headless Chrome viewer smoke passed in a private network namespace with synthetic fetch responses, including existing sparse/zero/refusal/backup playback cases, held-response abort, same-ID reopening, late response rejection, focus trap and restoration. The first new reverse-Tab assertion had only one visible control in its loading fixture; corrected it to expose the synthetic download link, then reran successfully. Node syntax and diff checks passed. Other modals, secondary player requests and actual remote playback load remain separate targets.

## Third pass — compact compatibility export

Commit identifier: `Encode compatibility state compactly one entity at a time`.

The full compatibility JSON export used Python's indented iterator encoder, incurring repeated small writes and whitespace for each nested analytics field. The new encoder retains the same JSON object structure, ASCII escaping and ordering, encodes one entity at a time using the compact encoder, and retains the private temporary file, flush/fsync and atomic replace. It does not accumulate a second serialized full library. The largest individual entity still determines the temporary encoded-string cost; this is not incremental persistence.

Validation: all 12 state-persistence tests passed in an isolated runtime. New cases verify Unicode, nested backup metadata, zero-valued analytics, legacy JSON import and a late serialization failure preserving the prior export. A synthetic 512-recording library with 400 samples per recording, three non-durable exports per variant in the same 0.75-CPU/512-MiB container, produced median times of 2,231.68 ms before and 172.15 ms after (92.3% reduction); export bytes 27,377,021 before and 13,835,117 after (49.5% reduction). Traced incremental Python peak allocations were 65,405 and 61,126 bytes respectively. These are synthetic fixture results, not production latency or total process memory measurements. SQLite schema and export semantics are unchanged; human-readable whitespace changes.

## Third pass — Windows capture evidence compatibility

Commit identifier: `Compare Windows capture evidence timestamps consistently`.

Hosted run 47903206038 at the previous handover revision e29a05e completed Linux integration (including canonical recorder build), signer (including canonical runtime build/inspection), and source review successfully. Its Windows job failed in `test_child_evidence_precedes_first_media_read_and_marker`, with `ValueError: Capture evidence could not be verified`. The CPython v3.12.10 source establishes that Windows `win32_xstat` copies birth time into legacy ctime while `_Py_fstat_noraise` uses `FILE_BASIC_INFO.ChangeTime` (see [posixmodule.c](https://github.com/python/cpython/blob/v3.12.10/Modules/posixmodule.c#L2138-L2149) and [fileutils.c](https://github.com/python/cpython/blob/v3.12.10/Python/fileutils.c#L1117-L1122)). Comparing complete raw signatures across these APIs therefore rejects valid evidence. Normalize Windows cross-API signatures to explicit birth time (legacy fallback); keep device/inode, mode, link count, size, mtime and same-descriptor ctime checks, and retain POSIX behavior. No proof fields or stored schema change. This addresses the identified defect, not every possible Windows filesystem discrepancy.

Validation: all 13 capture-evidence tests, including the simulated CPython discrepancy and unchanged fail-closed comparisons, and all 61 BIGO tests passed in isolated Linux. Added the actual capture-evidence suite to the existing Windows hosted job, retaining the original failing BIGO test; native Windows execution and green exact-revision CI remain pending. No test was skipped to make this fix pass.

## Third pass — privacy-safe signer fixtures and CI coverage

Commit identifier: `Generate synthetic signer fixtures and exercise them in offline CI`.

The source-only release deliberately excludes historical capture/transport corpora and other private artifacts, but numerous Rust tests still referenced the absent files. The prior signer job exercised only the live API and one discovery refusal test, not the missing fixture targets. Generate deterministic protobuf inputs in Rust test support using synthetic identifiers, placeholder chat, reserved .invalid URLs, deep nesting, malformed/unknown envelopes and fixed literal expected values. Generate nine synthetic signing replay cases in an exclusive disposable directory. Retain independent Node/Java/player oracle comparisons as explicit ignored tests requiring separately approved external oracle data, not decoder-generated expectations. An existing explicit load-stress test remains ignored. Fixture-export example is synthetic-only and refuses an existing output directory. No runtime signer changes, dependency/lock changes, provider requests or captured data introduced. Do not equate schema-based synthetic normalization coverage with real-provider parity. Unvalidated native/discovery/WS/research/mobile/embedded fixture edits were discarded; remaining fixture-dependent targets are still outstanding.

Validation: exact final 18-path signer source overlay compiled and passed 180 tests, 0 failed, 4 ignored: ttl-live-events 87 passed/1 ignored, ttl-live-core 9/1, ttl-sign-core 66/2, ttl-sign-replay 4/0, ttl-sign-server 14/0. `make-fixtures` example compiled as test harness, not executed. Command: `cargo test --locked --offline -j 1 -p ttl-live-events -p ttl-live-core -p ttl-sign-core -p ttl-sign-replay -p ttl-sign-server --lib --tests --example make-fixtures -- --test-threads=1`. Disposable source/target/HOME/TMPDIR and loopback-only network namespace, low priority, two CPUs, 1.5-GiB process address-space limit, one job, 150-second hard deadline and host-headroom guard. Compilation took 130 seconds. No registry or provider access in the final combined validation. Formatting, diff and source-path policy checks passed; lock SHA256 unchanged. Added the same selected targets to the existing network-none hosted signer test step; exact-revision hosted result remains pending. Historical parity tests compiled but were not executed.

## Third pass — integrated evidence and handover (2026-12-07)

Started from clean main at `e29a05e87df8c473191653e3eda19641bfc0a915` matching origin/main. Seven independent engineering commits were pushed and remote-verified, followed by this documentation-only handover commit:

| Commit | Validated change |
|---|---|
| `ded7fff` | Startup ownership, pre-spawn cancellation and bounded child stop |
| `349c09d` | JSON intake bounds and empty control availability |
| `78c84e7` | Complete backup socket frames and verified-inode restore publication |
| `f7ad426` | Modal focus ownership and superseded player-request cancellation |
| `6a52d7a` | Compact per-entity compatibility JSON export |
| `843735b` | Windows capture-evidence timestamp compatibility |
| `b1ca394` | Synthetic signer fixtures and offline CI selection |

**Final engineering revision:** `b1ca394c6a6742442021e777f5cfe481c8c771f3`. Full archived-source Python regression with the existing runtime dependency image: 660 discovered, 622 passed, 38 skipped, 0 failures, 39.997 seconds. Container network-none, read-only root and source, no capabilities, private tmpfs, 0.75 CPU/768 MiB/128 PIDs. Host worker suite: 61 passed; socket bridge: 4 passed; targeted Rust: 180 passed, 4 explicitly ignored; real headless Chrome viewer smoke passed. These targeted results overlap Python discovery where applicable. Source-path/history review and Rust formatting passed, no Cargo.lock change, no schema migration. `git diff --check` (CRLF-aware) passed. New source files and tests contain synthetic fixtures only, not production data.

**Source-level compatibility rehearsal:** exact previous handover `e29a05e` -> `6a52d7a` -> `e29a05e`, using only disposable archived-source overlays and a fresh generated fixture directory. Authentication, library/backup-only visibility, local HTTP range, maintenance admission, SQLite record identities, original receipt identities, and synthetic media SHA256 all passed across upgrade and rollback. Compact JSON import and partial export failure have separate persistence regressions. No actual running-image rollback or remote backup operation was attempted.

**Hosted CI investigation:** GitHub run [47900772957](https://github.com/MousaXD/streamerREC/actions/runs/47900772957) was labeled startup_failure despite successful source-review, Linux and signer jobs; Windows BIGO failed and old logs were unavailable. Run [47903206038](https://github.com/MousaXD/streamerREC/actions/runs/47903206038) at e29a05e subsequently provided the exact Windows ownership-evidence failure, with successful canonical recorder build, offline Linux regression, browser suite, signer builder and canonical signer runtime build/inspection. [47904289359](https://github.com/MousaXD/streamerREC/actions/runs/47904289359) at ded7fff passed all four jobs, but [47905094433](https://github.com/MousaXD/streamerREC/actions/runs/47905094433) at 349c09d reproduced the intermittent ownership failure (child evidence plus HLS/remux integration). The 843735b correction passed the native Windows job including the expanded evidence suite in [47905964839](https://github.com/MousaXD/streamerREC/actions/runs/47905964839). Latest engineering revision [47906100288](https://github.com/MousaXD/streamerREC/actions/runs/47906100288) has passed source-review and native Windows, with Linux/signer still in progress at the last observation. This resolves the observed Windows regression in tested runs, not the historical GitHub startup classification itself. Do not assert green final-revision CI or final canonical build until all required jobs actually succeed, including the newly expanded signer targets. No manual release workflow dispatched or image published. Only routine hosted tests were expanded; publication remains manually gated and neither workflow deploys production.

**Provenance remains a hard blocker:** running image ID `sha256:55e50a650ac47b89e18f51b456a6ad3a29583e9b0bb5828011a0df3044ecc6d5` labels source revision `2158d0b9af11145a1d59dde9fe5e576191d0dc96`; local Git is shallow and that commit still does not resolve. The prior exact fetch was rejected and the GitHub commit API returned 404 this pass. These observations do not prove no independent archive exists. The exact loaded worker revision and effective Compose overrides also require independent verification. Host root filesystem remains 91% used with 44 GiB free and about 3 GiB swap in use; canonical local builds were deliberately deferred to hosted/dedicated capacity. The running image was used only as a read-only dependency substrate for separate network-none test containers; no production container rebuild or restart. No base-image advisory clearance, live-provider qualification, cloud upload-completion proof or whole-workspace signer qualification is claimed.

**Final bounded production observation:** recorder container `deb93f7ce3765d920670d2b1a5667f27dd7fcd2f2739587754f0cf7db74dfdf8` retains its baseline start `2026-12-07T18:10:12.383880585Z`, zero restarts and healthy status. Ingress and egress healthy; user backup service active. Latest bounded 10-minute/200-line recorder sample contained zero warning/error/critical/traceback matches. These are point-in-time observations only. No production configuration, service, database, credentials, mount, media or backup changed or copied; no provider traffic from development. No local full remote video read, no deletion-policy change, no automatic cloud durability claim. All worker tasks ended and unvalidated signer experiments were discarded.

## Fourth pass: capture, receipt, playback and library integrity

Baseline: clean, remote-verified `229e2e19134469116e06a744af98a8ae574ed224` (31 cumulative audit commits). Both push/PR CI and manually gated image publication workflows were reviewed again: neither deploys production. No publication dispatch, local image rebuild, service restart, production data transfer, database migration, or backup modification was performed.

### Independently reviewed engineering commits

| Commit | Confirmed cause and correction | Verification |
|---|---|---|
| `833430a` | Delayed retry and monitor admission were independent; cancellation could release capture ownership before process exit. Introduced a shared per-channel exponential short-capture cooldown (15–300 seconds at the default policy), attempt identity checks under the admission lock, shutdown admission gate, and retained PID/journal/ownership until the child is actually reaped. Verified offline/long capture resets the streak; explicit user stop is excluded. | 108 focused tests across six suites, then all 24 monitor tests after adding the stale delayed-attempt lock regression. Hosted run 47908213563 passed. |
| `c7db98a` | Local edits preserving size/mtime/inode could reuse the old content hash. Rehash each retry from a pinned local file and recheck device/inode/size/mtime/ctime throughout the copy and metadata commit. Remote and full-mounted range verification caches publish only after successful fresh reads, and a generation guard prevents older work from restoring invalidated proof. | 66 worker tests and four bridge tests passed; same-size restored-mtime edit, racing copy, and overlapping verification regression cases. Hosted run 47908547428 passed. |
| `056dcd6` | Secondary player requests outlived close/reopen or query supersession, and stale playback-write failures could alter a new player generation. Abort superseded transcript/chat/highlight/engine reads, bound highlights at 10 seconds, force a current viewer refresh after successful subtitle/transcription mutations, retain late-response identity checks. Submitted mutations are not canceled. | Two isolated sequential Chrome viewer smoke runs passed. |
| `0b4da2d` | The recorder's metadata-only receipt reuse and quick-removal paths could still accept a preserved-mtime local edit. Check local content before reuse, quick checks and explicitly confirmed quick removal; refresh remote metadata after local hashing and recheck local identity before durable receipt storage/removal. Strip legacy prior signature when requesting a sync so old workers cannot take the unsafe hash-reuse shortcut. Worker returns separate media and metadata verification results; older worker response remains supported. UI explicitly distinguishes local hashes from remote size/timestamp/metadata checks. | 39 backup API and 66 real local worker tests passed. Hosted run 47909633022 passed. |
| `4163a86` | Reverted accidental line-ending normalization outside functional changes in the preceding commit, without rewriting published history. | Scoped diff review; hosted run 47909705098 passed. |
| `e6cc5c0` | Added three literal numeric protobuf wire cases with independently specified expected JSON: duplicate Unicode content, signed sentinel/negative clamp, large exact IDs, explicit zero index, unsafe URL handling, unknown enum/field and mixed malformed/unknown/valid batch modes. No provider captures, SDK or production encoder generated these oracle vectors. | 90 events tests passed, one existing historical oracle ignored; formatting and source-path/history checks passed. Hosted run 47909758667 passed, including signer and canonical recorder builds. |
| `db56b03` | Historical account grouping performed two local availability observations for each admitted row; public row serialization repeated path checks and live peak aggregation allocated a temporary sample list. Observe local media once per finished recording for group admission and reuse a fresh observation within each public row. One peak/count traversal and iterator chaining preserve summaries. | All 26 library tests passed. Synthetic 1,200 recordings × 80 observations: 2,400 → 1,200 local observations; median 210.12 → 166.00 ms (21.0% reduction), identical account summaries. Bounded 0.75 CPU/512 MiB isolated runtime, three measured runs after warm-up, same filesystem callback for both variants. No cross-request cache. |
| `c1145a8` | Local preview accepted malformed range grammar (missing/repeated unit, signed integer, oversized numeric input) and could stream a newly replaced pathname after response creation. Share strict single-range parsing with backup playback; invalid range returns 416 with size. Reject nonregular local media and pin/check identity on opening range reads; reject truncation. Existing valid range semantics retained. | 23 reliability tests passed, including malformed headers, correct explicit/suffix/open-ended bytes, replaced path refusal and directory refusal. Real authenticated FFmpeg HTTP range smoke passed. |

**Compatibility and safety:** no schema change or receipt field removal; the additional worker response field is backward compatible. Existing explicitly authorized quick removal still requires cloud-completion confirmation and fresh remote metadata. Local rehashing adds local disk work and can increase retry/check latency for large recordings; it does not read remote video content. No new automatic deletion or false cloud durability claim. A failure after a racing copy may leave an unindexed immutable backup object; no automatic deletion of such objects. Cache invalidation is not a guarantee of continuous remote integrity. The new range identity check covers local range streaming, not every same-user mutation race or full-body FileResponse/download path. Client abort does not prove server cancellation; writes across tabs remain a separate ordering issue. A child stuck in uninterruptible OS I/O may retain ownership and fail to exit within shutdown deadline; do not infer a safe restart from a timeout. Backoff is process-local; further long-outage/disconnect, sustained playback stress and disk-reserve fault coverage are still needed.

### Fourth-pass CI reconciliation, tests and rehearsal

- Third-pass engineering run [47906100288](https://github.com/MousaXD/streamerREC/actions/runs/47906100288) at `b1ca394` and exact 31-commit handover run [47906694513](https://github.com/MousaXD/streamerREC/actions/runs/47906694513) at `229e2e1` both passed all four jobs (source review, Linux recorder, signer, native Windows). Earlier outstanding Linux and signer results are resolved, not presumed. The signer job includes the expanded synthetic fixture suites; 180 selected tests previously passed, and three more independent literal events cases are now covered. Canonical recorder and signer runtime builds were performed by hosted jobs; no production-host canonical build or image publication.
- Final engineering revision `c1145a8bc4fe45f51bafe57a40f217bffd4c6d23` hosted run [47910361748](https://github.com/MousaXD/streamerREC/actions/runs/47910361748) completed **success in all four jobs**. The Linux job completed canonical Docker build, offline regression and viewer/media integration; the signer job completed builder and runtime build/inspection; Windows capture evidence passed. Intermediate `db56b03` run [47910060082](https://github.com/MousaXD/streamerREC/actions/runs/47910060082) failed only the library browser fixture at Chrome spawnSync ETIMEDOUT; source-review, signer and Windows passed. The same library fixture passed locally and in the final engineering CI run. Retain intermittent runner timeout as an observation, not a proven source defect or proof that future runs cannot time out. No test timeout/assertion was relaxed. A subsequent documentation-only handover commit must acquire its own green CI if selected as the deployment revision.
- Integrated archived-source Python discovery at `c1145a8bc4fe45f51bafe57a40f217bffd4c6d23`: **674 discovered, 636 passed, 38 skipped, 0 failed**, 43.564 seconds. Network-none, read-only source and root, no capabilities, 0.75 CPU/768 MiB/128 PIDs, private 1 GiB tmpfs. First run with 256 MiB tmpfs failed transcription fixtures' temporary-space admission (6 failures, 3 errors); corrected only the disposable tmpfs capacity and reran. No safety threshold or tests changed. Targeted counts above overlap discovery. Separate host worker tests used private empty rclone config and synthetic local aliases, low priority/two CPUs and bounded process memory/deadline.
- Three browser smoke suites passed: viewer, backup, and library/session, using sequential bounded Chrome in isolated network namespaces. Real FFmpeg synthetic capture, HTTP authenticated MP4 range, viewer/likes, pairing and maintenance drain/restart smoke passed. All process restarts were exclusively within disposable fixtures.
- Source-overlay rehearsal: exact baseline `229e2e1` → `c1145a8` → `229e2e1`, separate source archives, disposable state and preserved synthetic media, network-none. Authenticated library, local playback and receipt entries passed at each stage; original SQLite recording and receipt identities and media SHA-256 preserved through candidate and rollback. This is not a rehearsal against the actual running-image source.

### Provenance and bounded production observations

The same immutable running recorder image still labels revision `2158d0b9af11145a1d59dde9fe5e576191d0dc96`, absent from local Git. Previous exact fetch rejection and remote 404 remain evidence of an unavailable source, not an equivalence to any nearby commit. A bounded legacy-safe ping advertised worker status protocol 1 and idle transfer; a subsequent bounded status response reported idle transfer/transcription/playback. Its four-file startup fingerprint matched the complete source set at `7fc1e8c0fb30b0bbce3fcc02da84a622bc2c1a93` (17 complete historical source-change revisions compared; missing older source sets skipped). This is a useful rollback source-set candidate, **not** proof of complete loaded code, interpreter/dependency environment, executable, service configuration or effective Compose settings. The fingerprint is a worker-reported observation, not an independent memory inspection. Reconfirm privately in an approved maintenance window. Do not replace the worker from the current checkout just because this observation matched. Actual running-image rollback and exact effective configuration remain blocked.

Bounded final recorder inspection: unchanged container identity/start time (2026-12-07T18:10:12.383880585Z), restart count 0, healthy. Ingress/egress healthy; host worker active. A 200-line, ten-minute bounded log sample had zero matched warning/error/critical/traceback markers. Host approximately 44 GiB free on root (91% used), ~6.5 GiB available memory and ~3 GiB swap in use. These are sampled observations, not guarantees about every capture/upload. All development used resource-limited disposable environments and no production media or database access.

### Dependency and operating-system advisory inventory

Queried OSV public package/version data for all 311 pinned versions (Python lock, standalone yt-dlp pin, registry-sourced Cargo lock entries; 285 Cargo entries in total). No Python/yt-dlp matches returned. `serde_json` 1.0.154 matched [RUSTSEC-2026-0649](https://api.osv.dev/v1/vulns/RUSTSEC-2026-0649) (RawValue validation) and [RUSTSEC-2026-0650](https://api.osv.dev/v1/vulns/RUSTSEC-2026-0650) (stack-exhaustion denial of service); both list 1.0.157 as fixed. Treat the findings as release risks; absence of other matches is not a security clearance.

**Rust remediation attempted but not merged:** crates.io registry confirmed 1.0.157 is available, not yanked, checksum `debc07d7854b58dfc9e9b75c1ed833dbc8fa7e5a1458fc0c7e33d217567eb9cc`. OSV returned zero matches for that exact version. In a disposable archive, `cargo update --offline -p serde_json --precise 1.0.157` changed only the locked version and checksum (285 entries, other dependencies unchanged); locked broker/events dependency-tree resolution succeeded. The low-priority one-job, two-CPU, 1.5 GiB process address-space-limited offline compile built patched serde_json, sign-core, live-events and discovery, but hit its 150-second hard timeout in the remaining broker graph before any tests ran. No compiler error was observed before timeout, but partial compilation is not validation. The temporary archive/cache was removed; no Cargo.lock or manifest change was retained. Validate this exact targeted update in an isolated dedicated runner, including the broker/events and full selected signer suites, then rerun the advisory check and canonical build before merging. Do not deploy the known affected locked version as a security-approved release.

A fresh network-none container from the existing recorder dependency image, without any production mounts, reported Debian 13/trixie. Bounded OSV source-package checks returned advisory matches for curl 8.14.1-2+deb13u7, ffmpeg 7:7.1.5-0+deb13u1, glibc 2.41-12+deb13u5 and openssl 3.5.9-1~deb13u1; none for ca-certificates 20250419+deb13u1. In particular [DSA-6684-1](https://api.osv.dev/v1/vulns/DSA-6684-1) lists FFmpeg fixed in 7:7.1.6-0+deb13u1 and [DSA-6682-1](https://api.osv.dev/v1/vulns/DSA-6682-1) lists OpenSSL fixed in 3.5.10-1~deb13u1. These version-level results need reachability/severity and vendor backport triage. They describe the existing dependency image, not the current canonical build package inventory. Require a new canonical artifact inventory/SBOM and advisory review for recorder, proxies and signer on dedicated capacity. No host package update, image-layer modification or unsafe base-image upgrade was attempted.

## Prioritized remaining work

1. **Deployment provenance and safe admission (blocker).** The running recorder image's source revision does not resolve locally and the exact remote fetch was rejected. Preserve its actual image and loaded worker version; recover and verify their source from an independent archive before choosing a source-layer upgrade. The running Compose service uses configuration beyond the repository-default file. Review all original Compose files, environment and overrides privately. Never replace them with guessed defaults. If exact source cannot be recovered, an independently built canonical candidate requires a separately reviewed compatibility/rollback plan using the preserved actual production image and worker, not a guessed historical revision. Source-overlay rehearsals passed between earlier audit commits and between 229e2e1/c1145a8; none unblocks the unknown running-image provenance.
2. **Historical capture publication.** After a safe upgrade, use Operations review only for entries with verified staging ownership and explicit operator confirmation. Ambiguous artifacts need separate review; do not chmod, scan or bulk relocate private production directories. Existing production media remains untouched.
3. **Cloud completion.** Follow the evidence design above. Do not infer durability from local receipts; retain explicit operator confirmation for quick removal. Actual FUSE/network performance, provider metadata and real remount behavior need separate approved testing.
4. **Long-running recording/provider coverage.** Synthetic capture and interruption tests are green, but real TikTok/BIGO provider changes, live disconnects, prolonged disk pressure, audiovisual drift, prolonged cloud outages, and signer/event collection require nonproduction fixtures or an authorized validation window. Do not bypass provider refusals. Missing analytics remain unavailable rather than zero.
5. **Hosted CI, canonical builds and signer validation (release blocker).** The Windows ownership defect was identified and the corrective revisions passed native Windows; earlier canonical hosted recorder/signer builds passed. Require all required jobs green for the exact reviewed revision, including expanded synthetic signer tests, and verify canonical recorder/proxy/signer artifacts off production or on approved dedicated capacity. Five selected Rust crates now cover 183 tests (180 prior plus three new literal-wire tests); historical independent oracles, explicit load stress and remaining native/discovery/WS/research/mobile/embedded fixture-dependent targets still require scoped review. Do not restore captured provider payloads or private material. Rehearse with the actual preserved rollback image and reviewed worker. The scratch context proof and targeted Rust compilation are not canonical builds.
6. **Dependency and OS security (release blocker).** Validate the exact serde_json 1.0.157 update on dedicated capacity, then inventory and triage canonical artifact OS packages, including the FFmpeg and OpenSSL fixes identified in this pass. Do not upgrade production packages or infer clearance from a successful build.
7. **Further performance/security/UX.** Multipart admission and account browser verification are now covered; SQLite save allocations and dashboard work were measured and reduced. Compact compatibility export and JSON admission now have measured/regression coverage; continue profiling larger historical scans and per-entity serialization, legacy guest/egress paths, OS/base-image advisories and bundled dependencies, other dialog accessibility and sustained concurrent playback. Consider bounded/paginated status queries with authoritative action admission. Review mount/file races involving external same-user processes; checks are observational, not atomic mount locks. Avoid broad rewrites or new infrastructure without measurements.

## Operator-only deployment and rollback procedure

**Do not deploy immediately.** The provenance blocker, actual-image rehearsal, dependency and OS advisory remediation, immutable candidate artifact verification and full signer validation remain unresolved. Fourth-pass engineering revision c1145a8 passed all hosted jobs and canonical recorder/signer builds, but a later selected revision still needs its own exact green CI. The second-, third- and fourth-pass source-level rehearsals passed, but actual-image rehearsal remains required. Prior hosted canonical builds and native Windows fixes do not replace green exact-revision validation. Before any maintenance approval, verify the exact candidate source and complete required CI jobs (including the expanded offline signer tests), immutable image identity, and separately verified prior worker source/configuration. A report-only commit does not retroactively establish green CI for its own SHA. No replacement or snapshot commands in this section were executed against production. These are conditional instructions for a separately approved maintenance window, not a new deployment or a waiver of the audit's production safety restrictions. See [deployment runbook](docs/deployment-runbook.md) and [operator checklist](docs/operator-upgrade-checklist.md). The checklist's example historical revision is not a statement about the current running image. If the exact production revision cannot be verified, stop at the failing gate below; develop a separate reviewed canonical-image migration and rollback plan rather than editing or bypassing the verification script. Keep the previously loaded worker and service configuration, actual image ID and effective Compose configuration intact until that plan is approved.

Preparation in the repository (Bash), after ensuring the host can spare the resources:

```sh
set -euo pipefail
git switch main
git pull --ff-only origin main
test -z "$(git status --porcelain)"
rev=$(git rev-parse HEAD)
running_image=$(docker inspect --format '{{.Image}}' streamrec)
base_rev=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$running_image")
# This check currently FAILS. Stop until the exact source is recovered.
git cat-file -e "$base_rev^{commit}"
base="streamerrec-streamrec:rollback-${base_rev:0:7}"
# Preserve a new rollback tag, never overwrite an existing different tag.
if docker image inspect "$base" >/dev/null 2>&1; then
  test "$(docker image inspect --format '{{.Id}}' "$base")" = "$running_image"
else
  docker tag "$running_image" "$base"
fi
python3 scripts/build_candidate.py --base-image "$base" --base-revision "$base_rev" --revision "$rev"
candidate="streamerrec-streamrec:candidate-${rev:0:7}"
python3 scripts/rehearse_upgrade.py --base-image "$base" --base-revision "$base_rev" --candidate-revision "$rev"
```

If any check fails, leave production running. After candidate lifecycle/media tests and verified rehearsal, agree a maintenance window, prevent new admissions with supported controls, allow active recordings, finalizers, transfers, playback and other jobs to finish naturally, and verify quiescence. Use the existing maintenance gate if actually supported; never fake it in legacy state. The host worker's exact previously loaded source and service configuration must be preserved before restart. Fourth-pass status matched the four-file source set at `7fc1e8c`; privately preserve/reconfirm that exact source set and verify the interpreter, dependencies and actual service definition separately. Do not treat the fingerprint as complete runtime provenance. The four source fingerprint files are `backup_worker.py`, `offline_transcription.py`, `recording_library.py`, `transcript_tools.py`. Do not assume the files currently in the checkout are the running worker version. If that version cannot be verified, defer replacement.

Make a private online SQLite snapshot before any replacement (set `STATE_DB` privately to the verified existing SQLite file; do not infer its path from a guess):

```sh
umask 077
mkdir -p -m 700 .deployment-snapshots
snapshot_dir=$(mktemp -d .deployment-snapshots/upgrade.XXXXXXXX)
python3 scripts/snapshot_database.py "$STATE_DB" --output "$snapshot_dir/before.sqlite3"
python3 scripts/snapshot_database.py "$snapshot_dir/before.sqlite3" --check
python3 scripts/deployment_preflight.py --candidate-revision "$rev" --rollback-image "$base" --rollback-revision "$base_rev"
```

Preflight is advisory and may legitimately report a blocker for a legacy recorder or worker. Never bypass it by changing production state outside supported operator controls. Verify worker idle/source compatibility in the agreed window; only then may the operator restart the existing reviewed user service with `systemctl --user restart streamrec-backup.service`. Do not run the installer merely to upgrade source; it also rewrites service configuration and ACLs. Require the expected worker fingerprint, `worker_status_protocol: 1`, `read_range_fast_protocol: 1` and `catalog_record_fast_protocol: 1` before using the new quick operations.

For recorder replacement, use the **exact existing reviewed Compose invocation** in a Bash array `compose_cmd`, retaining all original project, environment and configuration-file arguments. Because production has extra Compose configuration, a literal default-file invocation cannot safely be supplied. Append a private temporary image-only override, verify its effective recorder image and otherwise unchanged effective configuration, then replace only the recorder during the approved idle window:

```sh
printf 'services:\n  streamrec:\n    image: "%s"\n' "$candidate" > "$snapshot_dir/candidate.yml"
"${compose_cmd[@]}" -f "$snapshot_dir/candidate.yml" config --quiet
# Privately compare the full effective configuration before proceeding.
"${compose_cmd[@]}" -f "$snapshot_dir/candidate.yml" up -d --no-deps --no-build --pull never streamrec
docker inspect --format '{{.State.Health.Status}}' streamrec
test "$(docker inspect --format '{{.Image}}' streamrec)" = "$(docker image inspect --format '{{.Id}}' "$candidate")"
python3 scripts/snapshot_database.py "$STATE_DB" --output "$snapshot_dir/after.sqlite3"
python3 scripts/verify_continuity.py "$snapshot_dir/before.sqlite3" "$snapshot_dir/after.sqlite3"
```

Verify maintenance and worker status again, SQLite/JSON export, receipt identity continuity, health and reviewed topology; only release drain after explicit operator approval. The ingress fix needs a separately built and reviewed ingress image and replacement window; do not recreate ingress/egress/signer with the recorder.

Rollback, only after safely preventing new work and confirming all admitted work has ended, uses the preserved exact image and the same reviewed Compose arguments:

```sh
printf 'services:\n  streamrec:\n    image: "%s"\n' "$base" > "$snapshot_dir/rollback.yml"
"${compose_cmd[@]}" -f "$snapshot_dir/rollback.yml" config --quiet
"${compose_cmd[@]}" -f "$snapshot_dir/rollback.yml" up -d --no-deps --no-build --pull never streamrec
test "$(docker inspect --format '{{.Image}}' streamrec)" = "$running_image"
docker inspect --format '{{.State.Health.Status}}' streamrec
```

If worker rollback is required, restore its separately verified prior source files and reviewed service definition, then restart only the idle worker using the same service command above. Preserve fresh state and validate continuity after rollback. No schema migration is required by this change set; do not automatically replace newer state with the pre-upgrade snapshot. Any state restoration is a separate reviewed recovery operation. Quick catalog receipts and publication metadata should be reviewed before rolling back to a version that does not understand their newer semantics.
