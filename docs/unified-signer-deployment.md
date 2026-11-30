# Unified deployment candidate: optional local signer

This is a deployment plan and a source-level integration. It does not
authorize a deployment, an anonymous provider session, or a retry after
refusal. The signer image must pass the offline build, proxy, refusal and
protocol checks on an independently provisioned runner before it is
considered for production. See [signer architecture](signer-architecture.md).

## Recorder only (default)

The existing recorder, egress and ingress services are the default Compose
project. The signer profile is off unless explicitly requested. The
recorder has no health dependency on the signer; its normal recording and
playback paths do not need that service. An unavailable broker must not
interrupt recordings. Do not enable the signer collection setting simply
because a candidate image is available.

From the repository root, a read-only configuration check needs only the
Compose CLI:

```sh
./install.sh --check
```

For a **new, separately authorized** deployment, verify the host mapping
for container UID 999 and export it as `STREAMREC_HOST_UID`. This value is
not necessarily 999 on rootless Docker or a daemon using user namespaces.
Use the mapping of the intended daemon, established through approved local
inspection, not an assumed offset or the current login UID. The installer
requires Python 3 and the host ACL tools (`setfacl`, `getfacl`); staging also
requires Docker Compose, `df` and `awk`. It uses a local Unix socket only.
At least 20 GiB of free space is required on the asset and Docker storage
filesystems; this is a minimum staging check, not a recording-capacity
budget or permission to consume remaining storage. If the Docker storage
directory cannot be inspected by the operator, arrange authorized local
inspection or defer. No tool is automatically installed.

```sh
export STREAMREC_HOST_UID="$VERIFIED_HOST_UID"
./install.sh --prepare-recorder
```

This creates private `recordings` and `backup-control` directories only
when absent and grants the mapped UID the required read/write or
read/traverse ACL respectively. Existing directories are verified without
changing their ownership, contents or ACLs; unsafe existing permissions
are a blocker for separate operator review. Prepare the host worker
separately if needed.

Import the three reviewed images through a separately authorized offline
transfer. Record their full local image IDs and provenance privately.
Provide each full `sha256:` image ID (not a mutable tag or registry
manifest digest) in egress, recorder, ingress order:

```sh
./install.sh --install-recorder "$EGRESS_IMAGE_ID" "$RECORDER_IMAGE_ID" "$INGRESS_IMAGE_ID"
```

The command uses the IDs directly in the resolved Compose configuration,
stages only stopped containers and verifies each image, Compose config hash
and never-started state. It checks the internal bridge before using an
existing network and after staging. Repeating with the same reviewed
configuration verifies existing staged containers without recreation, and
can fill in missing services after a partial staging. A mismatch, unexpected
service or previously started container is a blocker. It never removes or
overwrites existing data, builds, pulls, starts containers, enables backup
or installs a host service.

Starting the staged base services is a separate authorized step. Review
their exact IDs and configuration first, then start only the existing
containers (do not use `up`, which can recreate containers):

```sh
export STREAMREC_EGRESS_IMAGE="$EGRESS_IMAGE_ID"
export STREAMREC_RECORDER_IMAGE="$RECORDER_IMAGE_ID"
export STREAMREC_INGRESS_IMAGE="$INGRESS_IMAGE_ID"
COMPOSE_PROFILES= docker compose --env-file /dev/null -p streamerrec \
  -f docker-compose.yml start egress streamrec ingress
```

For an existing installation, use the [recorder upgrade runbook](deployment-runbook.md)
instead. Do not use the fresh installation path as a replacement procedure.

## Prepare signer assets only with explicit opt-in

Build and test the signer image from the in-repository `signer/` source on
the dedicated runner. Do not build Rust or pull dependency images on the
recording host. Transfer only the approved image and record its immutable
local image ID. A registry manifest digest and local image ID can differ;
record and review both when importing a GHCR release. The staging command
requires the actual local ID and sets `STREAMREC_SIGNER_IMAGE` to that ID
for Compose. The development defaults in Compose are not a reviewed
image selection, and the installer never uses them for staging.

The optional service uses the recorder's existing internal
`streamerrec_isolated` bridge and alias `local-signer:18081`. It has no
published ports, no direct outbound network, no recording or backup
mount, a read-only root filesystem, fixed resource limits and no restart
policy. It uses the same constrained egress authority and anonymous-only
configuration as the reviewed broker. The Docker health probe is a local
readiness check; it is not evidence of provider acceptance.
Once the broker records a durable runtime admission block, its readiness
endpoint reports unavailable; preserve the block even if startup evidence
is missing.

Reuse the existing private files where present:

| Host file | Purpose |
| --- | --- |
| `.local-signer/broker.key` | Broker authentication key, read-only bind |
| `backup-control/local-signer.key` | Identical recorder-side key, not mounted in the broker |
| `.local-signer/webmssdk.js` | Previously verified SDK, read-only bind |
| `.local-signer/state/` | Dedicated persistent private startup admission directory, read/write bind |

