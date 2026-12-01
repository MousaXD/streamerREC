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

This is **not automatic live-chat capture**. The existing broker intentionally
emits aggregate counts only. Imported chat does not change observed comment
counts or imply complete coverage. No provider access refusal is retried or
circumvented by this feature. Previously uncaptured messages cannot be recovered
from counts alone. A separate reviewed, authorized capture interface would
be required to enable automatic replay.

Validation: isolated tests cover strict parsing, local persistence,
authorization, CAS replacement, failed-save rollback, maintenance protection,
backup exclusion, and the unchanged engagement counts. Synthetic browser tests
cover literal text, paging, playback following and clearing between recordings.
