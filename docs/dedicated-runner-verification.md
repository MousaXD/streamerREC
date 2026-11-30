# Dedicated offline build verification

Do not run on the recording host, dispatch hosted CI, or upload the local
source to obtain compute. This procedure is for an already provisioned,
explicitly trusted Linux x86-64 runner after source-transfer authorization.
It requires at least **16 GiB available** RAM (including the runner's cgroup
limits), four CPUs and **40 GiB free** on both the scratch and Docker data
filesystems. A nominal 16 GB public Actions runner with a 14 GB disk does not
meet this gate. No actual capacity or successful Rust build has been measured.

## Independently approved inputs

Use a fresh dedicated local Docker daemon with no containers, volumes or
custom networks. Do not point a remote Docker context at production. Use the
minimized source-review branch, including the runner script, at the exact
reviewed commit and with the reviewed public baseline in its local history.
No ignored files, runtime directories, credentials, SDK, recordings or other
extra files may be present in that checkout. The script checks Git history
and actual source bytes, then mounts a separate verified source snapshot.

The offline path needs three separately prepared, credential-free **local**
dependency images, and their three upstream base references from the current
Dockerfiles already present in the local daemon. The operator must verify
the images and their preparation records before accepting their IDs:

- `builder`: the canonical signer builder stage's pinned Rust base,
  compiler/CMake/pkg-config/Clang dependencies, rustfmt and locked Cargo
  cache at `/usr/local/cargo`, toolchain at `/usr/local/rustup`. The cache
  must support both the broker and discovery library test graphs offline.
- `runtime`: the canonical signer runtime base plus the listed CA roots and
  curl. No provider bundle, key, state or broker startup is needed.
- `recorder`: the canonical recorder base with the exact locked Python
  dependencies, FFmpeg, curl and the checksum-verified yt-dlp executable.
  A reviewed recorder image prepared by the canonical Dockerfile is also
  suitable; its application files are not used by the source-mounted tests.

Prepare those inputs on the dedicated runner only after dependency-download
authorization, using the committed Dockerfiles and their pinned digests.
For a canonical build of the builder/recorder inputs, `docker build --target
builder -t local-review/signer-builder signer` and `docker build -t
local-review/recorder .` use public dependency registries and OS package
repositories; the signer compile itself has `--network=none`. These commands
are not part of the offline verification and must not be run on production.
For the runtime input, prepare the pinned Debian runtime stage through its
CA/curl installation, before copying the compiled broker. Keep the exact
recipe, repository snapshot, compiler/package metadata and the local image
IDs. A dependency image can be supplied by an approved offline transfer;
do not pass a private registry token or SDK to the runner. The script checks
local base digest metadata and rootfs layer ancestry, but cannot prove how
an arbitrary preloaded image was made or that its filesystem contains no
secrets. The trusted operator's input review is an independent requirement.

Place a small JSON manifest **outside the checkout**, with the full reviewed
revision, SHA-256 values of the four named files and the three immutable
local image IDs. The following illustrates the shape; replace every
placeholder with independently verified values:

```json
{
  "revision": "FULL_REVIEWED_COMMIT_SHA",
  "signer_lock_sha256": "SHA256_OF_signer/Cargo.lock",
  "recorder_lock_sha256": "SHA256_OF_requirements.lock",
  "signer_recipe_sha256": "SHA256_OF_signer/Dockerfile",
  "recorder_recipe_sha256": "SHA256_OF_Dockerfile",
  "images": {
    "builder": "sha256:FULL_LOCAL_IMAGE_ID",
    "runtime": "sha256:FULL_LOCAL_IMAGE_ID",
    "recorder": "sha256:FULL_LOCAL_IMAGE_ID"
  }
}
```

The source revision and file hashes are obtained with `git rev-parse HEAD`
and `sha256sum signer/Cargo.lock requirements.lock signer/Dockerfile
Dockerfile`. The image IDs are obtained from `docker image inspect --format
'{{.Id}}' <reviewed-local-tag>`. The script derives the upstream pinned
references from the verified recipes; a missing digest or missing local base
evidence is a blocker, never a reason to pull from a registry.

Obtain the SHA-256 fingerprint of `/etc/machine-id` on the intended runner
and the protected recording host through the operator's approved console or
existing asset record (`sha256sum /etc/machine-id`), without disclosing the
raw machine ID. They must be different. A fingerprint does not independently
prove a VM's provenance; do not supply fabricated values or a fingerprint
from the same protected machine. The daemon must be local and dedicated.

## Single command

After the independent preparations above, on the dedicated runner from a
clean checkout, run this one command (substitute the actual values):

```sh
python3 -B scripts/verify_dedicated_runner.py \
  --source /absolute/path/to/review-checkout \
  --revision FULL_REVIEWED_COMMIT_SHA \
  --scratch /absolute/path/to/dedicated-build-storage \
  --inputs /absolute/path/to/reviewed-inputs.json \
  --runner-id APPROVED_RUNNER_MACHINE_ID_SHA256 \
  --protected-host-id RECORDING_HOST_MACHINE_ID_SHA256 \
  --confirm-dedicated-runner
```

Add `--preflight-only` for read-only source/host/daemon/image inspection and
a private JSON report without compiling or running containers. The full
command allocates a new private report directory. It uses a fresh Docker
config, a local Unix socket, explicit image IDs, `--pull never`, no inherited
credential/proxy environment, no provider SDK, `--network none`, no added
capabilities, no health checks, resource limits (4 CPU, 12 GiB memory, no
extra swap, 512 PIDs), and read-only source mounts. No container is connected
to the Docker socket. Only the private work area is writable during Rust
compilation; the builder root is writable to permit Cargo cache locks.
Runtime and recorder roots are read-only. Loopback is available to fixtures.
These are CPU/memory/PID limits, not disk quotas; provision a separate
storage quota externally and monitor capacity during the build. The command
checks a further 8 GiB reserve before the runtime and Python tests.

The script compiles the actual locked release binary, runs formatting and
the broker's locked unit/API and discovery refusal fixtures, checks the
selected dependency license metadata, then checks the runtime binary's help
under UID/GID 999 without starting it. Actual Rust-generated synthetic
NDJSON is required before running the recorder's real loopback curl client
and accumulator contract tests. The recorder's installed package versions
are compared to the committed lock and its full offline regression suite
runs afterward. The tests do not prove live gift delivery or provider
authorization. The script never runs the service, generates a startup
permit, contacts the provider, publishes or deploys anything.

Inspect `report.json`, `rust.log`, `runtime.log`, `recorder.log`, and
`licenses.json` in the reported directory. It records the verified source
tree, lock/recipe hashes, original base references and local image IDs,
layer ancestry evidence, binary/fixture hashes and stage outcomes. The
binary and target output are retained for review; no unrelated files/images
are removed. The report explicitly says `canonical_image_built: false`:
this is a real source compile and test against preloaded dependencies, not
a fresh final Dockerfile image, a bit-for-bit reproducibility claim, or a
distribution attestation. A later separately authorized canonical image
build with the reviewed recipes and exact digest refs must record its own
image IDs and repeat the relevant tests. Publication remains independently
gated by the release audit and exact-SHA CI.
