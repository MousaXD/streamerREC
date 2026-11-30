# Unified signer build and distribution audit

Status: local candidate at the `9ebc53d` baseline. This review does not clear
source or image redistribution, provision a runner, or authorize provider
traffic. No source was uploaded, no SDK was fetched, and no workflow was
dispatched. Do not push this history merely to obtain a free build.

## Build runner choices (checked 2026-12-01)

| Option | Capacity/cost | Decision |
| --- | --- | --- |
| Standard public GitHub-hosted `ubuntu-latest` | 4 CPUs, 16 GB RAM, 14 GB SSD; standard public repo execution is free | Preferred after source/history clearance; actual available disk and build feasibility remain unverified |
| Separate existing trusted workstation/VM | Depends on existing hardware; no GitHub runner charge for self-hosted, but hardware, electricity and VM charges are independent | Preferred before publication if already provisioned and explicitly authorized; never the recording host |
| GitLab hosted runners | Free quota/verification rules apply; open-source program has eligibility and approval requirements | No migration or source upload; not a guaranteed no-cost substitute |
| GitHub larger runners or new cloud VM | Metered, even for public repositories | Out of scope |

Official sources: [GitHub standard runner specifications](https://docs.github.com/en/actions/reference/runners/github-hosted-runners),
[Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions),
[Container registry billing](https://docs.github.com/en/billing/concepts/product-billing/github-packages),
[GitLab compute minutes](https://docs.gitlab.com/ci/pipelines/compute_minutes/),
[GitLab community program](https://docs.gitlab.com/subscriptions/community_programs/).
GitHub currently states that GHCR container image storage and bandwidth are
free; reconfirm before publishing. The standard runner's 14 GB disk is a
material constraint, especially with release and test build profiles and
Docker layers. It is not evidence that the build will fit. A separate build
runner should have at least 16 GiB RAM and a conservative 40 GiB free on the
build filesystem until measured requirements support a smaller budget. The
recording host is excluded. Do not remove other images or data to make room.

The read-only GitHub repository metadata query returned `PUBLIC` for
`MousaXD/streamerREC`. No registered self-hosted runner was identified by the
lead. Neither fact authorizes uploading a new source tree. CI jobs are limited
to public repository events and standard runner labels; the workflow does not
upload caches or artifacts. Registry/OS/Python dependency provisioning is
separate from network-disabled compilation and tests. No provider SDK, real
key, capture, recording, or production configuration is a CI input.

## Exact local Rust dependency evidence

The host has Cargo/Rust 1.97.1 and Python 3.12.3. `cargo-deny` and
`cargo-license` are not installed; no new tool was downloaded or compiled.
The following is a read-only dependency graph query, not a build:

```sh
set -o pipefail
(cd signer && cargo tree --locked --offline -p ttl-live-api \
  -e normal,build --target x86_64-unknown-linux-gnu --prefix none \
  --format '{p}|{l}') | python3 scripts/audit_signer_licenses.py
```

Observed results:

- Lockfile SHA-256 `82280e99c465c6767a750dd82ee3d6b53215ca623d921fb7ebd4d2798fdda944`, unchanged from import commit `46f1ff5`.
- 285 lockfile packages: 269 crates.io registry packages, all with SHA-256 checksums, and 16 local workspace packages.
- 191 distinct packages in the selected Linux x86_64 normal/build graph. No unrecognized license metadata expression in this scope. The script identifies `ttl-live-proto` as a modified AGPL license-file exception and explicitly reports `distribution_approved: false`.
- Full `cargo metadata --locked --offline --format-version 1 --filter-platform x86_64-unknown-linux-gnu` fails because `bindgen 0.72.1` is not cached. Full workspace, development dependencies and other platforms are not audited by the selected graph. No dependency fetch or compile was attempted on the host.

The inventory recognizes the exact metadata expressions observed, including
Unicode-3.0, CDLA-Permissive-2.0, dual-license expressions and AWS-LC's
compound expression. It rejects unknown sources, absent registry checksums,
unrecognized expressions and graph/lock inconsistencies. This is metadata
screening; it is neither an SPDX compliance decision nor a replacement for
reviewing actual license texts, files, notices, source offers and obligations.
The release reviewer must also examine OS packages, native code, build tooling,
Python dependencies and separately downloaded binaries such as FFmpeg and
yt-dlp. The already-local recorder candidate `candidate-a137a0e` reported
`certifi` MPL-2.0 and `pycountry` LGPL-2.1-only, with several other installed
packages lacking license-expression or classifier metadata; inspect their
license files and bundled dependencies. That runtime metadata check was not a
fresh locked-image audit. On 2026-12-01, Docker Hub tag metadata and direct registry index byte digests
confirmed the following pinned base images (no pull):

| Base | OCI index digest | Linux amd64 child manifest |
| --- | --- | --- |
| rust:1.97.1-bookworm | `sha256:0e2bcaef56d041a486784e54104a81aebe0da44bd03019bd70bc0401e42e4a97` | `sha256:408fe88047cef61a2087653b0c5255fa51c0f2d6d94ddedd7a2562a9b91a46f6` |
| debian:bookworm-slim | `sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e` | `sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f` |

The Dockerfile pins both OCI indexes. OS package repository state and actual
image contents still require verification before claiming reproducible builds.

## Source provenance and fixture privacy

`git ls-tree 46f1ff5 signer` reports tree
`9dd6dc23922bd186bb113f84f46866492d50ebbb`, matching the recorded import of
upstream revision `e7866d477bc169b63354e20fd22a6db24e64bb22`. The subsequent
monorepo signer changes are distinct from that exact snapshot. Provenance is
not a license grant. The pinned upstream root lacked a LICENSE file, but the manifest and README
explicitly declare workspace MIT apart from the schemas. The native crate
inherits that workspace license, contains the full MIT text and original
contributor copyright, and its README specifies including the workspace
license in distributed artifacts. The candidate copies that exact text to
`signer/LICENSE`; the protobuf crate retains its own modified AGPL license
with additional permissions and conditions. See `signer/THIRD_PARTY_NOTICES.md` and the schema license file.
The lead's read-only GitHub checks found null repository license metadata and
404 license endpoints for the source parent/fork. Independent review of actual
rights, notices and the intended use is mandatory.

The imported tree includes 64 paths under `signer/fixtures/` and two Gradle
wrapper JARs. Existing documentation identifies captured event payloads and
expected outputs that can retain participant handles or chat text; transport
redaction does not imply participant privacy clearance. A filename scan found
no tracked `webmssdk.js`, `.env`, `.key`, `.pem`, `.har` or `.pcap` paths, but
does not inspect binary data, source strings, or reachable history for secrets.
Do not print or circulate fixture content. The dedicated Docker context excludes
the fixture tree and SDK; publishing a Git branch would expose its reachable
history regardless of the Docker ignore rules. Review a separate sanitized
publication tree and its entire reachable history, retain required notices,
and obtain explicit authorization before any source upload. A deletion in a
later commit does not remove earlier bytes from history.

## Cross-service test and release gates

The Rust fixture test exports only synthetic normalized NDJSON from the actual
broker serializer when `SIGNER_CONTRACT_FIXTURES` is supplied. CI asserts the
file exists and uses a private runner directory; it is not uploaded. The
recorder contract test checks the actual six-field schema, comment count,
completed gift count, duplicate suppression, unknown metrics and empty frame
semantics. A loopback HTTP fixture uses the real recorder curl client with a
synthetic bearer key and verifies its request and acceptance of the serialized
frames. Python execution is inside a network namespace with only loopback;
there is no running production broker, guest bootstrap or external request.
The Python consumer was checked in an existing recorder image with separately
constructed equivalent synthetic bytes. Actual Rust generation, the hosted
network namespace, fresh image build and full cross-language execution remain
unverified. This does not establish live delivery or broker startup behavior.

Before any publication:

1. Obtain independent source/history and fixture privacy clearance and legal
   approval of the exact source, dependencies, license notices and intended
   redistribution. Do not publish the original unreviewed import history.
2. Complete the separate runner's resource, base-image provenance, dependency
   and offline fixture checks. Retain the exact candidate commit, lock hash,
   compiler versions, base digests and test evidence.
3. After source upload has been independently approved, require successful
   exact-SHA public `main` CI, including the structural history gate. No skipped source-review, Linux, Windows or signer job is
   sufficient. Review current billing and public standard runner use again.
4. Only then consider manual versioned GHCR publication with explicit license,
   privacy and no-cost attestations. Refuse existing version or SHA tags;
   record and deploy immutable digest references. A dispatch is not an
   authorization to deploy, enable collection or contact a provider.

The registry permission/first-package manifest lookup remains unverified. A
failed manifest lookup other than a definite absence must stop publication.
Sequential image publication can be partial if a registry request fails; use
the recorded digests to assess the exact outcome. Never retry by overwriting
existing tags. Production recording, consent, drain, backup continuity and
startup refusal gates remain independent of release success.
