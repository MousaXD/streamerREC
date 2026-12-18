# Storage and media diagnostics

These changes retain the existing recorder, backup worker protocol, recording root,
media retention settings and deletion fences. Disk reporting, cleanup previews,
thumbnail generation and the offline media sample never delete, restore, or edit an
indexed file.

## Disk and cleanup

* `GET /api/disk` reports sampled capacity, an additive stale/unavailable marker,
  and advisory capture headroom. The logical aggregate uses one background
  scanner per process and at most 20,000 entries or a 200 ms cooperative scan
  budget. Individual filesystem syscalls cannot be guaranteed to finish within
  that budget. A caller waits at most one second, can reuse marked-stale data for
  the same root, and never starts a concurrent scan on timeout. If marked
  partial, the aggregate is the observed portion, not a complete inventory.
  Sparse files, compression, staging, storage quotas and copy-on-write undermine
  a conversion from logical bytes to physical reclaim. Linux uses descriptor-relative
  traversal with no followed directory links; other hosts use sampled canonical
  paths. Do not use this endpoint to authorize removal.
* Capture ETA requires a positive increase between two fresh observations and
  uses the higher of measured capture growth and net free-space decline;
  subtracting both would double-count some writes. Unknown capture growth,
  changing active IDs or reserve, stale samples and an inaccessible volume do
  not yield a reassuring ETA. Incomplete sampling or known finalization, clips
  or backup activity lowers confidence. ETA does not predict bursty writes or
  future simultaneous jobs. Existing capture admission and emergency stop still
  independently sample the configured reserve without the telemetry cache.
* `GET /api/backup/cleanup-plan` is a dry run for existing low-space cleanup,
  including target bytes, candidate reasons, reasons counted among examined
  skipped records, and an explicitly incomplete flag where applicable. Its
  estimates are logical sizes; examined skip counts cover only the scan before
  the space target or preview budget. It excludes favorites, any opt-in true
  `is_pinned`/`pinned` marker, active/finalizing work, rows requiring review,
  missing or unsuitable receipts, hard links and duplicate indexed pathnames.
  The pin markers are honored but no pin editing UI or pin lifecycle has been
  introduced. Existing ordinary age/channel pruning and verified, opt-in
  automatic eviction honor those markers as well. Explicit manual deletion
  rules have not been expanded. The preview does not launch a worker operation
  or substitute for rechecking evidence and policy at deletion.
* Same mounted folder, quick check, empty upload queue and a stable vault
  identity do not demonstrate durable cloud completion. Automatic mounted
  cleanup remains disabled. See [Encrypted upload evidence](encrypted-upload-evidence.md).
  A trusted uploader must tie the precise plaintext media/sidecar hashes to
  every required ciphertext object and ancestry, while a separately
  authenticated provider collector confirms corresponding namespace/IDs,
  ciphertext hashes, revisions and current non-trashed state. Signed offline
  fixture comparisons do not prove that those producers or actual provider
  observations exist in this installation. No real provider test or removal
  experiment is part of this modernization.
* Multiple roots, per-channel byte quotas, opt-in root migration, broad
  duplicate/orphan adoption and new automatic temporary cleanup remain
  unimplemented. Current stage/orphan review and per-channel count limits
  remain intact. Storage migration needs an ownership-aware, crash-testable
  publication protocol, not file moves based on this aggregate.

## Media and playback

* `GET /api/recordings/{id}/thumbnail?at=10` optionally requests a local video
  frame at an integer offset in seconds. Without `at`, the route is still the
  original poster image. There is no precomputed storyboard. FFmpeg is limited
  to one decoder at a time, capped pending work, one frame up to 320 pixels per
  edge, 256 KiB output, and local file format/protocol allowlists. The cache is
  process-local (64 entries and 4 MiB), keyed by file identity including ctime
  and offset, and shares identical in-flight requests. Current recording
  ownership and the file identity are sampled again before returning JPEG
  bytes. The browser response is private and not externally cacheable.
* On Linux with `/proc/self/fd`, FFmpeg and ffprobe use a pinned regular-file
  descriptor; other hosts retain pre/post resolved-path identity checks, not a
  descriptor guarantee. No capture, backup, playback authorization or
  integrity check uses thumbnail/probe cache contents. Duration backfill
  advances across bounded catalog slices and skips active/finalizing records.
* Local range reads and authorization-checked backup-only playback retain the
  previous implementation; no new cross-request remote payload cache bypasses
  worker identity or uses a mounted quick check as a checksum. No new GPU
  acceleration, source repair or fast-start pipeline is enabled. Existing
  recording finalization/remux still retains the source on failed validation.
  An interrupted MP4 without readable indexing can be reported unverified;
  this tool cannot reconstruct its missing data.
* For a disposable local WAV, FLV, or video fixture only, run:

  ```sh
  python -m scripts.inspect_recording_media --file /private/disposable/fixture.flv --at 1
  ```

  Exit 0 and `sample_decoded` means FFmpeg decoded the short sample with a
  positive output timestamp. Exit 2 is unverified, unavailable, or outside
  known duration. Both report `whole_file_verified: false`. The CLI does not
  repair, replace, upload or print a private pathname. Do not treat a successful
  initial sample as a whole-file corruption or audio/video synchronization test.

## Local fixture checks

Use an isolated HOME, temporary RECORDINGS_DIR, installed recorder dependencies,
and ffmpeg/ffprobe. Use a disposable, off-network environment. Run
`python -m unittest discover -s tests -p 'test_storage_insights.py' -v`,
`test_media_thumbnail.py`, `test_media_metadata.py` and
`test_storage_media_api.py` as separate patterns. Run the existing
`test_library_annotations.py` and `test_storage_review_api.py` as well. Stop
if a stale/replaced file returns a thumbnail, pinned or shared paths appear as
eligible candidates, missing disk data claims a valid forecast, or a mounted
plan claims automatic removal is allowed.

The benchmark compares locally supplied baseline and candidate source trees
over identical synthetic fixtures:

```sh
python scripts/benchmark_media_storage.py --baseline /private/verified-baseline \
  --candidate . --counts 1000 10000 100000 --iterations 5
```

Cold in that report means the process's application cache was reset; OS caches
were not purged. The 100,000-file candidate intentionally returns a partial
inventory, so its latency is not a claim about completing an equivalent full
scan. These workloads do not measure real cloud throughput, real encrypted
source/object mapping, or production capture concurrency.
