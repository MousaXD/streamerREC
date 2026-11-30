# Release storage and signer build audit

Observation date: 2026-11-30. StreamRec baseline
`ce93a8f1815b6065c971bb50b525313244844b6f`. Read-only production
observations and source/cache inspection only. Values below are samples,
not reservations or guaranteed capacity; the recording workload may
continue to consume space. No personal media paths, secret values,
container environment, or individual volume contents were collected.

## Filesystem headroom

The worktree filesystem reported the following via `df -Pk`:

| Metric | Observed |
| --- | ---: |
| Total | 481,824,344 KiB |
| Used | 435,658,500 KiB |
| Available to the caller | 22,853,668 KiB |
| Reported utilization | 96% |
| Inodes used | 16% |

Subsequent `shutil.disk_usage` samples for the worktree, temporary build
root and Cargo home all reported the same total, used and free byte
counts: 493,388,128,256 total, 446,119,186,432 used and 23,397,273,600
available (21.79 GiB). Docker's root filesystem returned the same total
with 22,848,624 KiB available in a separate sample. These are not
independent pools of build headroom. The difference between total minus
used and available is not space that this audit can allocate.

The source-layer candidate script requires 20 GiB free; its current
margin above that threshold is only about 1.79 GiB. The signer
installer's 5 GiB threshold is a preflight minimum, **not a measured
peak Rust build requirement**. Passing either threshold does not prove
that a build can complete while capture data continues to grow. The
release should retain its existing headroom checks rather than lower
them to permit a build.

## Docker accounting

`docker system df` returned aggregate figures only:

| Category | Total / active objects | Size | Reclaimable reported |
| --- | ---: | ---: | ---: |
| Images | 36 / 10 | 7.911 GB | 3.443 GB (43%) |
| Containers | 11 / 11 | 3.178 MB | 0 B |
| Local volumes | 9 / 3 | 223 MB | 156 MB (69%) |
| Build cache | 277 / 0 | 9.68 GB | 3.499 GB |

The default Buildx cache summary showed 6.18 GB shared, 3.499 GB
private, 9.68 GB total, and 9.68 GB labelled reclaimable. The latter
includes shared cache accounting, not 9.68 GB of independently
recoverable filesystem blocks. Do not sum it with the image or
system-df reclaimable figure. Docker labels an object reclaimable
according to its current reference accounting, not according to the
operator's retention, rollback, or data preservation requirements.
An image without an active container can still be the only preserved
rollback image; an inactive volume can contain important state.

No prune, removal, volume inspection, cache reset, image pull, retag or
container lifecycle operation was performed. The data does not
attribute all root filesystem use to Docker, and this audit did not
scan media directories to identify the remaining use. The aggregate
Docker figures are too small and too overlapping to establish that
any particular cleanup would make a full Rust build safe.

## Signer compiler/cache evidence

The installed toolchain reports Rust and Cargo 1.97.1, stable
x86_64-unknown-linux-gnu. Cargo home was inspected by aggregate file
counts and allocated/logical bytes, without reading configuration,
credential files or package contents:

| Cache subset | Files | Logical bytes | Allocated bytes |
| --- | ---: | ---: | ---: |
| Registry source | 48,357 | 1,181,835,332 | 1,300,291,584 |
| Registry archives | 923 | 186,363,602 | 188,235,776 |
| Registry index | 1,204 | 72,679,341 | 75,177,984 |
| Git dependencies | 703 | 46,945,561 | 48,664,576 |

No Cargo-home top-level target directory was found. Neither
CARGO_TARGET_DIR nor RUSTC_WRAPPER was set in the audit command
environment. A scoped filename-only scan found no libreqwest rlib/rmeta
artifacts in Cargo home or prior security audit checkout directories.
Three directories named target were present somewhere under Cargo
home, which does not establish compatible compiled dependencies.
Four prior-audit directory scans were unavailable; no access was
escalated, and no host-wide absence of compiler artifacts is claimed.
Source/archive cache size is not compiled-cache size. Artifact
compatibility would additionally require matching toolchain, target,
features, lockfile and build profile.

The cycle 7 isolated source candidate was still at
`01d142fe1350546588f6db82c5981742a5c6e456`, with a clean tree.
The following dependency-resolution commands were executed against
that checkout with networking disabled in Cargo:

```sh
CARGO_NET_OFFLINE=true cargo tree --locked --offline -p ttl-live-api -e normal,build,dev --prefix none --format '{p}'
CARGO_NET_OFFLINE=true cargo tree --locked --offline --workspace -e normal,build,dev --prefix none --format '{p}'
```

The selected broker graph completed with 184 unique package/version
rows after removing repeated-subtree markers. It includes native/build
work such as cc, prost-build and rquickjs-sys. This is resolution
evidence, not proof that all build scripts, host tools, native
dependencies and sources needed by a test build are available.
The complete workspace graph failed with exit 101 because bindgen
0.72.1 was not available offline; Cargo explicitly refused to make an
HTTP request. No fetch or online retry was attempted.

The host reported 12 CPUs and 14,491,754,496 bytes RAM, with
2,413,199,360 bytes (approximately 2.25 GiB) available at the sample;
swap had 8,797,442,048 bytes free. These point-in-time values are not
an exclusive memory allocation and swap is not equivalent to RAM.
The installer already uses one Cargo job and disables dev debug
symbols and incremental compilation, but no comparable full-test
peak memory, output size, elapsed duration or CPU measurement exists
in the reviewed evidence.

