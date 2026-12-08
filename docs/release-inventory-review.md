# Manual image publication inventory review

No routine push publishes or deploys images. This process is for a separately
authorized owner-only publication, not an instruction to publish immediately.
All existing license, reachable-source privacy and no-cost review gates remain.

1. Select an exact reviewed main SHA with a successful push CI run and all four
   required jobs green in the same run attempt. Retrieve the three small
   nonexpired artifacts for that exact SHA and attempt (recorder, proxy pair,
   signer), extract their four `*-inventory.json` files into one directory.
2. Independently review complete advisory coverage, actual installed packages,
   verified runtime files, signer builder lock/executable equality, remaining
   vulnerabilities, native components and reachability. Complete coverage is
   not a security clearance. Record the exact reviewed bytes:

   ```sh
   python3 scripts/verify_release_evidence.py --require-native --require-signer-native --require-curl-policy --reviewed "$INVENTORY_DIR" --revision "$REVIEWED_SHA"
   ```

   This prints the length-framed, domain-separated SHA-256 of the four inventory
   files in recorder/egress/ingress/signer order, including their image IDs. It
   does not sign the files or establish their provenance. Obtain them from the
   exact trusted CI run, not an arbitrary local source. If the artifacts expire,
   the release fails closed; perform a new independently reviewed validation.
3. Only with separate explicit authorization, the existing manual workflow
   requires `security_reviewed: true` and the exact `reviewed_inventory_sha256`
   digest in addition to the previous review inputs. It re-downloads the exact
   successful run-attempt evidence and rejects a mismatching digest before build.
4. The hosted publication build independently inventories its actual immutable
   local image IDs. Complete advisory results, package lists, file hashes and
   signer lock/executable hashes must equal the reviewed evidence. New Python
   image inventories also bind the exact interpreter and selected loaded native
   extension file hashes; backported wheel changes may leave version banners
   identical. New inventory bundles must also bind selected actually mapped
   libc, libpython, libcrypto, libssl, SQLite and zlib files (and system zstd
   when mapped); mapped device/inode, regular type and bounded stable bytes
   are verified inside the isolated Linux image. A system zstd hash does not
   identify or fix the separately statically bundled curl-cffi zstd. These
   hashes do not establish the entire dynamic-library closure. New signer
   inventories additionally bind the locked registry archive hashes, extracted
   QuickJS-NG/AWS-LC version-header hashes and native version strings, and
   the exact license index plus every indexed notice hash in builder/runtime.
   These are selected source and notice observations, not complete native
   linkage or license clearance; the executable hash remains separate.
   Historical
   schema-1 inventories can still be inspected without `--require-native`,
   or without `--require-signer-native` for old signer bundles, but the current
   manual publication workflow requires both checks. It also requires
   `--require-curl-policy`: the exact transformed curl-cffi source hash,
   committed policy script and successful exact-version offline HTTP probe
   on the actual recorder image (v1: 20 checks; v2: 25; v3: 33).
   V3 additionally filters proxy and WebSocket raw header lists, rejects
   raw base-header overrides, and restores normal chunked transfer decoding
   and header visibility after caller options. It preserves unrelated raw
   headers. The native wheel still contains zstd; the policy disables content
   decoding in the shared high-level request setup and rejects nonidentity
   content and nonchunked transfer codings. Compression-only endpoints can
   fail; raw Curl/native calls and noncanonical installations are outside
   this mitigation. Loopback HTTP, redirect, async streaming, and refused
   WebSocket handshake tests do not prove HTTP/3 or real provider compatibility.
   The native symbol observation binds the bundled decoder to the imported
   curl-cffi extension; the optional fixed-native-zstd gate requires exact
   version 1.6.0, not merely a fixed system library or version banner.
   Neither gate is a security clearance. A changed wheel/source must be
   reviewed, not patched by fuzzy matching. Keep upstream notices and review
   redistribution separately.
   The expected
   OCI labels change local image IDs, so the comparison does not equate those
   IDs or prove all image layers reproducible. Any observed drift, even a newly
   fixed package or a changed advisory result, requires a new review. This can
   block publication on nonreproducible signer binary output or changing OS
   repositories; do not relax the gate to force publication.
5. Small publication evidence JSON and actual image IDs are retained before
   registry access. The publication script refuses any local tag whose ID differs
   from the verified evidence, rejects existing tags and unknown registry errors,
   and requires equal version/SHA tag manifest digests. A full manifest is
   printed only after all pushes succeed. Partial publication remains auditable.

The inventory does not independently retain CI image bytes, establish whole-
image identity, or authorize a deployment. Preserve actual reviewed registry
digests, complete native/host dependency evidence and independently verified
rollback prerequisites before a separate deployment decision. Existing exact
production revision and source-layer build-contract gates remain unchanged.

### CI coverage is an explicit gate

The canonical integration jobs now validate each recorder, proxy and signer
inventory with the strict verifier after uploading the evidence. A job cannot
pass solely because tests succeeded and a partial advisory report was
generated. Upload precedes validation so a coverage failure remains
inspectable. Transient OSV transport failures receive at most three attempts
within the existing global 75-second budget; only the designated transient
HTTP statuses are retried, not malformed responses, redirects or pagination.
Counts are advanced once per successfully validated batch. Exhausted retries
remain incomplete, never an advisory-free result. This does not change the
separate publication or owner-approval gates, establish immutable image bytes,
or repair any native dependency.

### Mandatory bundled zstd observation in new workflow evidence

Canonical CI and both manual publication evidence comparisons now explicitly
require the recorder's bundled zstd symbol observation
(--require-curl-native-zstd). Historical offline bundles can still be parsed
without this option. This closes a missing-field gap in the native/containment
gate: a mapped system library and curl version banner alone are insufficient.
Historical extension-owned 10507 is evidence of the unresolved native
dependency, not a patched version or security clearance. The canonical Linux
amd64 recorder recipe now builds a wheel from hash-pinned curl-cffi 0.17.0
source and curl-impersonate 2.4.2's static archive, with pinned build tools and
offline compilation. The upstream cross-platform dependency lock remains
unchanged; the build substitutes only the locally hashed curl-cffi wheel.
CI and both publication comparisons additionally require
`--require-fixed-native-zstd`: exact extension-owned 10600, the build
receipt bound to the imported extension, pinned input identities and the
retained native release notices. Native behavior and HTTP containment are
still tested independently. Unsupported target architectures fail closed
rather than silently reverting to the vulnerable wheel. This is not an
independent security, deployment or redistribution approval.

Installed Python distributions must have unique normalized names, including
when duplicate metadata advertises the same version. Duplicate distribution
metadata makes import/installation provenance ambiguous; do not collapse it
into one apparently checked identity. This check does not prove the loaded
module came from the exact reviewed wheel or establish native clearance.

The offline release gate now also validates supported public package identity
syntax, canonical unique normalized PyPI names, a single Debian release and
exact correspondence of Debian query identities to the observed binary
source rows. Advertised complete query counts cannot validate an extra
unobserved source, alternate distribution release or ambiguous duplicate.
Multiple versions of a legitimate registry crate remain supported. These
checks strengthen provenance consistency, not package authenticity or
advisory provider completeness.

A complete offline advisory summary must have exactly the four producer
fields (complete, checked, total, matches); error, continuation or other
unexpected fields are not complete evidence. Signer Cargo.lock and notice
index commitments must be actual hexadecimal SHA-256 strings, not numeric
values that happen to stringify to 64 digits. This preserves the existing
historical valid summary format and strengthens its fail-closed parser;
it does not establish advisory provider authenticity or signer distribution
approval.
