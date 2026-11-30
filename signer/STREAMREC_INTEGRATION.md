# StreamRec signer integration (local candidate)

The exact upstream source snapshot is preserved in the local integration history, imported from
`https://github.com/MousaXD/tiktok-signer.git` at commit
`e7866d477bc169b63354e20fd22a6db24e64bb22`, tree
`9dd6dc23922bd186bb113f84f46866492d50ebbb`. The separate import commit records
both identifiers. This review branch contains the minimized Rust source subset, not the full import history. This directory is part of the monorepo, not a submodule.
Subsequent changes apply the source candidates preserved in the root
`docs/signer-proxy-cycle-6.patch` and `docs/signer-refusal-cycle-7.patch`, with
additional local changes for the dedicated image, TLS provider selection,
startup validation and restricted router testing. The historical review tree
for those two patches is not an attestation of this modified tree or binary.

## Source license evidence

The pinned workspace manifest and README explicitly declare MIT for the
workspace apart from the separately licensed protobuf schemas. The native
crate inherits that license and its README describes the workspace license
as included in artifact packages. `LICENSE` here is a byte-for-byte copy of
that crate's original MIT license and contributor copyright notice, not a
new grant or a blanket license for the schemas, dependencies or SDK. Retain
`THIRD_PARTY_NOTICES.md` and `crates/ttl-live-proto/LICENSE.upstream` alongside
it. Review the full dependency and distribution obligations separately.

The original nested `.github/workflows/` are retained in the local audit snapshot, not in this source-only branch. Do not execute the inherited live probes, examples,
or upstream `Dockerfile.live-api` in this integration; that Dockerfile fetches
the provider's SDK. The dedicated `Dockerfile` is the only image build target.
The local audit snapshot (not this review branch) retains two upstream Gradle wrapper JARs and upstream
event fixtures, some of which retain public participant handles and chat text
despite transport redaction. The dedicated build context excludes these, all
event fixtures, Java/Android tooling, local runtime assets and raw captures.
The upstream `crates/ttl-live-native/examples/live` is a shell script.
No tracked `webmssdk.js`, raw session capture, credential files, or native
compiled libraries were found in the pinned tree by the filename/tree audit.
This is not an exhaustive credential scan or a privacy/redistribution clearance.

## Build and offline CI

On a separate capable Linux CI runner with sufficient CPU, RAM and disk, use
Docker BuildKit and Rust 1.97.1 (the toolchain used for local dependency graph
inspection). The build uses the unchanged `Cargo.lock`; registry/OS dependency
fetches are permitted only in the fetch/install steps. No provider SDK or
provider request is required for compiling or testing this package.

From the monorepo root:

```sh
docker build --target builder -t streamrec-signer-builder:ci signer
docker run --rm --network none --entrypoint sh streamrec-signer-builder:ci -ec '
  export SIGNER_POLICY_FIXTURES=$(mktemp -d)
  cargo test --locked --offline -p ttl-live-api --lib --bin ttl-live-api --test api
'
docker build -t streamrec-signer:ci signer
docker run --rm --network none streamrec-signer:ci --help
```

Do not supply secrets or the provider bundle to CI. The test command uses a
fresh disposable startup policy fixture root and synthetic or loopback HTTP
tests; no provider route is available. The builder and runtime now use immutable OCI index digests. On 2026-12-01,
Docker Hub tag metadata and a read-only registry manifest retrieval confirmed
both digests and Linux amd64 child manifests by SHA-256 of the returned index
bytes. No image was pulled. The OS package repository state, selected image
architecture, dependency installation, binary compilation and resulting image
digests still require separate-runner verification. Base pins alone do not
make the complete build bit-reproducible.

The standalone executable enables reqwest's standard `rustls` crypto provider
feature, because the upstream selected-package production graph had no
provider enabled. TLS certificate verification remains enabled. The locked
offline Cargo feature graph now resolves AWS-LC for rustls; no lockfile change
was required. Compilation and the fixture tests remain unverified on this
host; the full workspace offline metadata query also lacks cached bindgen.
The builder provisions C/C++ tools, CMake, pkg-config and Clang/libclang for
native dependencies; package availability and compilation are CI gates.

## Runtime contract and remaining gates

The default image invocation only prints help. Explicit service start must
provide `/usr/local/bin/ttl-live-api --bundle /signer/webmssdk.js --bind
0.0.0.0:18081` with API keys, exact `TTL_EVENT_PROXY=egress:3128`, isolated
network, and a trusted private persistent `/signer-state` mount. The binary
requires a separately provisioned single-use startup permit before any
provider I/O, with no automated reset or restart; the state directory must
be writable by the mapped nonroot UID/GID 999. The operator verifies the SDK
checksum before startup; the image contains no SDK or key. The image has curl
for a local health check and defaults to UID/GID 999:999. Compose must supply
the read-only root filesystem and runtime restrictions.

The isolated HTTP router omits ticket issuance and direct relay endpoints.
The candidate implements a broker-wide single-operation admission gate and
terminal runtime block. Explicit provider refusal or ambiguous upstream failure
closes admission before recording a fixed private persistent marker; a normal
consumer cancellation after a validated first batch releases the slot. The
readiness endpoint becomes unavailable after a block, while liveness is
independent. The spent startup marker remains a backstop if runtime marker
persistence fails. No reset is provided. These source changes and standalone
policy tests do not prove full broker compilation or mount durability, and do
not authorize recovery/re-enrollment or expanded concurrency. The previous production
installation and recordings are unaffected. Do not start the candidate until
the locked build, offline fixtures, full transport/refusal tests, and provider
authorization are reviewed; do not publish source or images until rights and
privacy reviews are completed. See the root third-party notices and historical
signer architecture audit.
