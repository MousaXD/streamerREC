# Self-hosted LIVE service implementation plan

## Goal and boundaries

Evolve the existing isolated Rust broker and StreamerREC recorder into an
Euler-style local service. Do not create a second signer or duplicate the
existing decoder, transport, persistence, playback or account integration.
Local reads must not consume vendor credits or initiate upstream requests.
Upstream capacity and permissions remain separate; a refusal is terminal
under the existing policy. No production replacement while recordings are active.

## Phase 1 — backward-compatible event details (implemented in this change)

- Keep the existing authenticated POST /v1/engagement and its NDJSON response.
- An optional X-Streamrec-Event-Schema: 2 request header enables bounded public
  comment text and explicitly present positive cumulative-like totals on
  eligible count events. Without the header the original count-only format
  is unchanged. Unsupported schema values fail before upstream admission.
- Do not forward user identities, cookies, raw frames, sender-only text,
  historical messages, or mismatched-room data.
- Reuse the recorder's existing deduplication and mature-window policy.
  Commit details and counts in one state transaction; failed writes must not
  publish deduplication IDs. Preserve independently imported replay.
- Source-tag cumulative-like samples as local_signer.total_likes. They are
  explicitly excluded from the independent room-admission evidence.
- Default the recorder opt-in STREAMREC_SIGNER_DETAILS to 0; enable only in a
  reviewed deployment when authorized. The existing deployed v1 broker does
  not return these fields, even if the header is supplied.
- Existing authenticated recording analytics and chat-replay reads use local
  persisted data and do not call an external signing service.
- GET /api/recordings/{id}/analytics-page provides authenticated local reads
  for kind=engagement, viewers, likes or comments. Use offset and limit
  (1–500) and the returned snapshot token for subsequent pages. If data
  changes, the token returns HTTP 409 instead of silently drifting. There
  is no subscription-based read quota and reads never create upstream work.

Phase 1 limits: comments still use the existing 10,000-row/1 MiB replay
budget; over-budget detail batches may be omitted while counts continue.
Cumulative likes are available only when the provider supplies a valid
positive total on an accepted like burst. Viewer-related wire fields are
not yet trusted as concurrent-viewer gauges. Existing gift completion and
one-room admission semantics remain unchanged. Event-to-media timing and
coverage remain approximate; the existing maturity policy may omit initial
and terminal partial windows.

## Phase 2 — authorized live validation (blocked pending permitted access)

1. Establish an authorized, functioning LIVE event source and independently
   verified recording-room identity. Do not probe a refused room through
   alternate identities, transports or endpoints.
2. Build and identify the exact signer artifact using the existing dedicated
   runner and verify its lockfile, binary digest and fixture contract.
3. Validate real public comment text, received-like deltas, cumulative totals
   and completed gifts against an authorized reference. Verify the semantics
   and presence of concurrent-viewer fields before exposing any gauge.
4. Check source coverage and media alignment against a permitted live session.
   Readiness and offline tests are not evidence of upstream collection.

## Phase 3 — local data service and coverage

1. Design append-only, room/recording-keyed event tables with transactional
   deduplication, explicit coverage intervals and retention controls.
2. Move the implemented authenticated snapshot-paginated local reads to
   append-only tables and add optional fan-out to subscribers from stored
   events. Multiple readers must share a single
   admitted upstream feed, not trigger new upstream connections.
3. Add independently attributed gauge series, gap-aware rates and replay
   indexing. Preserve unavailable versus measured zero.
4. Migrate existing analytics without losing old recordings or backup receipts.
   Keep text private and do not silently include it in existing backup exports.

## Phase 4 — multi-room capacity and deployment

Only after a permitted upstream capacity is established, design a room-scoped
collector manager with bounded concurrency and fair admission. Do not remove
the existing global refusal gate or increase upstream request limits without
that evidence. Verify independent live data from at least two simultaneous
recordings. Local read volume may grow with machine capacity and should have
no subscription-based quota; normal resource bounds and authentication remain.

