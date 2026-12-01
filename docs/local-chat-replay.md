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
