# LIVE analytics access investigation — 2026-12-01

## Verified facts

- The production recorder is on candidate-b946e1f. The local signer key pair matches, readiness responds, and the recorder's isolated signer client passes its local tests. Readiness is not evidence of upstream access.
- Recent recording metadata has an upstream HTTP 403 at the user-room stage. The reason for the provider's decision is not known. The recording's room is not independently verified, so admission is not granted. Never infer authorization from a working video capture.
- Three historical recordings contain 9,242 received likes and 1,507 comment events from the local signer. This does not prove current access. Gift coverage is unmeasured.
- The deployed legacy container's image is unavailable for local inspection/recreation. Preserve the container and do not re-enroll, replace, restart or change identities to overcome an access refusal.
- GitHub's compare API returned identical (0 ahead, 0 behind) for the imported fork revision e7866d477bc169b63354e20fd22a6db24e64bb22 versus MousaXD/tiktok-signer main. Comparing that revision with nglmercer/tiktok-signer main returned behind by two commits, ahead by zero. Upstream main at inspection was 07daa175793a0563431f3dd770e323c01562ffc3. There is no newer upstream main commit to merge. This does not attest the deployed binary or every upstream branch.
- Local recorder commit 8989551e5cc19efe66c0eb742dd9476ffbff9107 preserves exact-room evidence and latches explicit room changes. 480 tests discovered, 447 passed, 33 skipped. Candidate image sha256:c9f5774cbd7e3f276049b7172db16c9a8ab5d036c2d9949ca73769abb051f0f1 was built and passed an isolated startup/shutdown smoke. It is not deployed and does not resolve the refusal.

## Supported access paths to evaluate

1. **Creator-authorized export (official, post-stream).** TikTok Shop LIVE Manager documents downloading eligible session comments and analytics. Where the creator has access and can share an authorized export, the existing local chat replay import can accept normalized timestamped comments. Analytics import beyond comments requires a separate schema and validation. Availability varies by account and region; no export was obtained.
2. **Creator-authorized event feed.** TikFinity documents a Windows desktop local Event API with chat, gift, share, follow, like and roomUser events. Confirm that the particular creator and collection use are permitted by TikTok and the provider, that the source exposes reliable room identity and timestamps, and that the creator can authorize access. This is not a bundled Linux self-hosted signer or a proven source for arbitrary third-party streams. The existing local event ingestion supports counts and chat; viewer gauges need a separate validated contract.
3. **Managed provider, conditional.** Euler Stream documents LIVE WebSocket events and its own QR/OAuth consent flow. A provider credential and permission for the relevant streams are necessary; the current Euler key is not configured. Euler's published features are not proof of upstream authorization or successful access to the affected rooms. The existing recorder's admission and source isolation gates must remain intact. Do not send saved TikTok cookies or account credentials to another service without informed consent.
4. **Official developer integration.** The published TikTok scopes list partner daily statistics and partner event reporting. No general real-time viewer-chat/gift subscription scope for arbitrary streams was identified. Request clarification from TikTok for a supported use case before designing a production integration.

## Acceptance criteria for any new permitted source

- Establish documented permission for the particular streams and collection method before any live tests. Do not use an alternate source to evade the recorded refusal.
- Verify independent exact-room identity, active media timestamps, refusal handling, and isolation of two separate recordings.
- Validate concurrent-viewer gauges separately from additive received likes, cumulative likes, comment counts, literal comments and completed gift units. Do not use popularity or lifetime views as current viewers. Unknown is not zero.
- Check real sample event semantics, duplicate/history handling, time alignment, privacy-minimized local storage, and missing coverage. Keep chat text local, never export credentials or raw private events.
- Use offline fixtures first, then a separately authorized live test only when all existing admission conditions hold. Do not deploy over an active recording without approval. Do not declare success until actual data arrives.

## Public documentation inspected

- https://github.com/nglmercer/tiktok-signer/commit/07daa175793a0563431f3dd770e323c01562ffc3
- https://github.com/MousaXD/tiktok-signer/commit/e7866d477bc169b63354e20fd22a6db24e64bb22
- https://developers.tiktok.com/docs/en/tiktok-api-scopes
- https://t.tiktok.com/legal/page/global/tik-tok-developer-terms-of-service/en
- https://tikfinity.com/
- https://staging.tikfinity.com/tiktok/chatbot
- https://www.eulerstream.com/docs/oauth
- https://www.eulerstream.com/docs/api/tiktok-web-socket-api
- https://seller-us.tiktok.com/university/essay?default_language=en&knowledge_id=7633608400013099
- https://seller-sg.tiktok.com/university/essay?knowledge_id=7996132844603137

