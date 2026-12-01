# Local chat replay
Finished TikTok recordings with a known measured duration support explicit local
chat replay import. In the recording player, choose **Import chat JSON** and
select an authorized UTF-8 export. The format is an ordered JSON array:

```json
[
  {"seconds": 12.5, "text": "Hello"},
  {"seconds": 17.2, "text": "Thanks!"}
]
```

Timestamps are relative to the video, not wall-clock time. Align them to the
actual media before importing. Equal timestamps are permitted. Imports replace
the previous replay only after explicit confirmation and revision matching.
Limits: 1 MiB request/data, 10,000 messages, 1,000 characters per message.
The app rejects unknown fields, unsorted timestamps, invalid text and comments
outside the known video duration. The player follows playback, displays the
last 30 comments up to the playhead, supports page browsing and seeking, and
renders comments as literal text.

Only import chat you are authorized to retain. No account names, user IDs or
provider event payloads are requested. Comments can themselves contain personal
information; review your export before import. Replay text is retained in the
local recording index and local state snapshots, not included in the normal
cloud recording metadata manifest or copied to clips. Removing the replay
deletes it from the active index but is not a secure erasure of historical
local snapshots. Imports and removals require an authenticated account and
respect maintenance drain. The API does not emit chat text through ordinary
recording listings or analytics responses.

The existing built-in broker intentionally emits aggregate counts only. Imported
chat does not change observed comment counts or imply complete coverage.
Previously uncaptured messages cannot be recovered from counts alone.

## Optional trusted local live collector

A separately authorized local collector may append literal comments during an
active recording through `POST /api/recordings/{id}/chat-replay/events`.
This endpoint does not connect to any external provider. It requires a
configured account, authenticated request, explicit Local engagement input
opt-in, and independent fresh room verification for the exact recording.
Automatic signer and Euler collection must be disabled before using the local
collector. Do not switch collectors to circumvent a refusal. A durable signer
block, room/access refusal, room change, stalled media, and maintenance drain
all reject new chat batches. No production settings are changed by installing
this interface.

Example body (synthetic only):

```json
{
  "confirm": true,
  "expected_revision": null,
  "room_id": "123",
  "comments": [{"seconds": 45.5, "text": "Fixture comment"}]
}
```

Use `GET /api/recordings/{id}/chat-replay` to obtain the current revision and
saved rows. Each successful append returns a new revision, accepted row count
and total count. A stale revision is rejected; if the response is lost, read
the saved replay before deciding whether to submit another batch. The collector
must deduplicate provider messages before submission; identical text and
timestamps are not reliable message identities. Append batches are ordered,
contain at most 100 rows and 128 KiB, and cannot begin more than 120 seconds
behind the current media position. The existing total replay limits also apply.
Text is stored locally, never copied into cloud metadata or clips. A finished
recording can replay its collected comments or explicitly replace them with
an authorized import. Captured timestamps are approximate wall-clock offsets;
the UI does not seek beyond measured video duration.

The same authenticated local collector may use the existing count ingestion
API for multiple independently verified rooms. Count and chat submission are
separate operations: chat rows do not increment or prove coverage of measured
comment counts. No live provider adapter is supplied. A compatible authorized
source and genuine event validation are still needed before claiming automatic
chat or gift delivery.

Validation: isolated tests cover strict parsing, local persistence,
authorization, CAS replacement, failed-save rollback, maintenance protection,
backup exclusion, and the unchanged engagement counts. Synthetic browser tests
cover literal text, paging, playback following and clearing between recordings.

## Optional trusted local audience snapshots

The same separately authorized collector can supply concurrent viewer snapshots
and cumulative room-like totals through
`POST /api/recordings/{id}/audience-observations`. This is a local,
authenticated input contract, not a new TikTok provider or signer connection.
It uses the same admission checks as the local count and chat routes:
explicit opt-in, no competing automatic event source, fresh independent
matching room evidence, active media, no maintenance drain, room change,
access refusal or durable signer block. The incoming observations can never
refresh independent room evidence or authorize subsequent collection.

Illustrative synthetic body:

```json
{
  "confirm": true,
  "room_id": "123",
  "observations": [
    {"seconds": 30, "viewers": 0, "total_likes": 100},
    {"seconds": 45, "viewers": 12, "total_likes": 125}
  ]
}
```

Each request accepts 1–60 strictly ordered observations within the current
media position and no more than 120 seconds behind it, at 0.1-second
precision, with a 64 KiB request limit. Null/omitted metrics are unknown;
zero is a real measured value. The collector must validate the provider's
semantics and may not substitute total views or popularity for concurrent
viewers. Gauges are not engagement deltas: received likes and cumulative
likes remain separate, and rates do not bridge sources. Exact repeated
observations from the same source are idempotent within the accepted time
window. Conflicting or out-of-order observations reject the entire batch.
Per metric, new local samples must be at least five seconds apart and
are capped at half of the native viewer sample budget (20,160 samples).
This leaves capacity for independent platform samples. A response counts
individual accepted/duplicate metric observations, not rows. A failed durable save restores both previous sample arrays. Source
labels distinguish local observations from independent metadata probes.
No credentials or provider event payloads are accepted.

Both the target list and all three local input routes require an actual
configured account and authenticated session, even in legacy guest mode,
and enforce the shared collector gate. Count and audience requests are
limited to 64 KiB before JSON parsing; chat requests are limited to 128 KiB. No production settings are changed by installation.
No working live provider is bundled; permission and actual event delivery
must be established before using the interface.
