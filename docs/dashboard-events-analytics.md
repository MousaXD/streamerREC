# Dashboard updates and historical analytics

The existing channel, health, recording, viewer, account and settings endpoints
retain their formats and auth boundaries. `GET /api/version` now advertises
`dashboard_events_version: 1` and `capture_outcomes_version: 1`. Older
clients may ignore both; the UI uses its existing polling behavior with
older servers, in guest mode, or if EventSource fails.

## Advisory invalidations

An authenticated same-origin dashboard can use `GET /api/operations/events`
(`text/event-stream`). Named `invalidate`, `renew` and `session-end` events have an
empty JSON object only: no tokens, revisions, channels, media or paths on the
wire. A new or reconnected stream always invalidates its old view. Fetch the
normal endpoints for current data. No event replay or state mutation.
In-flight subscribers share no queues. At most eight connections; excess
return 429 with Retry-After. Changes coalesce over two seconds; heartbeats are
sent after four seconds of quiet. Six-second leases end with a renewal hint
so an open dashboard cannot use up the recorder shutdown grace period. The
browser closes hidden feeds, rechecks generation before applying callbacks,
falls back to ordinary polls on errors, and retries after 30 seconds. Active
capture cards still poll at five seconds, idle dashboards at least every 15.
Transient monitor fields need not change the durable revision. Status
notifications are hints, not a reliable audit or capture/control protocol.

The fixed-target TCP ingress forwards bytes without HTTP buffering. An
independent HTTP reverse proxy must preserve streaming and same-origin cookie
authentication. Test locally before enabling a custom proxy; polling requires
no changes. No cross-origin CORS, proxy reconfiguration or token-in-URL needed.

## What the numbers mean

* Historical completion = completed/archived terminal **recording segments**
  with indexed local media or a backup reference, divided by non-clip terminal
  segments with either a recorded start or such a media reference. An error
  with partial media stays in the denominator and is not a completed capture.
  Pre-start or unclassified entries, including failed probes lacking media and
  start evidence, are reported separately. Missing broadcasts, reachability,
  copy integrity and stream-wide success cannot be inferred. Empty
  denominators mean “no classified attempts” rather than 0% success.
* Observed peak trend compares two complete seven-day windows in UTC, excluding
  the present day, classified by the segment creation date. Only actual
  concurrent viewer values count; measured zero is distinct from no samples.
  The UI reports sample-bearing segment counts. Durations are measured media
  durations, not inferred broadcast durations. Aggregate counters use bounded
  extra state per creator during existing account grouping; group summaries are
  recomputed on request and are not a persistent incremental database index.
* The recording viewer endpoint adds `sample_spacing`. A spacing gap is
  greater than 1.5 times the nominal sampling interval between consecutive
  valid observations in one room. Room or clock discontinuities reset spacing;
  endpoints remain recording-relative. Long spacing is not measured coverage,
  a viewer count, or a confirmed outage. Refusals and source tags retain their
  original semantics. EngagementTotals consumes ordered validated batches in
  constant working memory per recording. Never combine cumulative likes with
  received event increments. No raw event/sidecar expiration or deletion is
  introduced. Existing detailed timeline/pagination and retained-data caps
  remain; long histories may still take time to load.