Use existing deployment preflight, dedicated-runner checks, rollback image,
database snapshot/integrity checks and operator-coordinated maintenance drain.
Do not deploy the current source changes into active recording sessions.

## Live-access checkpoint — December 1, 2026

The operator nominated creator A for a test. At approximately
19:03 UTC the deployed recorder's existing metadata probe returned
access_refused, origin upstream_http, stage user_room, HTTP 403.
The room ID and viewer/like counts were unavailable; live status was unknown.
The signer was not called, and the candidate rich-event contract was not
deployed. Do not interpret this as a failed signer handshake or as offline.

Subsequent read-only inspection found the recorder, signer and egress
containers healthy. The saved TikTok session passed local parsing and
expiration checks (19 usable cookies, recognizable login-cookie marker).
Remote authentication remains unverified. No cookie values were emitted.
Six stored recording-level refusals had the same origin/stage/status;
three earlier recordings contained signer engagement windows. SQLite
integrity remained OK. No matching egress log entries were available for
the test interval, so the HTTP-hop classification has not been corroborated
by a second independent log source.

The immediate external dependency is confirmation of a supported and
authorized LIVE event access method for this third-party broadcaster and
the archival use case. TikTok's developer scopes reference documents
partner creator daily statistics, not a general public LIVE event feed:
https://developers.tiktok.com/docs/en/tiktok-api-scopes
The app review FAQ identifies the developer Support form as the route
for technical access questions:
https://developers.tiktok.com/docs/en/getting-started-faq

An ordinary browser check can establish whether the operator can view
the stream, but cannot establish permission for automated access.
Do not repeat the refused probe, reset markers, alter identities,
switch routes, or deploy a candidate as a connectivity experiment.
No further upstream request or production change was made during this
follow-up investigation.

## Independent open-source connector evaluation

December 1, 2026: evaluated PirateTok/live-py v0.3.0 at
8e00e10034f3ac8bb389eb5b715b8210b998dd90 (0BSD license).
The package claims local operation without Euler. Its dependencies were
downloaded as wheels and tests executed as an unprivileged user in a
disposable, read-only Docker container with external networking disabled,
no recording mounts, and no credentials.

- 37 non-integration tests passed, including all three published capture
  replay cases and local WebSocket tests.
- Three raw-capture tests failed because their fixtures were not present
  in the separate live-testdata repository at
  f880198603425b5bdf60cd14d4d558f7c7e29946.
- 13 live integration tests were deselected. Published captures and local
  fixtures do not establish current upstream connectivity.
- The default connection supervisor rotates anonymous identity and UA
  after DEVICE_BLOCKED. That behavior is incompatible with StreamerREC's
  existing terminal-refusal policy; do not install or activate it as-is.

Also inspected talkaboutdesign/tiklive v0.6.0 at
a290dd420c71f36e0af9ac2394cb893436ec9daa (MIT). It advertises a local
event server and no external signing service.

Follow-up: tested the published npm package tiklive@0.6.0 using Node
22.23.2 in a disposable, read-only, unprivileged container with external
networking disabled and no production mounts or credentials. The initial
installation mixed Effect 4.0.2 with platform 4.1.7 and failed at startup.
Pinning Effect and the three platform packages to 4.0.2 (matching the
upstream source lockfile) resolved the dependency error.

- HTTP health endpoint returned OK, protocol version 1.
- Unauthenticated WebSocket access returned 401.
- Two authenticated clients subscribed to the same demo session. Each
  received 32 synthetic events (10 chat, 5 like, 5 viewer, 4 gift, and 8
  other events); the session API reported exactly one shared session.
- The demo results establish local fan-out and authentication only, not
  actual TikTok connectivity. No real stream was contacted.
