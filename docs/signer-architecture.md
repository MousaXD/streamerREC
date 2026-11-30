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
HTTP classification is not a durable refusal latch; backend policy must
handle the typed refusal and retain the manual startup policy.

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
that every HTTP client uses the egress proxy. The lockfile and source audit
do not establish the final feature-unified executable behavior; a future
offline build/feature audit and local mock-proxy tests should establish
fail-closed routing without contacting TikTok. Do not add a direct route or
relax isolation to address proxy failures.

Source: [discovery Cargo.toml:9–19](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-discovery/Cargo.toml#L9-L19),
[headless Cargo.toml](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-sign-headless/Cargo.toml),
[identity.rs:32–42](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-discovery/src/identity.rs#L32-L42),
[ttl-live-ws/lib.rs:185–208](https://github.com/MousaXD/tiktok-signer/blob/e7866d477bc169b63354e20fd22a6db24e64bb22/crates/ttl-live-ws/src/lib.rs#L185-L208).

StreamRec's installer verifies the source checkout revision and SDK digest;
its read-only --check validates the completion marker, SDK digest, executable
bit, key consistency, network and local image. The marker is an installation
completion record, not cryptographic attestation of the installed executable.
An interrupted replacement invalidates the marker; do not start until the
assets have been checked. The check is point-in-time and does not enforce
future network state. Keep the audit checkout out of deployment assets,
Git and Docker build contexts.

No Rust compilation or tests were run: the host filesystem was 95% full,
and a locked build could consume substantial additional storage. The source
checkout was clean and matched the installer pin. There is no source or
runtime evidence from this audit that live gifts are currently delivered,
that all room activity is observed, or that a reboot-safe refusal latch
exists. A future fork change should be reviewed and tested locally with
synthetic protocol fixtures and a bounded mock network before changing the
production pin; no live refusal or guest-bootstrap attempts are needed.