## Release decision and required authorization

There is no defensible numeric estimate of a full Rust test build's
peak disk or RAM from source archive sizes or package counts alone.
The observed resource envelope is 21.79 GiB available shared disk
(about 1.79 GiB above the recorder candidate floor) and about 2.25 GiB
available RAM at sampling. Full-workspace resolution already fails
offline. The smallest useful next verification is the selected
broker package's dependency-compiled tests, including the two
proxy loopback tests, gift fixture and startup integration, not a
canonical workspace build. It still requires dependency compilation.

The operator must separately authorize and provision:

1. A dedicated isolated build/test filesystem with an explicit
   capacity budget, separate from growing recording data and Docker's
   shared root. If a shared filesystem must be used, preserve at least
   the existing 20 GiB candidate floor **plus** independently measured
   peak build output and an operator-approved recording-growth margin.
   The installer 5 GiB preflight cannot substitute for that estimate.
2. A bounded memory/CPU budget for a one-job offline test build, with
   a preflight and abort threshold protecting the active recorder.
   Establish actual peak disk and RSS on the isolated runner before
   considering any production-adjacent build. No particular RAM
   requirement can be inferred from the current graph alone.
3. If complete-workspace tests are required, a separately authorized
   offline dependency cache transfer/provisioning step (at least the
   missing bindgen release, potentially further missing crates).
   Re-run locked offline graph resolution on the isolated runner
   before compiling. No live provider calls are necessary.
4. If space reclamation is considered instead, explicitly identify
   specific disposable cache objects and verify preserved rollback
   images and state backups before authorization. This audit gives
   no approval to delete any object and does not establish a safe
   reclaimable byte total.

For the current release, keep the signer source candidate separate
from the production pin and runtime. The existing recorder candidate
gate can be evaluated independently with a fresh disk measurement;
the uncompiled signer integration, real proxy routing, durable
broker-wide runtime refusal handling and persistent state-mount
lifecycle remain separate release blockers for a signer upgrade.
Do not enable automatic restart or increase relay concurrency to
work around them.

No builds, tests requiring Rust dependency compilation, provider
requests, restarts, recording/monitoring changes, data deletion or
production writes were performed during this audit.

## Cycle 9: executable offline feasibility gate

The separate-runner preflight is now implemented in
`scripts/signer_build_preflight.py`. It checks the exact reviewed cycle 7
source tree (Git tree 5332264916ed34b8f38a1c67466205a9cc7a15b7),
including actual regular-file bytes and executable bits, rather than
trusting a Git status or an arbitrary caller-supplied revision. The
source directory must contain no extra files (including ignored build
output). The source, target, Cargo cache and scratch directories must
be existing, canonical, non-overlapping directories on a single device
different from the explicitly designated protected root. A separate
device is not proof of independent physical storage or an isolated
host; the operator must provision and verify both.

Run only on a separately authorized Linux cgroup-v2 test runner, with
preprovisioned trusted toolchain binaries, a non-secret offline Cargo
cache and no production mounts. Example invocation (replace every path
and both resource-budget placeholders with operator-approved values):

```sh
python3 scripts/signer_build_preflight.py \
  --protected-root /protected-filesystem \
  --source /build-volume/source \
  --target /build-volume/target \
  --cargo-home /build-volume/cargo-cache \
  --scratch /build-volume/scratch \
  --cargo /trusted-toolchain/bin/cargo \
  --rustc /trusted-toolchain/bin/rustc \
  --min-disk-gib APPROVED_DISK_GIB \
  --min-memory-gib APPROVED_MEMORY_GIB
```

The required positive integer budgets are admission thresholds chosen
by the operator, not estimated Rust build requirements. Available memory
is sampled from host MemAvailable and readable cgroup-v2 ancestor
headroom; unsupported accounting fails closed. The gate refuses ambient
Cargo configuration and Cargo credential files by existence, without
printing or reading their contents. The dependency probe uses a scrubbed
environment, a 30-second command timeout, and only `cargo tree --locked
--offline -p ttl-live-api -e normal,build,dev`. Use
`--scope workspace` only for a separately required full-workspace
resolution. The command may acquire Cargo cache locks on the provisioned
runner; it performs no dependency build. Error output is suppressed
rather than forwarding cache paths or credentials.

An exit status of zero means the sampled resource and source/graph
checks passed, **not** that dependencies will compile, that the cache
is authentic, or that deployment or a build is authorized. The runner
must still have actual OS-level network isolation (loopback only),
hard resource limits, controlled trusted cache/toolchain provenance, and
no provider credentials or production mounts before separately authorized
compilation. First run only the reviewed loopback proxy, synthetic gift,
and startup guard fixtures, with one Cargo job, debug information and
incremental output disabled, and fresh disposable startup-marker
directories. Do not run arbitrary workspace tests or examples with
provider/network side effects. Measure actual peak disk/RSS on that
runner; do not use the preflight as a quota or an automatic launcher.

Cycle 9 host observation: root still 96% used, about 21.60 GiB available;
the other local block filesystems observed had only approximately 393
and 531 MiB available. No suitable alternate target or new compiled
cache was established. Actual reviewed candidate tree verification
passed; the gate rejected the shared-device host layout before invoking
Cargo. No signer dependency build was performed and the production
pin and runtime remain unchanged.
