# Pinned local signer: source audit

Audit baseline: StreamRec `388afd0`, signer fork
[`e7866d477bc169b63354e20fd22a6db24e64bb22`](https://github.com/MousaXD/tiktok-signer/tree/e7866d477bc169b63354e20fd22a6db24e64bb22),
the exact revision in `install-local-signer.sh`. The source was fetched as a
shallow detached checkout (about 10 MiB) inside the ignored audit worktree.
This is static source evidence, not a Rust build, running-binary attestation,
live connection test, or proof of provider acceptance. No guest bootstrap,
live provider request, credentials, production fixtures or deployment changes
were used for this audit.

## Request and trust boundaries

The recorder sends one authenticated local HTTP POST to
`/v1/engagement` with a creator handle and expected room ID. Its curl process
receives the bearer key through stdin and consumes bounded newline-delimited
JSON. The broker accepts a body of at most 1,024 bytes, rejects unknown fields,
requires a configured API key, validates a canonical positive u64 room ID,
applies request and relay limits, and resolves/signs the creator. It requires
the resolved live room to equal the requested room before opening a socket.
The engagement endpoint explicitly requires a configured proxy for that
socket and has no direct fallback.

The broker's selected-event response is an array per line, with exactly six
fields per object: room_id, msg_id, timestamp, metric, count, group_id.
Raw upstream payloads, cookies and chat text are not returned on this
endpoint. This is not a broker-wide guarantee: the same router exposes
authenticated connection-ticket and live-relay routes, as well as health,
readiness and metrics routes. The isolated network, no published signer
ports, restricted mounts, and private key remain essential boundaries.

Source: [engagement.rs:16–30,94–170](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/api/engagement.rs#L16-L170),
[api/mod.rs:22–35](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/api/mod.rs#L22-L35),
[connect service:262–338](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/service/connect.rs#L262-L338).

## What counts mean

The broker decodes a bounded upstream batch, skips history and truncated
rows, requires usable common metadata, rejects a row whose explicit room
differs from the requested room, requires a positive message ID and creation
timestamp, and skips rows with conflicting envelope/common IDs. Missing room
metadata or unusable rows are skipped. Counts must be between 1 and 1 billion.

| Metric | Pinned source selection | Limit |
| --- | --- | --- |
| Likes | Normalized per-message count | Not the cumulative room total |
| Comments | One per selected chat message | Text and user identity omitted |
| Gifts | Completed repeat only, positive repeat count and group ID | Standalone or incomplete gifts without these fields are omitted |
| Shares | One for social action 3 | Not a cumulative share count |
| Follows | One for social action 1 | Not a cumulative follower count |

Gift normalization maps upstream repeat_end to a boolean, repeat_count and
group_id to nonnegative counts; it also exposes diamond and combo data in
the internal event, but the engagement endpoint does not emit either.
The recorder deduplicates message and completed gift group IDs. It cannot
reconstruct gifts filtered out before the NDJSON boundary. There is no
source-supported way to infer missing gift quantities or safely expand gift
coverage solely in the recorder. A future broker change would need an
explicit contract and offline fixtures distinguishing standalone gifts,
streak progress, final repeats, missing group IDs and replay. No change to
the pinned binary is proposed here.

Source: [engagement.rs:32–92,209–239](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/api/engagement.rs#L32-L92),
[normalize.rs:166–190](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-events/src/normalize.rs#L166-L190).
The engagement endpoint's own unit test covers selected chat, history and
wrong-room input; it is not a gift-delivery integration test.

## Transport activity is not room-event coverage

The upstream socket drives application heartbeat sends and ACKs internally.
Only decoded event frames are returned by next_message; non-event frames
are discarded. The broker waits at most 30 seconds for its first event
batch before opening the HTTP response, then at most 45 seconds per
subsequent message. It serializes the selected rows even when there are
none. Consequently an empty JSON array followed by a newline is transport
activity from a decoded upstream event batch, not an independent heartbeat
or proof that a fresh room-matched selected event was observed. It may
represent filtered history, unsupported event types or missing metadata.
The stream can end on timeout, upstream error, decode error or room mismatch;
after response headers have been sent these conditions can be indistinguishable
from an ordinary HTTP EOF.

The recorder should track valid transport activity separately from fresh,
room-matched selected-event evidence. Empty batches can keep the transport
alive without extending confirmed coverage or manufacturing zero counts.
After a prolonged gap in confirmed evidence, a subsequent event must not
retroactively make the whole gap measured. Stale-only batches likewise
must not extend coverage. Preserve fully confirmed windows where possible,
discard incomplete/unconfirmed intervals, and do not add automatic reconnects.
The broker allows JSON payloads up to 1 MiB before appending the newline,
so the recorder's line-size limit must allow exactly that additional byte
while still rejecting oversized or unterminated records. Its independent
row-count cap can remain conservative.

Source: [engagement.rs:172–206](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/api/engagement.rs#L172-L206),
[ttl-live-ws/lib.rs:383–460](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-ws/src/lib.rs#L383-L460).
Since the audit baseline, StreamRec has separated empty-batch transport
activity from confirmation and corrected the payload-plus-newline limit.

## Concurrency and refusal handling

The relay semaphore has global and per-customer lifetime permits; the
engagement stream keeps its lease until its stream state is dropped. A
separate request permit is released after socket establishment. The deployed
Compose configuration limits global and per-customer relays to one,
concurrent signs to one, discovery to two, requests to four, connection
requests to four per minute and unique creators to two per minute. The
recorder also schedules only one active signer collection and does not
automatically retry an attempted recording within the monitor's lifetime.
Several simultaneous recordings therefore do not imply simultaneous
engagement coverage. Raising concurrency would require resource, fairness,
provider-policy and coverage validation; it is not a way to overcome refusal.

At startup the broker loads a session if supplied; the StreamRec Compose
configuration deliberately supplies no account session. Otherwise startup
bootstraps a single anonymous identity, keeps it in memory, and exits on
bootstrap failure. The identity helper rejects non-success HTTP status or
missing usable guest cookies. The engagement socket maps explicitly blocked
handshakes and HTTP 401/403/429 to refusal; it does not rotate identities
or automatically reconnect. The recorder's attempted set is also in memory.
Neither source provides durable refusal state across process restart or host
reboot. Automatic restart could initiate a fresh bootstrap after refusal,
so preserve Compose restart: no and explicit manual recovery. Do not restart
to overcome provider refusal. The readiness endpoint only reports startup
signer readiness, not live delivery or provider acceptance.

The recorder now validates the local HTTP response before interpreting any
NDJSON: HTTP 200 and a single expected content type are required. Local
HTTP 401 (authentication), 403 (forbidden), and 429 (rate limit) are exposed
as a typed broker refusal with only the numeric status. In particular, 403
does not establish that TikTok itself refused the request, and 429 may be
the local broker's limiter rather than an upstream quota. Other HTTP
statuses, malformed responses, transport errors and timeouts fail closed
as unavailable. The pinned broker can map upstream 401/403/429 and blocked
handshakes to local 403; an upstream failure after headers may appear only
as EOF. Never infer an upstream cause from the local status alone.
No redirect, retry, session rotation or new bootstrap is initiated by this
collector. Headers, error bodies and the bearer key are not logged. Local
HTTP classification is not a broker-wide durable refusal latch. As of
StreamRec `cfe7f8c`, the backend records broker_refused or
broker_rate_limited on the recording and excludes that recording from
future signer attempts, including settings toggles. It requests a durable
state save. This is not a global identity/bootstrap latch: another
recording may still be selected, and the broker has no persistent refusal
record. Retain the manual startup policy.

Source: [relays.rs:19–77](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/limiter/relays.rs#L19-L77),
[main.rs:53–99](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/main.rs#L53-L99),
[identity.rs:23–79](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-discovery/src/identity.rs#L23-L79),
[connect.rs:59–74](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-api/src/api/connect.rs#L59-L74).

## Deployment and verification limits

Only the engagement socket has an explicit proxy connection in the reviewed
source. Guest bootstrap, discovery and headless signing construct reqwest
clients; the corresponding manifests disable default features and do not
explicitly enable system-proxy. No explicit proxy builder was found in these
paths. Compose proxy environment variables alone therefore do not prove
that every HTTP client uses the egress proxy.

### Cycle 5 offline feature resolution

The exact pinned source was fetched into a separate ignored shallow
checkout (10 MiB), verified at the installer SHA, and inspected without
compiling. Cargo 1.97.1 successfully resolved the existing cached locked
dependency graph using:

```sh
CARGO_NET_OFFLINE=true cargo tree --locked --offline -p ttl-live-api -e features -i reqwest
```

The result was reqwest 0.13.5 with only __rustls, __tls, gzip and
rustls-no-provider in the selected package's feature graph. No
system-proxy or default feature appeared. The workspace and discovery/
headless manifests explicitly disable default features. The source
search for explicit HTTP Proxy builders in the discovery/bootstrap and
headless paths found none. This is stronger than the earlier static
manifest observation: the resolved feature graph does not establish
environment-based proxy discovery. It is not inspection of a running
binary, nor a measured network route. Existing image and Docker
isolation were not changed. Do not add a direct route or relax isolation
to address proxy failures.

Source: [discovery Cargo.toml:9–19](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-discovery/Cargo.toml#L9-L19),
[headless Cargo.toml](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-sign-headless/Cargo.toml),
[identity.rs:32–42](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-discovery/src/identity.rs#L32-L42),
[ttl-live-ws/lib.rs:185–208](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-ws/src/lib.rs#L185-L208).

### Cycle 6 local source candidate (not deployed)

The pinned checkout was locally cloned from the cycle 5 audit, without
network download, and the locked offline feature query reproduced the
same reqwest graph. The isolated source checkout had no compiled target
artifacts and the host remained 95% full. A full dependency build was
therefore not attempted.

The separate local signer branch `audit/fail-closed-proxy-cycle-6` contains
commit `35b38c56d3840260bea2e2cd5e5eaabe3aafad3d`, based on the exact
original pin. Its complete source diff is preserved in
[`signer-proxy-cycle-6.patch`](signer-proxy-cycle-6.patch); this can be
reviewed or applied to a fresh pinned checkout without relying on the
ignored local clone. It is a **candidate for review, not a release**.

The candidate requires the exact deployed TTL_EVENT_PROXY authority
(egress:3128) before startup can bootstrap a session. It constructs one
explicit reqwest client for guest bootstrap, discovery and headless
signing, disabling automatic proxy selection, redirects and reqwest
retries, and uses the same fixed authority for the engagement socket.
The isolated binary serves engagement, health, readiness and metrics
only; it no longer exposes the general-purpose ticket or direct relay
routes. The general-purpose library router and non-broker HTTP
constructors remain available. This intentionally changes the
standalone broker's configuration contract; it is not a general-purpose
replacement for other fork deployments.

Validation actually performed: standalone Rust standard-library
policy test (one test covering accepted authority and malformed/absent
configuration cases) passed; rustfmt and Git whitespace checks passed;
the exported patch passed reverse-application validation against the
local source commit. No reqwest-dependent compilation or runtime test
was performed. Two loopback-only async HTTP tests are included in the
patch for later compilation: they assert refusal/redirect responses are
not retried or followed, and a broken proxy does not fall back to the
direct origin. They exercise plain fixture HTTP, not TLS CONNECT or the
complete production call chain. These tests remain unexecuted.

No production pin, binary, Compose restart policy or concurrency limit
was changed. The candidate does not implement a durable broker-wide
refusal latch. The separate gates below still apply, and the candidate
must not be installed until compiled offline tests and review establish
its behavior.

### Cycle 7 local refusal-contract candidate (not deployed)

The cycle 6 source commit was cloned locally into a new ignored checkout;
no network fetch was needed. No compiled reqwest rlib/rmeta was found in
the cycle 5–7 audit checkouts and CARGO_TARGET_DIR was unset. Disk use
remained 95%. This is a scoped cache check, not a claim that no compatible
artifact exists anywhere on the host. No dependency build was attempted.

Local branch `audit/refusal-contract-cycle-7`, commit
`01d142fe1350546588f6db82c5981742a5c6e456`, extends the cycle 6 candidate.
The incremental [source patch](signer-refusal-cycle-7.patch) must be
applied after the cycle 6 patch. Both are review artifacts, not releases.

The candidate adds a deliberately conservative single-use startup guard:
before any provider I/O it requires a private, canonical, preprovisioned
persistent state directory at /signer-state and a fixed-format non-secret
startup permit. The guard atomically creates an exclusive attempt marker,
flushes its contents and the directory, and rejects subsequent startup
even if the marker is incomplete. Missing or malformed permit, existing
attempt marker, or I/O failure blocks admission. There is no automatic
reset, enrollment, expiry, retry or reset API. The marker remains spent
even on clean shutdown, successful bootstrap, or a later startup error.
This is intentionally not a generally reusable session lifecycle.

This design requires a trusted host operator and a genuinely durable
private mount; it cannot independently prove mount persistence or detect
host rollback or deliberate replacement of the entire state directory.
No such production mount or permit was provisioned. Any future lifecycle
requires explicit authorized operator review, including verification of
the prior attempt and provider policy; no automatic restart or reset may
be enabled. The startup marker is evidence of an attempt, not evidence of
upstream refusal. A broker-wide runtime refusal/admission latch across
requests is still unimplemented, so the remaining multiroom and reboot
gates continue to apply.

Two standalone std-only Rust tests passed against disposable fixture
directories: concurrent consumption and rejection on subsequent start;
missing/malformed permits and a partial spent marker. Rust formatting,
whitespace checks and reverse application of the exported patch passed.
The integration into the broker binary was not compiled. The new
synthetic gift wire fixture uses the pinned WebcastGiftMessage fields
(common 1, repeat_count 5, repeat_end 9, group_id 11) and asserts that
only positive completed identified groups are selected; incomplete,
group-less, zero, oversized and historical gifts are omitted, and a
different room is rejected. This fixture is uncompiled and unexecuted.
No expansion of gift semantics or claims about live gift delivery are
made. The cycle 6 reqwest mock tests remain uncompiled and unexecuted.

### Future fail-closed mock verification (not yet executed)

Before proposing a new broker pin, make HTTP proxy selection explicit
for every bootstrap, discovery and headless client in the engagement
deployment. Missing/invalid proxy configuration must reject the operation
before any network I/O. Use one validated fixed proxy policy, not an
environment-dependent direct fallback. Keep the current socket proxy
constraint and reject redirects outside the approved destination policy.
Add test-only endpoint injection rather than new runtime flags that permit
arbitrary destinations. A disposable network-none test namespace can run
a loopback mock proxy and a distinct loopback TLS origin with fixture
certificates trusted only by the test client; do not disable TLS
verification. No real provider DNS, hostnames, requests, keys or cookies
are needed.

The offline verification matrix should assert:

- Every bootstrap/discovery/signing HTTP request and the engagement
  WebSocket uses the intended mock proxy; a direct origin listener observes
  zero bypass attempts. Assert destinations and CONNECT handling at the
  proxy, not raw credential values or request payload logs.
- Missing, malformed, unreachable or refusing proxy, redirect to a
  disallowed destination, and TLS verification failure produce bounded
  errors without fallback, repeated bootstrap or connection retries.
- Synthetic refusal at bootstrap and handshake stops attempts, and
  ambiguous local 403/429 is conservatively classified without claiming
  its upstream origin. After streaming headers, an ambiguous EOF must
  not create a fresh anonymous identity.
- Retain per-request timeouts and size bounds; test connection cancellation,
  permit release, stalled streams and failure with no orphan children.

### Multiroom and reboot acceptance gates

Keep the currently configured global/per-customer relay limit of one and
restart policy disabled. A future multiroom design must have a single
bounded scheduler, verified creator/room ownership per stream, separate
deduplication/coverage state, explicit global and per-customer permits,
bounded queues and fair admission. Tests should exercise two synthetic
rooms with overlapping message IDs, conflicting room data, rate-limited
admission, cancellation and permit release without counting unobserved
intervals or mixing rooms. Increased limits require measured CPU, memory
and provider-policy evidence, not just passing protocol fixtures.

A reboot-safe refusal policy needs durable broker-wide admission state
written before bootstrap, with interrupted/uncertain attempts treated
conservatively as blocked. Explicit refusal at any stage must stop new
identity/bootstrap attempts; a crash before recording the response must
not reset permission. A future manual resolution workflow would need
documented provider authorization, no automated identity rotation, and
tests for refusal, timeout, restart, missing/corrupt state and failed
durable writes. No automatic re-enable on time expiry, new recording,
configuration toggle or reboot should clear a broker-wide refusal.
The per-recording latch in StreamRec does not meet this broader contract.
Until the gate is implemented and tested, do not enable automatic boot
or failure restarts or expand concurrency.

### Installer integrity and migration

StreamRec's installer verifies the source checkout revision and SDK digest,
and now hashes the staged binary before replacing assets. The completion
marker is published last with the pinned revision and binary SHA256.
Both read-only checks verify the recorded digest when present, along with
the SDK digest, executable bit, key consistency, network and local image.
`--check-strict` requires the binary digest. The older one-line marker
is accepted by `--check` with an explicit unverified-binary warning;
there is no automatic enrollment or rewrite of existing binaries. Strict
verification requires a future authorized pinned reinstall. The old
installer's exact one-line marker check would reject the new format after
source rollback; do not rewrite a marker to bypass strict verification.

This is local installation-integrity evidence, not independent cryptographic
attestation of the compiler, source-to-binary relationship or an adversary
able to replace both binary and marker. An interrupted replacement
invalidates the marker; do not start until the assets have been checked.
The check is point-in-time and does not enforce future network state.
Keep audit checkouts out of deployment assets, Git and Docker build
contexts.

No Rust compilation or tests were run: the host filesystem was 95% full,
and a locked build could consume substantial additional storage. The source
checkout was clean and matched the installer pin. There is no source or
runtime evidence from this audit that live gifts are currently delivered,
that all room activity is observed, or that a reboot-safe refusal latch
exists. The offline Cargo feature query is not a compiled mock test.
No fork or production pin was changed; the proposed mock matrix and
admission gates remain unimplemented.
