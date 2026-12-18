<p align="center">
  <img src="https://img.shields.io/badge/python-3.12+-blue?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/yt--dlp-latest-red?logo=youtube&logoColor=white" alt="yt-dlp">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
  <img src="https://img.shields.io/badge/dependencies-4-purple" alt="4 dependencies">
</p>

<h1 align="center">StreamRec</h1>

<p align="center">
  <strong>Self-hosted live stream recorder with a fast, dependency-free web UI.</strong><br>
  Monitor channels across 30+ platforms and capture streams automatically — with recordings library, log viewer, webhooks, and optional password protection.
</p>

---

## Why StreamRec

- **Zero frontend dependencies** — the entire UI is one HTML file. No npm, no build step, no CDN requests. Loads instantly, works offline.
- **Light on resources** — polling pauses when the browser tab is hidden; a Raspberry Pi mode halves CPU/RAM/disk overhead.
- **Set-and-forget** — channels are polled for live status and recorded automatically the moment they go online, with infinite retry/backoff on dropouts.
- **Recordings library** — browse, preview, favorite, archive, and download finished captures from the web UI.

## Features

**Recording**
- Auto-record when a channel goes live (per-channel toggle or global master switch)
- One-click manual recording from the dashboard
- Quality selection (Best / 1080p / 720p / 480p / Lowest) and format (MP4 / MKV / TS)
- Per-channel overrides for quality, format, max duration, and max streams kept
- Automatic faststart remux on completion for smooth playback
- Stalled-stream detection with optional auto-stop

**Reliability**
- Auto-retry with configurable attempts and delay when a stream drops
- Process-tree termination (no orphaned yt-dlp/ffmpeg after crashes)
- Startup sweep kills leftover recorder processes from a previous unclean stop
- Live log viewer for the active session, retained after it ends

**Platform support** — 30+ sites via yt-dlp, including YouTube, Twitch, TikTok, Kick, Bilibili, Douyin, Huya, Douyu, SOOP, Niconico, Twitcasting, Bigo, Dailymotion, Facebook, Instagram, Twitter/X, Vimeo, Rumble, and more.

**Security**
- Optional local account (PBKDF2-hashed password) — when set, the whole API requires a session
- Same-origin protection for cookie-authenticated state changes
- SSRF guards on channel URLs and webhooks
- Dangerous yt-dlp flags blocked in user-supplied extra args

**Notifications** — Discord embeds (rich: thumbnail, duration, size) or generic JSON webhooks for Slack/ntfy/custom.

## Getting Started

### Docker (recommended)

```bash
git clone https://github.com/MousaXD/streamerREC.git
cd streamerREC
docker compose up -d
```

Open `http://127.0.0.1:8080` and create a password-protected account (at least 12 characters). Recordings land in `./recordings`.

The default Compose deployment is hardened: the recorder runs as UID/GID 999 without Linux capabilities, with a read-only root filesystem, a private internal network and a localhost-only published port. A fixed-target unprivileged relay publishes the dashboard on localhost without giving the recorder a route to the internet. A separate unprivileged Squid proxy allows HTTP/HTTPS to public internet destinations, including streaming APIs and CDN domains, without a domain whitelist. Private, loopback, link-local and reserved destinations remain blocked. Nonstandard ports are blocked except CONNECT to public `cubetecn.com` CDN hosts on ports 1450-1469 for BIGO HLS; user-entered channel URLs still require standard ports. Other supported platforms can be added by public URL without rebuilding. External browser thumbnails, webhooks, custom proxies and custom downloader flags are disabled in this mode. HTTPS tunnels are not TLS-inspected. Public-web egress is less restrictive than a domain allowlist: a compromised recorder or dependency could send its accessible data to public destinations. Container isolation does not make code injection impossible.

For an existing rootless Docker installation, ensure the recording directory is writable by the container's *mapped* UID (not necessarily host UID 999). Inspect the mapping with `docker compose exec streamrec cat /proc/self/uid_map`; grant a narrowly scoped ACL to the mapped UID on `recordings` only, never change ownership or permissions of your entire home directory. Back up `recordings/state.json` and any account file before migrating. A fresh directory can be initialized with the same scoped access. Do not commit recordings, credentials or exported configuration.

### Manual