For a first-time installation, provision the SDK from an already authorized
offline copy whose SHA-256 is
`dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac`.
Do not fetch it during recorder installation, copy it into Git or include it
in a build context. Explicitly prepare the signer files, using the verified
mapped UID from the recorder preparation and an authorized local SDK copy:

```sh
./install.sh --prepare-signer "$OFFLINE_SDK_PATH"
```

The helper verifies the SDK bytes before creating files, creates the
private directory only if absent, and generates a cryptographically
random 32-byte key only if **both** key paths are absent. Both files are
created exclusively with owner-private permissions and a narrow mapped
UID read ACL. The SDK is copied with exclusive creation as well. Existing
matching files and ACLs are verified without replacement. An interrupted
key pair, inconsistent SDK or mismatched permissions is a blocker for
operator review; the helper deliberately preserves partial evidence.
No keys are printed or put in shell arguments. Never use a commercial
API key or supply a TikTok cookie/session.

Startup admission is an independent prerequisite. Only after the operator
has verified that there has been no prior refusal or uncertain attempt and
explicitly authorized the **first** broker startup may they enroll:

```sh
./install.sh --enroll-first-signer --confirm-first-attempt
```

This separate action exclusively creates `.local-signer/state/` as a
persistent directory (mode 0700, owned and writable by the host-mapped
signer UID 999) and a private `startup-permit` with exactly
`streamrec-isolated-startup-v1` followed by a single newline. Existing
state, including a partial directory, is never re-enrolled. Existing
legacy or unified signer containers also block first enrollment. If
there is prior signer history with no durable admission state, the
installer cannot establish safe admission and must defer. Never issue a permit for
an existing spent or uncertain admission state. Do not move, remove,
truncate, replace or roll back `startup-attempted`, `runtime-blocked` or their containing
directory to make a check pass. The first attempt consumes admission even
if startup fails or exits cleanly. There is no reset or retry command.

On rootless Docker, host UID 999 may not be container UID 999. Verify the
actual mapping and file permissions through authorized local inspection.
The host-side check needs read access to the private assets and state;
the Rust guard requires the container's state directory to be private.
If the authorized operator cannot inspect state without changing the
directory's permissions, defer the check or arrange an approved privileged
host inspection using the same intended local Docker socket and mapped
UID. The enrollment command needs the mapped owner or authorized host
privilege to create state owned by that UID. It does not invoke sudo,
modify existing ownership or widen the state directory's mode. Do not
run against a different Docker daemon merely to get permission.

## Legacy migration and explicit staging

The separate `compose.signer.yml` project and its legacy installer remain
unchanged. Do not run the legacy installer as part of the unified upgrade:
it builds and downloads assets. An existing legacy signer must be stopped
through a separately authorized operation before migration; never stop the
recorder to migrate the signer. The two projects intentionally share the
fixed Docker container name `streamrec-local-signer`, so even a stopped
legacy container reserves that name. Preserve its image, assets and
container for rollback. If authorized, rename the stopped legacy container
to a distinct rollback name without starting it. Do not remove it, start
both brokers, or restart the legacy project to overcome a refusal.

Check staging prerequisites without modifying assets or containers:

```sh
./install.sh --check-signer "$SIGNER_IMAGE_ID"
```

This checks resolved Compose configuration, the existing internal bridge,
active legacy containers (including a renamed one with its original
Compose labels), fixed-name ownership, local image ID, key pair, SDK
checksum, absence of any runtime block marker and unspent permit. If a unified signer container already exists,
it also verifies its never-started state, image ID and Compose config hash.
It refuses missing/insecure assets, a
non-internal network, occupied or active signer, and missing or spent
admission. The host-side check verifies the specified UID's ACLs and
admission ownership, but cannot independently establish the daemon's
actual UID mapping, build provenance or ongoing topology after the check.

Only after separate authorization of the exact reviewed image and migration
conditions, stage the signer without starting it:

```sh
./install.sh --upgrade-signer "$SIGNER_IMAGE_ID"
```

Supply the actual full local image ID. This creates only a missing
unified signer container from the preloaded image and verifies the staged
image, state and configuration. A repeated staging request with the same
never-started container is read-only; a mismatched existing container is
preserved and blocks staging. It does not
recreate the recorder, egress or ingress, contact the provider, start
anything or rearm admission. If it fails, review the result; never start a
container with an unverified image or state.

After separate, explicit authorization for provider I/O, recheck the
conditions immediately before a manual startup. Coordinate with other
operators: the fixed name prevents new conflicting containers, but Docker
cannot prevent someone manually starting a previously renamed legacy
container. No other operator should start or retag anything between the
check and startup. Start only the staged signer, never the full profile:

```sh
./install.sh --check-signer "$SIGNER_IMAGE_ID"
export STREAMREC_SIGNER_IMAGE="$SIGNER_IMAGE_ID"
COMPOSE_PROFILES= docker compose --env-file /dev/null -p streamerrec \
  -f docker-compose.yml --profile signer start local-signer
```

This is a future operator action, not an acceptance-test command. A provider
refusal, unknown outcome, or failed startup must stop further attempts.
Do not use `docker compose up` for the full signer profile, because it
could recreate other services and start the broker. Do not enable
automatic restart, add a direct network, or increase limits to address
unavailable engagement. Keep the recorder's engagement collection opt-in;
existing recordings and their measured intervals remain independent.

An authorized stop of the unified signer uses only its service target:

```sh
COMPOSE_PROFILES= docker compose --env-file /dev/null -p streamerrec \
  -f docker-compose.yml --profile signer stop local-signer
```

Stopping does not reset the admission marker. Preserve all private assets,
state and rollback evidence; a later rollback or another startup is a
separate review and must not be used as a fresh identity attempt. No
deployment, provider request, image build or live migration was performed
by the source-level deployment tests.

## Real create-only staging rehearsal

The separate, opt-in `tests/rehearse_compose_staging.py` rehearsal exercises
the actual local Docker daemon and Compose implementation. It copies the
installer and asset helper to a private disposable directory, substitutes a
unique project and fixed container names, and uses synthetic SDK bytes and
private fixture keys. It retains the image selection, mount definitions and
staging/identity checks. The fixture removes published ports and outbound
networks, disables restart, and replaces every entrypoint with
`/bin/false`. No container is ever started. The signer uses an already
installed local image as a stand-in; this is not a broker runtime test.

Only run this explicit rehearsal on an authorized local Unix Docker socket
with pre-existing images, after verifying resource headroom. It requires a
20 GiB storage reserve plus 256 MiB margin and at least 1.5 GiB available RAM
before every staging operation. It refuses images declaring anonymous
volumes. No registry lookup, pull, build, provider request or production
installer invocation is needed. It checks that the random project has no
pre-existing resources and removes only its verified never-started
containers and empty internal network by full IDs. It never uses
`compose down`, forced removal or pruning.

Use the actual full local image IDs in these variables:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/rehearse_compose_staging.py \
  --confirm-create-only \
  --egress "$EGRESS_IMAGE_ID" --recorder "$RECORDER_IMAGE_ID" \
  --ingress "$INGRESS_IMAGE_ID" --signer-stand-in "$INGRESS_IMAGE_ID"
```

### Recorded result

The create-only rehearsal passed on rootless Docker Compose v5.3.1 at source baseline `1749662`. A partial installation was completed without recreating egress; repeat staging preserved all four container IDs and configuration hashes; an alternate signer image ID was refused without replacement. The rehearsal used an existing local ingress image as an inert signer stand-in. All containers remained `created`, and exact-ID cleanup removed only four fixture containers and their empty internal network. No image was deleted. Disk reserve and RAM checks passed. Complete local fixture IDs and operational evidence are retained in the private integration audit history.

This closes the create-only identity and no-recreation check on that Compose version. It does not verify a compiled signer image, mapped container UID access, readiness after startup, provider interaction, production topology or migration authorization.

## Hosted CI: canonical signer fail-closed startup

After the hosted Linux job builds the canonical signer runtime image,
exercise its actual image ID (no pulls or builds in the smoke script):

```sh
image_id="$(docker image inspect --format '{{.Id}}' streamrec-signer:ci)"
bash scripts/check_signer_runtime.sh "$image_id"
```

The script verifies the image's nonroot user and canonical binary
entrypoint, and checks effective nonroot identity, zero capabilities,
no-new-privileges and read-only root mount in a network-none container.
It requires exit status 1 and the exact Rust errors for absent proxy,
absent API keys and absent startup admission. For the third case, it
uses a public non-secret sentinel and inert nonempty JavaScript bytes
solely to reach the actual startup guard; no provider SDK or credentials
are supplied. The private writable fixture state directory has no permit
and must remain empty after the failed invocation. The script requires
a rootful local Docker daemon and passwordless sudo on the hosted runner
to provision fixture ownership as UID/GID 999.

The Rust binary checks the proxy and API keys, binds loopback, reads the
bundle and constructs its HTTP client before calling
`RuntimeGate::start`. The required error is
`Isolated broker startup admission blocked`, before session loading or
guest bootstrap. The synthetic SDK is never executed. This is a
negative startup test, not an authorized broker start, valid-permit
exercise, provider test or production UID mapping check.

The hosted runtime test must execute successfully before claiming this
gate has passed; source review and shell syntax checks alone do not
establish runtime behavior.