- Source inspection confirms that room discovery uses the same
  user-room endpoint family that previously returned 403. It also
  defaults missing viewer counts to zero and can refresh device cookies
  and retry a socket-open failure. Neither behavior meets StreamerREC's
  current analytics and terminal-refusal policies.
- The local protocol has no resume cursor and drops events for slow
  subscribers, so it cannot guarantee complete recording coverage.
- kyaux0/tiktok-live-dock was also checked: its manifest depends on
  tiktok-live-connector 2.4.x (default Euler signing), so it is not an
  independent self-hosted signing solution.

tiklive is a promising local event-server reference, not a verified
replacement upstream provider. No production changes or upstream
requests were made during this evaluation.

## Independent capture parity and gift regression

Further candidate discovery found PirateTok's Go, Rust, C#, Java and
other language ports. They share the same project lineage, so testing each
does not establish independent upstream access. The current upstream and
fork signer main revisions are still 07daa175793a0563431f3dd770e323c01562ffc3
and e7866d477bc169b63354e20fd22a6db24e64bb22 respectively.

Compared the existing signer directly with the three published PirateTok
captures at live-testdata revision f880198603425b5bdf60cd14d4d558f7c7e29946.
The offline audit decoded 6,797 messages across 2,330 event batches and
matched all 1,132 reference wire like-count/total pairs. It decoded all
908 room-user update messages, whose normalized totals matched the
explicit wire total. This is not independent validation of the concurrent
viewer gauge against the real viewer UI, so viewer export remains pending.
The v2 filter emitted 837 comment text rows and 1,132 cumulative-like rows.

A real filtering defect was identified: 49 gift messages normalized
successfully, but all 16 completed identified streaks were dropped by
the diagnostic-tree depth budget. The required identity fields are now
validated directly from the canonical decoded gift payload when only the
diagnostic view is truncated. Missing, ambiguous, nonpositive or malformed
identity fields still fail closed; room mismatches, history, canonical
decode limits and the completed-group policy remain enforced. Replaying
the same captures exported 16 completed streaks (26 gift units). Seven
standalone gifts and unfinished/intermediate streak messages remain outside
the existing completed-group contract.

Validation: 54 Rust library tests passed, 2 ignored (the benchmark and
external-fixture replay); the external-fixture replay was then separately
executed and passed. No production restart, provider request or deployment.

Reproduction with a private scratch directory and a local checkout of the
pinned public capture repository:

```sh
python3 scripts/prepare_signer_replay_fixtures.py "$CAPTURE_CHECKOUT" "$SCRATCH/batches"
SIGNER_REPLAY_DIR="$SCRATCH/batches" cargo test --manifest-path signer/Cargo.toml \
  --locked --offline -p ttl-live-api --lib independent_capture_replay -- --ignored --nocapture
```

The helper does not fetch data; the audit emits aggregate counts only.
Do not store these raw replay files in production recording state.

## Room-user gauge pipeline — implemented locally

The opt-in v2 contract now carries an additional metric, room_user_total.
All 908 explicit room-user wire totals in the pinned historical capture
replay are exported, with room identity, message identity and event time.
The original count-only v1 response does not include gauges. Missing
wire totals are not converted to zero; explicit zero is accepted.

The Python recorder stages gauges separately from additive engagement
windows, retains the existing full-window maturity rule, and commits
gauge-only or mixed batches transactionally. It stores a bounded
signer_room_user_samples series (at most one sample per five-second
media-time bucket, and at most half the native sample budget). This
series is not used for viewer charts, viewer peak calculations, or
room admission, and is not included in the existing backup whitelist.
It is intentionally provisional until compared against real concurrent
viewer observations.

- GET /api/recordings/{id}/analytics-page?kind=room-user-total
  exposes the separately labeled wire gauge using authenticated local
  pagination. Snapshot tokens now bind the recording, metric, source
  and rows, rather than the rows alone.