Prerequisites: Python 3.12+, [FFmpeg](https://ffmpeg.org/download.html), [yt-dlp](https://github.com/yt-dlp/yt-dlp#installation) on PATH.

```bash
pip install -r requirements.txt
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Open `http://localhost:8000`. Recordings default to `~/StreamRec/recordings`. The manual deployment is a compatibility mode without Compose network isolation; use hardened Docker for privacy-sensitive use.

## Finding your way around StreamRec

- **Channels** opens the monitor. Select a status count to filter the list, then narrow it by platform or search. The counts cover the whole workspace. A live channel can also be recording. **Operations** opens maintenance and storage diagnostics.
- **Recordings** groups saved media by account. Choose an account or **All recordings**, then expand **Filters and thumbnails** for date, collection and tag filters. Open a recording to jump between the video and available sections such as viewer counts, chat, subtitles and clips.
- **Backups** shows sync progress, jobs that need a decision and local storage options. Backup settings are saved separately.
- **Settings** groups monitoring, storage and live engagement under General. On smaller screens, use the category picker to switch sections.

Press **/** to focus search in Channels, Recordings or Backups. Channel and recording grid or list preferences are saved separately in this browser.

## Live channels, viewer analytics, and connected accounts

- **Add Channel:** choose TikTok Live or BIGO Live and enter the username / BIGO ID. StreamRec generates the canonical live URL automatically. The optional custom URL mode is for public streaming URLs. Regular TikTok video URLs are rejected.
- **TikTok capture fallback:** StreamRec first uses yt-dlp for live metadata and viewer counts. If that result is inconclusive, the pinned Streamlink TikTok plugin can resolve an available public stream. At recording startup StreamRec prefers Streamlink when that plugin confirms playable video, even if yt-dlp metadata succeeded; this avoids an unreliable second yt-dlp lookup. Both engines use the same isolated proxy and optional scoped cookie snapshot. Streamlink captures FLV and remuxes locally to the chosen container. It prefers a compatible H.264 video rendition; quality tier names do not guarantee exact pixel dimensions. Streamlink does not expose concurrent viewer counts, so those samples remain unavailable until yt-dlp supplies them. If both supported engines fail, status is **UNVERIFIED**, not a confirmed offline result, and normal monitoring continues. A public stream can still be unavailable to either engine.
- **BIGO capture quality:** Best selects the highest advertised HLS rendition by short-edge resolution and bitrate; numeric quality settings select within the requested resolution when available. If the authorized public-room response advertises separate HTTPS HLS CDN URLs, the recorder samples up to two alternatives, compares actual video dimensions and available bitrate with FFprobe, and preserves the selected source's sampled bytes. Single-source recordings retain their normal startup path. The recorder can fall back if opening a rendition fails. If BIGO returns only one media playlist, higher quality is not guaranteed. The capture is remuxed without video upscaling or re-encoding.
- **Live audience:** channel cards show the last reported concurrent viewer count and when it was checked. Counts expire after 60 seconds, and a failed/missing check never becomes zero. New TikTok recordings target checks every 15 seconds using the room-info metadata endpoint, with yt-dlp as a fallback; other platforms target 30 seconds. Each active recording is scheduled independently with a bounded viewer-probe pool separate from remux work. The platform controls the actual freshness and availability of its counts, so these are not guaranteed real-time values. No cumulative views, likes, or popularity are substituted. BIGO counts require an explicitly concurrent field. Recorded samples include their source and room ID when known, and new recordings retain check/miss totals and reasons. Older missing observations cannot be reconstructed.
- **TikTok likes:** the recording insights player includes a likes/min or likes/sec timeline, measured interval totals, weighted average rate and clickable peak intervals. It uses explicit cumulative `like_count` readings (or `stats.like_count` when the primary field is missing) from the same TikTok room request (no extra poll). Rates are differences divided by actual elapsed time; the first sample is a baseline, long gaps, counter resets and source changes are excluded, and missing values never become zero. Platform caching can delay readings. No historical backfill or gift-rate estimation is attempted.
- **Recording library:** the Recordings tab opens to accounts grouped by platform rather than loading every video. Each account shows saved live recordings, clips, total measured media duration and storage. Open an account to browse its recordings and sort by date, duration or viewer peak. Removed channels remain visible if their media still exists, and monitored channels appear even when empty. Duration is measured with FFprobe after capture or clip creation; older media is measured gradually in the background. Unknown durations are marked as incomplete totals, and failed attempts without saved media are excluded. A reconnect can produce multiple recordings from the same broadcast; the count is saved recording sessions, not unique broadcasts.
- **Playback:** open a recording's player and viewer timeline. Highest observed count, sample average, top observed moments, and observation coverage describe measured samples only. Gaps represent missing observations, not interpolated viewers. Click a measured point or **Jump to peak**. Audience offsets are wall-clock estimates from the first media bytes, not frame-accurate synchronization; stream buffering and discontinuities can shift them. Observations beyond playable media are not silently clamped. Unsupported browser formats can be downloaded, with observation timestamps still visible. Viewer samples and new collection diagnostics persist in the recording index.
- **Connected Accounts:** public streams normally need no account. Under Settings → Connected Accounts, choose the platform, sign in on its official website, and connect the session using the local browser connector (or import a Netscape `cookies.txt` file). No platform password is entered into StreamRec. See [browser connector setup](browser-extension/README.md) for the one-time Chrome/Brave/Chromium setup. The session is scoped to that platform, mode 0600, and snapshotted privately for each request. A stored session does not prove the platform accepts it; sessions can expire. **Check sessions** validates local scoped cookies without sending new provider requests, shows the configured channel selection, and displays the most recent normal monitor and viewer checks that used the current saved session. The evidence is process-local and cleared on replacement/restart. A successful public metadata check or recognizable login cookie is not proof of an authenticated account; a refused request does not prove the login has expired. The optional local signer remains anonymous and does not use the connected session. Disconnecting removes the stored session for future requests, not credentials already loaded by a running recorder. Stop that recording if necessary. No additional host browser directories or Docker privileges are granted by account connection.

## Recording backup and sync (Linux Docker host)

Backups are optional and disabled by default. The host runs a small restricted Unix-socket worker; only that worker uses the host's `rclone` configuration. Cloud credentials are never mounted into the recording container or uploaded with metadata. The recorder's isolated network policy is unchanged.

1. Install `rclone` and `setfacl` on the host. Use `rclone config` to connect Google Drive or another supported remote, or create a separate local backup folder. To discover remotes, run `rclone listremotes`.
2. From the repository, run `./install-backup-worker.sh`. On a Docker user-namespace-remapped host, use `STREAMREC_HOST_UID=<mapped UID for container user 999> ./install-backup-worker.sh`. The systemd user service starts with your user session; enable user lingering separately if you require the host worker to run without login. The `backup-control/` directory is private to the host account and the mapped recorder UID.
3. Rebuild/recreate StreamRec with `docker compose up -d --build streamrec` when no recordings are active.
4. In **Backups → Backup settings**, select Google Drive or another configured cloud remote, or select **Custom folder…** and browse an existing writable host folder (Home, Mounted drives, or Removable drives). Cloud remotes use a dedicated `StreamRecBackups` folder. The picker never requires typing a path. Enable **Show hidden folders** to browse dot-prefixed folders such as `.local`; symlinks and recording/control directories remain excluded. Choose **Save settings**, then **Sync changes**, or enable **Back up automatically** before saving. New finalized recordings (including interrupted captures with saved media) are picked up on the next 30-second check when no other job or safety gate blocks work. The 5–1440 minute interval controls retries, reconciliation of existing backups and automatic cleanup, not the initial copy. Saving with automatic sync disabled does not transfer files.
5. **Check all backups** rechecks remote media and metadata checksums and compares local content and current metadata unless bandwidth-saving mounted backups are enabled; in that mode it checks file size, timestamps and metadata without reading remote videos. A failed/unavailable check never qualifies a recording for local removal. The displayed last-verified time is the most recent successful check, not a continuous guarantee of remote availability.

For Cryptomator Linux FUSE mounts (the `fuse.fuse-nio-adapter` backend), saving the destination once with the upgraded host worker and recorder creates a small hidden `.streamrec-destination-id` marker in the chosen folder and any approved historical nested backup folder. Keep these files in the vault. Once enrolled, StreamRec recognizes the original vault after a reboot/unlock and refreshes its transient device, inode and mount ID automatically while idle. The marker is never created during automatic retries, and a missing or different marker blocks automatic reconnection. Existing receipts are reconciled by normal backup verification, not blindly rewritten; local removal still requires the original safety checks. A locked vault must still be unlocked (StreamRec does not store the vault password). A copied marker is a logical folder identifier, not cryptographic authentication of a physical disk or proof of cloud upload. Other mounted filesystem types keep the existing explicit destination authorization.

**Reading the backup screen**

- **Sync changes** handles new recordings first, then failed attempts and changed copies. Current copies are skipped. To recheck stored files, use **Check all backups**. To repeat a specific copy, select that recording and choose **Back up selected**.
- Select a count to filter recordings. The counts overlap. A failed copy can appear in both **Waiting to sync** and **Needs attention**, and an up-to-date file can also be **Backup only**.
- If a previous job blocks sync, choose **Review jobs**. Resume the unfinished work or cancel its remaining files. Completed copies stay in place.
- **Backup settings → Local storage and automatic cleanup** explains which options your destination supports. **Can free space** filters the list to eligible manual removals. Removing a local copy is a separate action with its own confirmation.

For encrypted or cloud-backed mounted folders such as Cryptomator, opt into **Save bandwidth with quick checks**. Routine sync uses an immutable content-addressed filename, local file signature, destination file size/timestamp and small JSON metadata checks, avoiding full reads of remote videos. If an index receipt is absent but the local video still exists, its local digest identifies an existing object in either the approved primary or historical nested folder; a missing sidecar can be recreated without another video transfer. Quick-checked copies are not checksum-verified copies and do not prove that the cloud client has uploaded the encrypted data. Manual backup checks also use the lightweight method while this mode is enabled. Explicit single or bulk local removal is available only for unchanged, current quick-checked local copies, excluding favorites, after the user confirms cloud upload completion. The worker rechecks the mounted destination identity, media size, saved timestamp and small metadata receipt, and the app persists the receipt before unlinking local media; no remote video read is needed. Automatic cleanup and full-check catalog recovery are disabled in this mode; explicit restores still download and verify the requested file. This mode is unavailable with secondary destinations or automatic cleanup.
6. **Back up & remove local** verifies both objects, durably saves the receipt, and removes only the local media after explicit confirmation. The recording remains in its creator's account library with its timestamps, duration, favorites, viewer samples and like samples. **Restore local file** verifies and copies the media back without overwriting an existing local file. Restore requires temporary disk space for staging and the restored copy.

The destination contains a `StreamRec/<platform>/<creator>/<recording-id>/<media-md5>/` hierarchy with immutable media and versioned JSON metadata sidecars. All backup operations are one-way copies; there is no remote deletion or two-way mirroring. Automatic local removal is off by default and requires the explicit verified direct-cloud policy described below. A destination must expose reliable file size and MD5 verification via rclone (Google Drive and local files support this); unsupported providers fail safely rather than risking data loss. Local-folder backups on the same disk do not protect against disk failure. When backup is configured, automatic retention/max-recordings pruning and permanent deletion are blocked for backup-managed media; use verified local removal instead. Existing backup-only records retain the original destination even if you later change destinations. The library's storage totals count actual local media separately from backup-only records. Metadata sidecars exclude cookies, credentials, raw capture paths and logs. The full channel/account configuration is not included in media backups; use the separate configuration export where appropriate. Historical missing files cannot be backed up.

Worker diagnostics: `systemctl --user status streamrec-backup.service`, `journalctl --user -u streamrec-backup.service`. The worker is optional; other recording functionality remains available without it. Host integration tests: `python3 -m unittest discover -s tests -p 'test_backup_worker.py' -v` (requires rclone).

### Offline regression verification

```bash
docker compose build streamrec
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:size=256m,mode=1777,exec \
  -e RECORDINGS_DIR=/tmp/test-recordings \
  -v "$PWD/tests:/tests:ro" --entrypoint sh streamerrec-streamrec:latest \
  -c 'python -m unittest discover -s /tests -p "test_*.py" -q && python /tests/smoke_live_features.py'
```

The temporary executable fixture in this **test-only** container supplies synthetic platform counts and creates real MP4 media with FFmpeg. The production container keeps its existing restrictions. No personal recordings, real cookies or external network access are needed.

Verify the Squid destination and BIGO CDN port policy without external network access:

```bash
docker compose build egress
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:size=32m,mode=1777 --tmpfs /run:size=8m,mode=1777 \
  --tmpfs /var/log/squid:size=8m,mode=1777 --tmpfs /var/spool/squid:size=16m,mode=1777 \
  --add-host private-check.cubetecn.com:127.0.0.1 --add-host public-check.cubetecn.com:8.8.8.8 \
  -v "$PWD/tests/check_egress_policy.py:/tmp/check_egress_policy.py:ro" \
  --entrypoint python streamerrec-egress /tmp/check_egress_policy.py
```

## Configuration

### Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `RECORDINGS_DIR` | `~/StreamRec/recordings` | Where recordings and state are stored |
| `STREAMREC_PI_MODE` | `0` | `1` enables low-power optimizations (fewer pollers, capped buffers, 1 ffmpeg thread) |
| `STATIC_DIR` | directory of `main.py` | Where `index.html` is served from |

### Web UI settings

Everything else is configured in the UI: check interval, default quality/format, auto-convert to MP4, retention days, max duration, auto-retry, proxy, cookies, webhooks, and low-power mode. All settings persist in `state.json` inside the recordings directory.

## Recordings layout

```
recordings/
├── Twitch/<channel>/<date>/<name>_<date>_<time>.mp4
├── Kick/<channel>/<date>/…
├── cookies/          uploaded cookies.txt files
├── _archived/        archived recordings
├── state.json        channels, settings, recording index
└── account.json      local account (only if you set a password)
```

## Cookies / sign-in-required streams

Prefer **Settings → Connected Accounts** to pair the platform-scoped connector or upload a Netscape cookie file for that platform. Legacy cookie uploads remain available under Settings → Cookies; the hardened recorder only supplies cookies for the matching platform. Never upload a browser-wide cookie dump.

## Network policy

The hardened Compose deployment does not support user-configurable proxies, extra downloader flags or webhooks. The optional legacy WireProxy Dockerfile is not part of the hardened deployment. The proxy logs destination hostnames and status codes, not stream URLs. Inspect them with `docker compose logs egress`.

## Authentication

Hardened Compose requires an account before API access and prevents reverting to guest mode. Log in again after password changes or server restarts. The localhost binding is intentional; do not publish this service directly to the internet. Manual compatibility mode retains optional guest mode.

## Updating yt-dlp and dependencies

In hardened mode in-place updates are disabled. Update the pinned `YTDLP_VERSION` and independently verified `YTDLP_SHA256` in the Dockerfile, review the release, and rebuild with `docker compose build && docker compose up -d`. The Python dependencies are installed from a version- and SHA-256-locked `requirements.lock` file. Review and regenerate the lock when upgrading packages. The base image is digest-pinned; update its digest deliberately. Build-time package retrieval uses the normal package repositories; runtime egress remains proxied to public HTTP/HTTPS only.

## API

FastAPI auto-docs at `/docs`. Quick reference:

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET/POST` | `/api/channels` | List / add channels |
| `PATCH/DELETE` | `/api/channels/{id}` | Update / delete a channel |
| `POST` | `/api/channels/{id}/record` `…/stop` `…/kill` | Recording control |
| `POST` | `/api/channels/{id}/refresh` | Re-fetch metadata + live status |
| `GET` | `/api/recordings` | Recording index |
| `GET` | `/api/preview/{id}` `…/download/{id}` `…/{id}/log` | File access |
| `POST` | `/api/recordings/{id}/favorite` `…/archive` | Organize |
| `GET/PATCH` | `/api/settings` | Configuration |
| `GET/POST` | `/api/account` | Local auth |
| `GET` | `/api/health` `/api/disk` | Status |

## Reliability and backup upgrade

- Docker deployments reserve 5 GiB of free space by default. Adjust **Minimum free space** in General settings; zero disables the reserve. New recordings are blocked below the reserve and existing captures are stopped gracefully. Media conversion, clipping and restore also check available space.
- The first upgraded startup imports the existing JSON index into `recordings/state.sqlite3` without changing media files. SQLite transactions are authoritative; `state.json` remains an atomic compatibility export. Preserve both files and back up the recording directory before upgrades. A corrupt index fails closed rather than silently starting an empty library. For a downgrade, stop the application first and retain the SQLite database as well as the JSON export. If the older version later changes the JSON, archive the stale SQLite database before deliberately importing that newer JSON on re-upgrade. Never remove either index while the application is running.
- In **Backups → Backup settings**, choose a primary destination, optionally add up to four secondary destinations, and save. Saving does not transfer files unless automatic sync is enabled. Manual sync copies media and metadata, verifies both hashes and persists independent receipts. Existing destinations are retained as historical receipts when migrated. Bulk local removal requires explicit confirmation, verified receipts and fresh checks of all configured copies; favorites are excluded from bulk cleanup.
- Backup jobs retain progress and history across application restarts. Pause/cancel takes effect after the current file; after a restart, enabled automatic sync rebuilds its queue from current receipts for the same destination and mirrors. This also clears older restart interruptions for the same enrolled Cryptomator vault. Paused jobs, new manual jobs and interrupted removal, restore or verification jobs still need review. Job-level progress counts processed media bytes; the current-copy panel separately reports real rclone bytes, speed and copy ETA when available. Verification and hashing may not have speed statistics. Mounted-folder copy speed does not measure upstream cloud sync. Manual cancel does not disable scheduled sync.
- Automatic local cleanup is disabled by default. It requires explicit confirmation, automatic sync, a positive disk reserve and a validated direct cloud backend. It only considers old, non-favorite verified recordings. Mounted folders (including Cryptomator) cannot prove cloud-provider durability, so they are ineligible for automatic cleanup.
- The backup catalog can recover missing index entries from verified sidecar metadata and media. Existing recording IDs are never overwritten. Mounted backups support checksum-verified playback without restoring the full file. Configured rclone remotes can also serve bounded ranges after size and MD5 verification of media and sidecar; provider-reported verification is refreshed periodically, not a checksum of each streamed block. Playback performance and range support vary by backend. Restore locally if playback is unsupported or slow.
- The recording library includes an All recordings view, creator/title search and a local-date filter. Use the # control on a recording to add up to 20 tags and 20 collection labels (one per line, 64 characters each). Labels are included in the next verified backup metadata sync and restored by catalog recovery. Filter the library by label or collection.
- Enable **Thumbnails** in a recording list to request small preview frames from local video. A single bounded FFmpeg decoder generates them on demand; up to 64 frames are cached in server memory, not uploaded or stored as extra files. Backup-only recordings still use the placeholder until restored.
- Playback saves the last position periodically, on pause and on close, and offers a Resume button. Recently played sorting uses the last saved playback time. Viewing history remains in the local index and is deliberately excluded from backup sidecars.
- **Compare creators** reports captured media duration, observed live viewer peaks and sample coverage, excluding clips. **Group by broadcast** associates TikTok files only when collected room IDs agree and creator identity matches. Other files remain separate; neither capture duration nor file counts imply total broadcast time or unique broadcasts. The TikTok viewer collector now falls back to the user-room endpoint used by Streamlink, accepting only matching creator and room identities and explicit concurrent viewer counts. Like-rate data requires a genuine room-level like counter; unavailable likes are not estimated.

- The player suggests nonoverlapping highlight clips around measured viewer peaks, viewer increases and valid like-rate intervals. Choose a length or enter your own start/end seconds. Creating a clip requires confirmation and a finished local source, retains the original, and stores the source recording ID. Stream-copy timing can differ from the requested timestamps because of keyframes. These are audience-based suggestions, not AI video-content analysis.
- Import SRT or WebVTT subtitles (UTF-8, max 1 MiB) in the player, search a transcript or all recordings, jump to matching timestamps, and export VTT. Imported and locally generated subtitles are included in subsequent verified metadata backups. Search results are rendered as plain text. Transcript recognition may contain errors.
- Enable backup completion/error notifications in Backup settings to receive in-app toasts while the dashboard is open and authenticated. No external webhook or private media is sent. Notifications reset on logout or page reload; job history remains persistent.

### Local TikTok Signer engagement (optional)

> **Unified signer development checkpoint:** the signer source is imported under `signer/` at the pinned upstream revision. The new bundled image and unified installer are candidates, not a verified production release. Until the Rust build, license/privacy review, offline integration tests and safe migration gates pass, retain the existing separate signer deployment. Do not start both implementations, retry a refused provider request, or build Rust on a recording host with inadequate reserve. See [unified signer deployment](docs/unified-signer-deployment.md) and [development handoff](DEVELOPMENT_HANDOFF.md).

For the unreleased unified candidate, use the staged workflow described in [unified signer deployment](docs/unified-signer-deployment.md): `./install.sh --check`, explicit mapped-UID asset preparation, then exact reviewed image IDs for staging. Enrollment is separate and only for a verified first attempt. No service is implicitly started, no existing key is overwritten, and a spent or runtime-blocked state is never reset. Local readiness and scheduling status are available in the dashboard; neither health nor observed event timestamps establish upstream availability. See [release audit](docs/unified-release-audit.md) for the remaining build and redistribution gates.

The following separate-broker instructions describe the legacy deployment, not the unified candidate.

The hardened deployment can use the separate local broker from https://github.com/MousaXD/tiktok-signer. It is designed to collect public TikTok LIVE engagement using an anonymous guest identity. Its engagement socket requires the isolated egress proxy; actual HTTP bootstrap, discovery and signing proxy behavior remains unverified. See [the pinned signer source audit](docs/signer-architecture.md) for the routing and refusal gates. It does not require an Euler Stream account or a TikTok login. Only validated event counts and temporary deduplication IDs cross from the broker to the recorder on the engagement endpoint. Neither component persists chat text or viewer identities in the recorder's engagement index. The local broker's randomly generated access key is not a commercial API key.

The broker runs as a separate Compose project with no published ports, no access to recordings or private cookies, a read-only filesystem, a 256 MiB memory cap, half a CPU, and one active engagement stream. Its binary, checksum-pinned SDK asset and private key are held under the git-ignored .local-signer directory. A copy of the generated broker key is read from backup-control/local-signer.key by the recorder. For a fresh hardened installation, install Rust/Cargo, a C compiler and ACL tools, then run ./install-local-signer.sh. It checks the isolated network, requires at least 5 GiB of free space on the build and Cargo cache filesystems, builds the pinned fork, verifies the pinned SDK checksum, creates a private local key and never stops the recorder. Disposable build and staging directories are removed on exit; the shared Cargo dependency cache is retained. To check readiness and start or stop the broker without recreating the recorder:

    ./install-local-signer.sh --check-strict
    docker compose -p streamrec-signer -f compose.signer.yml up -d --no-deps local-signer
    docker compose -p streamrec-signer -f compose.signer.yml stop local-signer

The broker deliberately has no automatic restart policy. The read-only strict check verifies the installed binary against the digest recorded at installation, the pinned SDK and deployment prerequisites; it does not start the broker, attest build provenance, or guarantee connectivity. Older one-line revision markers can still be inspected with `--check`, which warns that binary integrity is unverified. Do not automatically enroll their existing binary or reinstall while the signer is active. A future authorized verified reinstall is required for strict checking. After a reboot, start manually only when the readiness and refusal gates are satisfied; do not restart to overcome refusal. The unified candidate requires explicit opt-in even if a key is installed; an existing explicitly saved preference is preserved. The legacy released recorder may still default to the local signer when its key is installed. The candidate also blocks subsequent local broker attempts after an explicit local refusal, independently of settings toggles; it does not provide an automatic reset. The **Local TikTok Signer engagement** setting takes precedence over Euler. Only one verified active recording is collected at a time. Failed or closed connections are not automatically retried for that recording. Explicit local broker refusal or rate limiting remains latched for the recording even if the setting is toggled. A local broker refusal is not proof of an upstream refusal; never rotate identities or initiate retries to overcome it. Existing data from different collectors is not mixed within a recording.

Received likes use burst counts, shares and follows count individual confirmed social actions (not running totals), and gifts count completed streak units only when the provider supplies a stable group ID. The same measured-window, deduplication and backup rules apply. Quiet, interrupted or unobserved intervals are not assumed to contain zero events. This unofficial TikTok connection can stop working if the platform changes or refuses anonymous access.

### Optional Euler Stream public engagement

The built-in managed public-event connector uses the existing isolated egress proxy and a fixed TLS WebSocket at ws.eulerstream.com. It sends the public creator handle and your Euler API key, but never TikTok cookies, login credentials, or recording contents. Euler Stream is an external provider and its rate limits and plan terms apply. Create an account/key at https://www.eulerstream.com/register, then run ./configure-euler.sh on the host and paste the key at the hidden prompt. The key is stored in the private, git-ignored backup-control/euler.key file, readable only by the host owner and mapped recorder UID. It is never included in settings exports, backups, or API responses. Enable **Euler Stream public engagement** in Settings. Removing the key or disabling the setting stops collection; no restart is needed once the upgraded image is deployed.

The connector accepts the documented v2 event schema, checks room ID and fresh timestamps, deduplicates message IDs and completed gift streaks, ignores initial history, and persists only aggregate counts in 15-second windows. Metrics with no observed events remain unmeasured, and rates cover the observed intervals only. Incomplete or interrupted intervals are discarded. At most two active connections, five-minute retry delay per recording, no redirect following, no private TikTok session and no paid subscription automatically selected. Provider payloads, usernames of commenters, comment text and secrets are not stored. Live event delivery depends on the provider; a missing API key or provider failure is shown as unavailable, not fake zero activity.

### Optional local engagement input

Live-event counts require a real, trusted collector. The built-in TikTok metadata probe does not supply reliable gift or chat events. StreamRec provides an authenticated, opt-in local ingestion interface, disabled by default; it makes no new outbound connections and does not send cookies, room IDs or session tokens to a signer. Only enable the setting **Local engagement input** if a trusted local adapter is available.

Use the existing authenticated local API (the session bearer token stays on the machine). `GET /api/engagement/targets` lists current TikTok recording IDs, recently verified room IDs, media start times and the last accepted interval endpoint. `POST /api/recordings/{id}/engagement` accepts up to 60 windows in a request, for example this **synthetic schema illustration**:

```json
{"windows":[{"start":15,"end":30,"room_id":"123","likes":120,"gifts":3,"comments":8,"shares":null,"follows":null}]}
```

Intervals are seconds relative to captured media start, 1–60 seconds long, nonoverlapping, and must match the active room. Collectors must deduplicate provider events, count only completed gift streaks (gift units, not monetary value), and send null for unmeasured metrics; zero means measured and no events received. Identical batches can be retried safely. Late windows more than two minutes behind media time, conflicting duplicates, stale room observations and invalid counts are rejected. The player displays received counts, rates, peak intervals and coverage; gaps remain missing. Metadata backups and recovery preserve accepted windows. Clips retain only wholly included windows. This input interface is not a bundled live-event provider; no real engagement is collected until a compatible trusted collector supplies it.

### Optional local speech recognition

StreamRec supports an operator-installed [whisper.cpp CLI](https://github.com/ggml-org/whisper.cpp/tree/master/examples/cli) and local model file. The recorder does not install dependencies, download models, or send audio to an external AI provider. On the host, install a trusted build of `whisper-cli` and a compatible multilingual model. Configure the host worker's systemd user service using `systemctl --user edit streamrec-backup.service` with a drop-in such as:

```ini
[Service]
Environment="STREAMREC_WHISPER_CLI=/absolute/path/to/whisper-cli"
Environment="STREAMREC_WHISPER_MODEL=/absolute/path/to/model.bin"
```

Reload/restart the host worker only when backup, capture and transcription work are idle. In a finished recording's player choose the language and **Transcribe locally**. One job at a time, local recordings up to four hours, two inference threads, ten-minute audio chunks, and bounded process timeouts. The app refuses to start transcription during active recording and requires free disk space. An interrupted job must be retried when the worker is idle. If the engine is not installed/configured, import existing subtitles instead. Recognition accuracy and throughput depend on the installed model and hardware. The automated suite verifies audio extraction, adapter arguments and import/recovery using a synthetic CLI fixture, not actual speech-recognition quality.

Restart the host backup worker when upgrading its code, and recreate the recorder container only after any active capture and backup job finishes. Test with disposable media before enabling removal policies. Cloud catalog recovery and playback depend on the selected storage backend.

## Raspberry Pi / low-power mode

Set `STREAMREC_PI_MODE=1` (or toggle in Settings): concurrent subprocess cap drops 6 → 3, polling intervals double, ffmpeg runs single-threaded, and download buffers shrink to 32 KB.

## Project structure

```
streamerREC/
├── main.py               # FastAPI backend — API, recording engine, monitor loop
├── index.html            # entire frontend (single file, no build)
├── Dockerfile            # main container
├── Dockerfile.wireproxy  # optional VPN sidecar
├── docker-compose.yml
└── requirements.txt      # 4 packages
```

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| Recording fails immediately | Update yt-dlp (Settings → System). Extractors break often. |
| Logs empty during recording | Update yt-dlp — very old versions silence output with `--print`. |
| "URL rejected: private/internal host" | You added a LAN/local URL — blocked intentionally (SSRF guard). |
| Doubled recordings after a crash | Fixed by the startup sweep; make sure you're on the latest code. |
| Streams 403 on Twitch with cookies | Re-export fresh cookies; Twitch rotates tokens aggressively. |

## Contributing

PRs welcome. Keep the frontend a single file and dependency-free.

## License

[MIT](LICENSE)