This is a research checkpoint, not a deployment authorization or a claim that an alternative currently works. No provider calls, account changes, subscriptions, production restarts or admissions were performed.

## Follow-up regression investigation

Stored production history distinguishes the onset from the recent frontend
release. UTC timestamps: November 30, 2026, three recordings starting
17:12, 17:20 and 18:34 collected real local-signer engagement. The last of
these completed at 19:21. The first recorded access refusal was in a
different recording starting 21:40, with two accepted viewer samples before
refusal. Another channel returned two valid viewer samples on December 1 at
13:31 UTC (17:31 Dubai). The next completed/active test recordings beginning
15:12 UTC all concerned the same channel and recorded access refusals.
Thus the evidence does not establish a server-wide or permanent block.
The exact upstream reason is still unknown. No new live tests or retries
were initiated.

A source comparison against the original recorder signer integration
(d18984c) showed that the direct user-room endpoint and query parameters
did not change; the code began distinguishing and latching HTTP refusals
instead of collapsing them into generic unavailability. Parsing and
identity validation also changed, but do not manufacture an upstream
HTTP response. Do not roll back refusal handling as a compatibility fix.
The early successful recordings had substantial unmeasured intervals;
one signer slot is not a promise of simultaneous coverage for all streams.

Current maintained Node and Python TikTok LIVE connectors document
concurrent viewers, comments, gifts and likes, but their default signing
service depends on Euler Stream. The Node connector release notes document
authenticated connection fixes; these do not prove that our isolated
self-hosted Rust broker implements the same authentication contract, nor
that a provider is authorized for the affected streams. References:
https://ttlc.docs.isaackogan.com/
https://ttlc.docs.isaackogan.com/configuration/authentication/
https://github.com/zerodytrash/TikTok-Live-Connector/releases
https://www.eulerstream.com/docs/libraries
https://developers.tiktok.com/docs/en/webhooks-events

The recorder now supports independently authorized local viewer and
cumulative-like snapshots as well as event counts and literal chat.
This closes an input-contract gap, not the upstream access problem.
See docs/local-chat-replay.md for the normalized interface.

## Public-stream-only use case (confirmed December 1, 2026)

The operator confirmed that the target streams belong to other public
TikTok broadcasters, not the operator's own creator account. Do not
design around creator dashboards or assume creator OAuth consent.

Euler's current published Community plan is $0, with 1,500 requests/day,
100 distinct LIVE rooms/day and 25 concurrent LIVE WebSockets. The
published WebSocket API supports creator usernames and requires an
Euler API key or exchanged JWT. These are advertised service limits,
not evidence of TikTok permission, sustained delivery, or actual
availability for the affected channels. The existing adapter is optional,
disabled, limited to two active connections and aggregate counts; no
Euler key is configured. It cannot be enabled to bypass a recorded
room refusal. The free plan would not require purchasing a subscription,
but the operator prefers self-hosting and has not selected this service.

Euler's terms sections 7.1–7.4 permit certain application integrations
and restrict redistribution and competing services. They do not
establish TikTok's permission for this particular archival use case.
Before selecting this route, confirm with the provider that personal
archival of public LIVE event data (including literal chat), local
storage, and the intended streams are supported and permitted. No key,
signup, payment, provider request or account consent has been performed.

The current WebSocket API reference lists schemaVersion with a v1
default; our adapter explicitly requests v2 and verifies the observed
schema, and currently only accepts aggregate events. Do not infer exact
gauge or chat fields from the API reference's connection parameters.
A reviewed provider sample/schema and permitted live delivery are
needed before extending or claiming compatibility.

Sources checked December 1:
- https://www.eulerstream.com/pricing
- https://www.eulerstream.com/terms
- https://www.eulerstream.com/docs/api/tiktok-web-socket-api
- https://pypi.org/project/TikTokLive/
- https://www.npmjs.com/package/tiktok-live-connector
- https://t.tiktok.com/legal/page/global/tik-tok-developer-terms-of-service/en

The latest recorder candidate bdacd5f has all four local analytics
input classes (viewer gauges, cumulative like totals, additive event
counts, literal chat) and shared admission; 487 tests discovered, 454
passed, 33 skipped. Its image was built and verified, including hardened
startup and graceful shutdown. This is not a working public LIVE
provider. The self-hosted signer source remains aggregate-only and
cannot be upgraded from upstream main by merging a newer commit.