- GET /api/recordings/{id}/room-user-validation compares the series
  with direct, same-room TikTok metadata observations within five
  seconds of one another. Each gauge is paired at most once. Reports
  remain unverified even when all matched pairs agree. No upstream
  request is made by either endpoint.

Validation: 55 Rust library tests passed (2 ignored), the independent
capture replay passed separately, and 496 recorder tests ran in an
isolated container (463 passed, 33 skipped). No production changes
were deployed.

## Live connectivity checkpoint and milestone estimate

The ordinary recorder probe of creator B returned a verified room ID
and 19 concurrent viewers at 19:55 UTC, December 1. A subsequent
operator-nominated account, creator C, returned upstream HTTP 403;
that test stopped immediately. These observations demonstrate that
metadata access can succeed, not current signer event connectivity.
The final database check showed 251 recording records, no active
recording and SQLite integrity OK.

Milestone estimate: 5 of 10 complete (50%, equal milestone weighting,
not a time estimate). Complete: connector assessment, chat/like
contract, completed gift streak fix and independent replay, local
authenticated analytics reads, provisional room-user gauge pipeline
and comparison report. Pending: complete gift semantics and durable
coverage/event storage, genuine authorized live event validation,
validated concurrent viewer semantics, safe multi-room capacity,
reviewed build/deployment and acceptance. The live validation and
multi-room gates remain conditional on permitted upstream access.

No connector was installed into production or integrated as a live
provider. The previously refused account was not retried.

## Standalone gifts and durable event journal — implemented locally

The opt-in v2 stream now accepts explicitly typed standalone gifts with
positive gift identity, one gift unit, no streak/group ID, and no combo
flag. Ambiguous or incomplete standalone evidence remains excluded.
Completed identified streaks retain their existing group deduplication;
the original v1 contract remains count-only. All 33 reference gift units
in the three pinned historical captures are now exported: 26 units from
16 completed streaks, plus seven standalone gifts. Intermediate streak
updates are still excluded to avoid double counting.

Added bounded, append-only normalized event storage to the same SQLite
transaction as the recording metadata and aggregate windows. Recording
and room identity, media origin, revisions and hashed event/group keys
guard the journal against cross-room mixing and duplicate commits.
Raw user identities, message IDs, comment text and credentials are not
included in journal rows. Existing chat replay storage remains separate.
The new authenticated local read is:

    GET /api/recordings/{id}/analytics-page?kind=events&limit=200

It reads indexed pages and rejects stale snapshot tokens. Events are
retained with their recording (removed on recording deletion); the cap
is 250,000 events per recording, with an explicit dropped-at-capacity
counter. Existing aggregate collection continues at the cap. Only
accepted mature events are journaled, not all upstream events or complete
connection coverage. The journal is in the authoritative SQLite database,
not the legacy JSON export or the existing media-backup metadata format.
Backup/restore of the new journal as a portable archive and final-window
coverage improvements remain follow-up work.

Validation: 56 Rust tests passed, 2 ignored in the standard suite,
and independent capture replay passed separately (6,797 messages,
2,330 batches, 33 gift units and 908 room-user measurements). Recorder
suite: 499 tests ran, 466 passed, 33 skipped. Tests include standalone
gift validation, mature-event deduplication, atomic journal writes,
rollback on duplicate insertion, capacity reporting, page isolation
and deletion. No production change or restart.

Milestone estimate: 6 of 10 (60%), for implemented/tested local
capabilities, not elapsed or remaining time. The sixth milestone covers
the supported standalone/completed-streak handling and durable local
event journal. Remaining milestones are current live event validation,
viewer semantic validation, safe multi-room operation, and deployment/
acceptance. Full coverage and portable journal backup remain unfinished.

Read-only production checkpoint: 255 recording records, one active
TikTok recording, SQLite integrity OK. Its room discovery returned
upstream HTTP 403 at user_room; no verified room, viewer samples or
engagement windows were present. The recorder, signer and egress
containers remained healthy. No additional provider request or refusal
reset was made.

## Refusal root-cause investigation — December 1, 20:35 UTC

The deployed revision b946e1f was inspected, not just the modified
working tree. Of 36 TikTok records with media start since November 30
00:00 UTC, 19 recorded an access refusal; 17 of those 19 had their
first dedicated viewer attempt refused, and two had successful samples
first. All ten records with the newer structured refusal field reported
upstream_http / user_room / 403. No 429 was recorded in those ten.
This does not rule out cumulative load, but per-recording repeat polling
cannot be the sole explanation.

The proxy log tail contained 4,319 parsed TikTok HTTPS CONNECT entries
between 18:17:25 and 20:34:57 UTC, all TCP_TUNNEL/200, including 43
entries within 30 seconds of the successful creator D viewer observation.
These are tunnel log entries, not HTTP request counts or exact request
start timestamps, and cannot individually be joined to a recording or
response. Combined with the curl HTTP/CONNECT classifier this weighs
against proxy denial, not against upstream application-level policy.

The shared TikTok cookie file contained 19 parseable, scoped, usable
cookies, no duplicate names or exact-scope entries, no expired entries,
two session-only entries and 17 with expiry more than 24 hours away.
All three login-marker entries had future expiry. File age was 58.1
hours; server-side authentication or session revocation is unverified.
None of the 15 TikTok channels had a cookie or proxy override; 13 were
enabled for monitoring at a 60-second interval. Viewer cadence is 15
seconds, with four viewer slots; extractors use six normal process
slots. The monitor skips active recordings; cross-channel traffic and
signer overlap are possible but no exact request correlation exists.
The deployed viewer tests ran offline: all 19 passed, including
HTTP versus CONNECT refusal classification and terminal refusal behavior.

No further TikTok requests, production settings changes, credentials
disclosure, or recording interruption occurred. Remaining hypotheses:
upstream client/session/endpoint access policy, cumulative request
load, and network context differences. Cookie expiry, duplicate cookie
names, proxy denial and a simple per-recording retry-only explanation
are substantially weakened. Existing logs cannot establish the exact
provider decision or a CAPTCHA/challenge, and there is no proof of a
permanent IP ban. A future diagnostic improvement should capture
bounded, content-free request stage, timing, outcome and correlation
IDs without retaining response bodies, headers or credentials.

## Push-first analytics trial — implemented locally

The opt-in STREAMREC_SIGNER_PUSH_FIRST=1 mode requires
STREAMREC_SIGNER_DETAILS=1. It keeps initial and ordinary independent
room verification unchanged. When a currently admitted collector is
receiving newly accepted events (within 30 seconds) and has persisted
a matching provisional room-user measurement (within 60 seconds),
the viewer sampler uses a minimum 45-second interval rather than 15
seconds. This is approximately two-thirds fewer scheduled metadata
checks in steady state; it is not a measured upstream request reduction.
If the feed becomes stale or terminates, normal sampling applies subject
to the existing refusal latch. The independent room-evidence lifetime,
single-slot admission, one-attempt policy and global refusal guard
are unchanged. Push events cannot authorize their own collection.
Viewer charts still use independently measured concurrent viewer
counts, not the provisional wire gauge. Adaptive sampling is labeled
in the recording analytics response and UI so the lower sample
frequency is not interpreted as missing scheduled observations.

Two new tests exercised the real scheduler with a controlled clock
and the actual recorder curl client against a local NDJSON fixture
server. One authenticated v2 connection delivered chat text, received
likes, cumulative likes, completed and standalone gift units, and a
room-user gauge; mature events were persisted and deduplicated.
No external provider request was made in this test. The refusal and
freshness gates were separately asserted. The full Python regression
suite passed: 501 tests, 468 passed and 33 skipped. Docker Compose
configuration and diff whitespace checks passed.

Both experimental environment switches default to off. A polling-free
production mode is not implemented: independent room checks remain
necessary under the current admission contract, and viewer gauge
semantics and live access remain unverified. The production checkpoint
showed 260 recording records, one active TikTok recording with an
upstream 403 and no viewer samples or event windows, and SQLite
quick_check OK. No production deployment, refusal reset, new upstream
connection or recording interruption was made.

## Metadata diagnostics and current eligibility

On December 1, 2026, at 21:14:59 and 21:15:47 UTC, the production
database showed the same two recording rows for creator E and creator F
Their byte counts stayed at 53,411,840 and 188,416 respectively, and the
latest persisted media timestamps were already over six minutes old at
the first check. Both rows had a terminal upstream HTTP 403 at
`user_room`. Neither had a verified room, viewer samples or engagement
windows. The runtime health endpoint also reported two active slots.
This supports leaving both recording sessions alone and provides no
eligible room for a genuine analytics test.

The deployed recorder uses yt-dlp 2026.11.23 and Streamlink 8.6.3.
The deployed cURL metadata client matched the starting working tree.
Streamlink's installed plugin uses the same `user_room` endpoint family
for video resolution, and yt-dlp's pinned live extractor uses
`webcast/room/info` for its concurrent count fields. Successful media
resolution does not verify the separate viewer request or authorize
broker admission. The cause of the HTTP 403 and the remote cookie
session's validity remain unknown.

The development candidate adds off-by-default
`STREAMREC_VIEWER_DIAGNOSTICS=1` for existing TikTok viewer checks.
Each check has a random local trace ID shared by its request stages and
its result. Request logs include UTC epoch start, elapsed milliseconds,
HTTP and CONNECT status where available, cURL TCP/TLS/first-byte timing,
cookie-snapshot presence, and bounded outcomes. The result logs room
verification and observation age. Observation age measures local
receipt time. The trace is only in local logs and carries no URLs,
handles, room IDs, cookie paths or values, headers, or response bodies.
Compare the start and duration with existing egress logs by time and
host if a CONNECT entry exists. The trace does not go to the provider
or proxy, so timestamp matching is approximate under concurrency.

An explicit HTTP refusal takes precedence over a later cURL timeout or
successful exit. A redirect or unconfirmed HTTP status cannot produce
a viewer observation. These changes introduce no additional requests.
To validate them against genuine traffic, use the normal scheduler on a
new recording with increasing media and fresh independent room evidence.
Leave existing refusal latches in place. Keep room-user totals provisional
until paired concurrent measurements confirm their semantics.

Follow-up at 21:22 UTC checked the capture files directly. In 12 seconds,
creator E grew from 149,938,176 to 151,404,544 bytes, and the replacement
creator G recording grew from 32,055,296 to 33,857,536 bytes. The persisted
byte counters lagged file writes. The replacement creator G recording had
already latched its own `user_room` HTTP 403. Neither recording had
independent room evidence or any viewer or engagement observation.

The offline recorder image is `streamerrec-streamrec:candidate-5b5f990`
(`sha256:1e5d2b08a39e9d265891b5955055aa03406e3a28e06af4bb849e2e48ab27e581`).
Its full source revision is `5b5f99094ff3643a07414e51994926d464d0868c` in the isolated
source snapshot at `<private-checkpoint>/source`. The original branch was left
at `3d94ab2` with its working changes in place. The build verified all
20 recorder runtime files against the snapshot.

The offline Python suite passed 472 tests with 33 skipped. The Rust
library, binary and API suites passed 71 tests with two ignored. All four
Chrome fixtures and 24 host backup-worker tests passed. The dashboard
fixture now supplies explicit live status and checks all three badges.
The recorder candidate also passed the hardened lifecycle smoke test and the
legacy-to-candidate-to-legacy rehearsal, including SQLite integrity,
backup receipt identity and media digest preservation. Real cURL
classified a synthetic CONNECT 403 correctly with only one request in a
network-disabled container. These checks establish local behavior.

The read-only production release preflight confirmed SQLite integrity,
the running rollback image, isolation and an idle, matching backup
worker. It reported two active recordings, no confirmed maintenance
drain, and zero pending backup jobs. The recorder and signer stayed in
place. The revised signer still needs a reviewed release image from the
dedicated build runner and genuine validation after permitted admission.

## Recorder readiness and live-access checkpoint

Candidate `streamerrec-streamrec:candidate-15bdafa` at source revision
`15bdafac63da70f4e7bed03f4d69b3201c20576e` skips the extra `user_room`
request after `room_info` verifies the live room. An omitted viewer count
stays unknown. The fallback still runs when the primary response is
inconclusive, and explicit refusals stay terminal.

On December 1, 2026, from 21:40 to 21:45 UTC, an active creator E
capture grew from 68,313,088 to 102,014,976 bytes. Its viewer sampler
had latched upstream HTTP 403 at `user_room`. The recording had no
verified room, viewer samples, or engagement windows. The broker's local
readiness endpoint returned HTTP 200.

The recorder candidate loaded and saved a private SQLite copy containing
265 production recordings and 91 backup receipts. Integrity and all
recording, channel, and receipt identities survived. The synthetic
cross-language contract also passed with Rust-serialized v2 comment text,
received and cumulative likes, standalone and completed-streak gifts,
provisional room-user totals, and deduplication.

The recorder-only Compose override was validated with diagnostics enabled.
The deployed recorder has an authenticated maintenance drain. A signed-in
operator must enable it and confirm readiness before replacement. The
current recording can finish naturally during drain, and new starts wait
until release. The candidate remains local and the running broker stays
in service.

TikTok's public scopes reference did not identify a general real-time
third-party LIVE event feed. TikTok Shop documents session-level
analytics restricted to a shop's own official creators. Those scopes
do not establish access for the channels being recorded.
[Public scopes](https://developers.tiktok.com/docs/en/tiktok-api-scopes)
[TikTok Shop LIVE performance](https://partner.tiktokshop.com/docv2/page/get-shop-live-performance-list-202609)

## Recorder-only production upgrade

On December 1, 2026, at approximately 22:19 UTC, the operator enabled
maintenance drain at generation 9. The runtime, SQLite and process checks
showed zero active captures and no finalizing capture journals. The
matching backup worker was idle. The recorder was replaced with
`streamerrec-streamrec:candidate-15bdafa` and viewer diagnostics enabled.
The signer, ingress and egress containers retained their existing IDs.
Signer rich details and push-first remained disabled.

The recorder and dashboard ingress passed health checks. Before and
after SQLite snapshots passed integrity checks and preserved all 269
recording identities, 16 channel identities, 91 backup receipts, refusal
latches and the drain state. The snapshots and original Compose override
were saved in a private ignored deployment directory. The rollback image
is `streamerrec-streamrec:candidate-b946e1f`.

The signed-in dashboard operator must release the drain after verification.
Genuine LIVE analytics and concurrent-viewer semantics still require
confirmation on a newly verified recording.

## TikTok recording remux fix

On December 1, 2026, at approximately 23:30 UTC, the recorder was
updated to `streamerrec-streamrec:candidate-2158d0b` while drained at
generation 11. The H.264 Streamlink remux now keeps video configuration
changes in the stream. The old remux reproduced visible corruption on
an actual local FLV excerpt. The corrected remux matched all 443 decoded
source frames, and Chrome passed seeks across both reported resolutions.

The dashboard passed health checks. The before and after SQLite
snapshots preserved 276 recording identities, 91 backup receipts and
the refusal latches. The prior Compose override and verified snapshots
are in a private ignored deployment directory. The rollback recorder
image is `streamerrec-streamrec:candidate-15bdafa`.
