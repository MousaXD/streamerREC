# Encrypted upload evidence boundary

The current mounted quick checks cannot establish whether a ciphertext object
set reached Google Drive. Neither receipt hashes, FUSE writes, mount health,
queue emptiness nor elapsed time establish that. This tool does not change
backup eligibility, automatic cleanup or explicit operator removal consent.

`scripts/check_encrypted_upload_evidence.py` is an **offline comparator** for
future independent evidence, not an uploader, authentication mechanism or
integrity/durability attestation. It reads three explicitly supplied local JSON
files (each at most 2 MiB), and never reads media or contacts Drive. Keep all
real inputs private and out of Git. Do not use current production data for
fixtures. The current mount cannot produce a reliable manifest; no operational
integration or new credential/infrastructure requirement is introduced.

## Evidence contract (schema 1)

* Receipt: the exact existing receipt JSON snapshot (including `media`, `md5`,
  `bytes`, `metadata`, `metadata_md5`, `metadata_bytes`). The manifest binds
  the SHA-256 of its exact bytes; these plaintext MD5s are **not** ciphertext
  checksums.
* Manifest: trusted uploader/encryption-side evidence must supply `schema: 1`,
  `receipt_sha256`, `complete_object_set: true`, `completed_at` (integer Unix
  seconds), `root_id`, and `objects` (at most 1024). Every object declares its
  `role` (`media`, `metadata`, `ancillary`, or `folder`) plus the exact expected
  Drive fields below. The producer must establish the actual plaintext-to-
  ciphertext mapping and complete dependency closure; this cannot be inferred
  by StreamRec from the mounted plaintext path. Include required directory
  records, shortened-name metadata, vault metadata and folder ancestry as
  applicable to the actual vault format. The tool verifies ancestry of the
  declared set, not completeness of the underlying vault.
* Independent observation: `schema: 1`, `manifest_sha256` (exact manifest file
  bytes), `observed_at` (integer Unix seconds), and `files`, containing the
  metadata of each exact declared object from a separately authenticated
  collector. Each file/folder needs `id`, `name`, `parents` (explicit list),
  `mimeType`, `trashed: false`. Each binary object additionally needs `size`
  (Drive decimal string), `headRevisionId`, and lowercase `sha256Checksum`.
  A missing checksum/revision, native document, shortcut, changed parent,
  duplicate object, stale observation or missing declared object fails closed.
  Folders must be actual Drive folders. No content download is necessary to
  request these metadata fields, when the provider exposes them. Folder/ancestor
  observations are not an atomic multi-object transaction.

The owner must obtain the manifest and observation digests through independently
trusted channels; computing both digests from untrusted files does not authenticate
them. Producer authenticity, timestamp trust, completeness, vault recoverability,
provider retention and later mutation are outside this comparator. See the
[Drive files resource](https://developers.google.com/workspace/drive/api/reference/rest/v3/files)
and [Cryptomator vault cryptography](https://docs.cryptomator.org/security/vault/).

Only against separately authorized **synthetic** evidence or privately prepared
evidence from a future reviewed integration:

```sh
python3 scripts/check_encrypted_upload_evidence.py \
  --receipt receipt.json --manifest manifest.json --observation observation.json \
  --manifest-digest "$TRUSTED_MANIFEST_SHA256" \
  --observation-digest "$TRUSTED_OBSERVATION_SHA256"
```

Default freshness window: 300 seconds, configurable within 1–3600. Success
means `comparison: matched_supplied_evidence`; otherwise exit 2 and
`comparison: unknown`. Both outcomes always say `cloud_durability: unknown`
and `deletion_authorized: false`. Output contains no paths or object identities.
Never use this tool as a deletion or deployment gate bypass. Real encrypted
completion verification remains blocked until a trusted mapping/collector
exists and is independently reviewed in an authorized nonproduction setting.

## Optional authenticated statements

For a future authorized integration, the verifier may instead authenticate two
independent Ed25519 producer statements using a trusted OpenSSL 3 executable.
This requires **two distinct** pinned public keys (44-byte RFC 8410 DER SPKI),
each key's SHA-256 fingerprint obtained from a separately trusted channel, and
64-byte raw detached signatures. No private key is read by this verifier.
Do not use self-supplied fingerprints as trust anchors. The owner must verify
the role assignment and maintain private signing-key custody outside StreamRec.

The verifier must issue a fresh unpredictable 32-byte challenge, privately bind
it to the intended receipt/review session, and consume it once. The offline
tool checks challenge binding but does not generate or store challenges, track
replay across invocations, or attest that the external verifier is trustworthy.
Both producers sign exactly these bytes (no trailing newline):

* ASCII `StreamRec encrypted upload evidence v1` followed by one NUL byte;
* ASCII `manifest` or `observation` respectively, followed by one NUL byte;
* 32 raw challenge bytes;
* 32 raw SHA-256 bytes of that producer's exact JSON file.

The manifest binds the receipt bytes, the observation binds the exact manifest
bytes, and the two signatures bind both statements to the same challenge.
The same freshness, object closure and content checks remain mandatory. Supply
all signed-mode options together, without the digest-only options:

```sh
python3 scripts/check_encrypted_upload_evidence.py \
  --receipt receipt.json --manifest manifest.json --observation observation.json \
  --challenge "$VERIFIER_CHALLENGE_HEX" \
  --manifest-key uploader.der --manifest-fingerprint "$PINNED_UPLOADER_SHA256" \
  --manifest-signature uploader.sig \
  --observation-key collector.der --observation-fingerprint "$PINNED_COLLECTOR_SHA256" \
  --observation-signature collector.sig
```

Use only a trusted local PATH/OpenSSL configuration and private evidence
directories. Success is `matched_authenticated_statements`: authenticity and
agreement under the pinned keys, not proof of producer honesty, actual Drive
state, complete encrypted mapping, atomic observation or durability. Invalid
signatures, wrong key/challenge/role, stale evidence, missing OpenSSL or partial
signed-mode options fail closed. Even a valid signature pair never authorizes
deletion; no API, worker or backup eligibility behavior is changed. The existing
digest-only mode remains available for backwards-compatible offline comparison.

## One-time verifier ledger (optional, separate from StreamRec state)

`python3 -m scripts.upload_evidence_session` adds an offline verifier-owned
SQLite ledger. The owner provisions a **private local directory** (POSIX mode
0700, owned by the verifier; on Windows enforce equivalent private ACLs).
Do not put it on the mounted vault, a rollbackable shared store, or inside the
production state directory. The ledger rejects foreign database formats, is
limited to 1024 sessions, and never prunes or resets consumed challenges.

Issue a challenge bound to exact receipt bytes and two independently obtained
producer fingerprints. Send only the resulting challenge and required evidence
context to the approved producers via their separately authenticated channels.

```sh
python3 -m scripts.upload_evidence_session issue \
  --ledger "$PRIVATE_LEDGER" --receipt receipt.json \
  --manifest-fingerprint "$PINNED_UPLOADER_SHA256" \
  --observation-fingerprint "$PINNED_COLLECTOR_SHA256" --ttl 300
```

After they return signed statements using the framing above, verify once:

```sh
python3 -m scripts.upload_evidence_session verify \
  --ledger "$PRIVATE_LEDGER" --receipt receipt.json \
  --challenge "$VERIFIER_CHALLENGE_HEX" \
  --manifest manifest.json --observation observation.json \
  --manifest-key uploader.der --manifest-signature uploader.sig \
  --observation-key collector.der --observation-signature collector.sig
```

The transaction consumes the challenge **before** checking signatures. A failed
attempt, process crash or timeout must not allow replay; issue a new challenge
for another attempt. The observation must be no earlier than issuance and the
verification must complete within the expiry window. The verifier reads pins
from the ledger, not from the submitted statements. No automated cleanup is
performed; a full ledger requires explicit private operator retirement and a
new ledger, never rollback or reuse of old challenges. Protect the ledger and
trusted clock against modification, rollback, copying and unauthorized access;
the tool cannot provide hardware-backed anti-rollback protection or trust an
untrusted host. No signing keys, provider credentials, media reads, network
requests or runtime integration. A successful session still reports unknown
cloud durability and does not authorize deletion.

## Optional scoped mapping and collector statements (schema 2)

For an independently reviewed future producer/collector integration, the
verifier can additionally bind an exact context file at challenge issuance.
Use the existing `issue` and `verify` commands with `--scope scope.json` on
both. The scope must come from the verifier's trusted private review process,
not either producer or a mounted folder. It contains exactly:

* `schema: 1`, `provider: "google_drive_v3"`, `namespace_id`, `root_id`,
  `collector_principal` (opaque, independently reviewed identifiers for the
  expected storage context, folder and approved collector identity);
* `mapping_profile_sha256` (digest of the separately reviewed encryption-side
  mapping contract/version), `receipt_sha256` (exact receipt bytes);
* `plaintext_sha256` with exactly `media` and `metadata`, each a separately
  trusted SHA-256 of the intended plaintext. Existing receipt MD5 values,
  local mount visibility and producer self-assertions are not substitutes.

Schema 2 signed statements retain all schema 1 object/ancestry/checksum checks
and additionally include `scope_sha256` (exact scope bytes) and `namespace_id`
on both sides. The manifest includes `mapping_profile_sha256` and `mapping`,
exactly two rows with `role`, `plaintext_sha256`, `plaintext_bytes`, and
`object_ids`. The declared plaintext SHA-256 must match the verifier scope,
size must match the receipt, and each object ID must belong exactly to that
role's complete declared ciphertext object set, with no duplicates or swaps.
The collector statement includes the expected `collector_principal`,
`collection_method: "drive_v3_files_get"`, `started_at`, and every file/folder
row additionally carries `requested_id`, `http_status: 200`, and its individual
`observed_at`. The requested ID must equal the observed ID; timestamps must
fall within the collection window, after challenge issuance and declared upload
completion. No pagination completeness or atomic multi-object snapshot is
inferred from this per-object observation contract.

The ledger stores a domain-separated tagged commitment to receipt and scope
digests using the existing private TEXT column; no ledger migration. Legacy
sessions still require schema 1 and no scope. A scoped session requires the
identical scope bytes and schema 2 on both signed statements; there is no
fallback. Older verifier versions reject tagged commitments (and may consume
the challenge), so use the matching tool version. Both producers continue to
sign the exact existing role/challenge/digest framing. The scope is bound by
both signatures and the verifier's independently stored commitment.

Success is `matched_scoped_authenticated_statements`, still accompanied by
`cloud_durability: unknown` and `deletion_authorized: false`. This is a stricter
offline statement contract, not a Drive connector, vault mapper, or proof
of provider authentication: the verifier must separately establish actual
plaintext/ciphertext mapping, account/namespace identity, reviewed profile,
collector authentication, key custody, and completeness of ancillary vault
objects. No real provider requests, media reads, credentials, signing keys,
or automatic deletion path are introduced. Never fabricate a scope from
untrusted evidence or use the old unscoped mode as a scoped-session fallback.

## Collector adapter boundary (no provider implementation)

`scripts.collect_upload_observation.collect` prepares an unsigned schema-2
observation from a separately reviewed adapter. Its scope digest, challenge,
uploader pin and issue/expiry window must arrive from the trusted verifier,
not from the uploader. It authenticates the exact uploader manifest, verifies
the complete declared ancestry and mapping against the verifier's scope, and
only then calls the adapter. The adapter must obtain the expected provider,
namespace and collector principal from an actual independently authenticated
context. The interface accepts no endpoint URL or credential. It requests only
the fixed metadata fields of declared IDs in parent-first order, checks the
identity and exact requested ID on each response, refuses redirects/non-200
responses, checks each object's expected metadata, and rechecks identity at
the end. Calls receive a maximum five-second timeout within the monotonic and
wall-clock session window; a trusted adapter must enforce timeouts and metadata
only access itself. A malicious or kernel-blocked adapter cannot be made safe
by this interface. No partial observation is returned on failure. Independent
collector signing and the existing verifier session consumption are still
required. The synthetic adapter exercises this boundary, but is not a provider
authentication implementation or a remote durability attestation. No real
provider requests or content reads are introduced; never deploy a mock adapter
as a trust source or grant it live credentials without separate owner review.

### Authenticated collector exchange

`collect_authenticated` adds a separate, pinned Ed25519 collector response
boundary to the existing scoped collection. It accepts an injected byte
exchange, not a URL, credentials, or a signing key. Each request is bounded
canonical JSON with a fresh random nonce, challenge, scope digest, method and
the exact object ID/field list when applicable. The response is a 64-byte
signature followed by at most 64 KiB of raw JSON. The signed message is the
ASCII domain `StreamRec independent collector response v1` plus NUL, then
the raw 32-byte SHA-256 request digest and raw 32-byte SHA-256 response digest.
The verifier checks the signature before parsing, rejects duplicate keys,
and rejects replay across requests, altered frames, oversize frames and
identical uploader/collector key pins. The exchange must enforce its own
response size and timeout limits before allocating a frame; the verifier
also checks elapsed time and the returned frame's size. A kernel-blocked
transport is not interruptible by this interface alone.

The signing service must itself independently authenticate the provider,
enforce verifier-authorized scope and bind each statement to that context.
The synthetic exchange exercises the cryptographic boundary only. The
resulting observation still needs the independent final collector signature
and single-use ledger consumption. There is no unsigned fallback in this
entry point and no claim of cloud completion or deletion authorization.

### Local collector IPC and repeated observations

The authenticated entry point now performs two complete parent-first metadata
sweeps, with identity checks before, between and after them. A 404, incomplete
set, changed revision/checksum or changed identity aborts the whole collection;
delayed visibility requires a fresh successful collection, never a partial
receipt. Fresh nonces authenticate each response in both sweeps. The final
schema-2 observation retains the last sweep's timestamps and metadata, not a
persisted transcript of both sweeps. Neither sweep is an atomic snapshot.

For a separately managed Linux collector, `UnixCollectorExchange` is an
explicit absolute Unix socket path and expected UID; no default socket or
service is installed. It checks the socket owner and kernel peer UID, then
sends a network-byte-order four-byte length followed by the request bytes.
The response uses a four-byte length followed by the existing signed frame.
It bounds frame allocation, connection/send/read duration and rejects
truncation; the independent pinned signature remains mandatory. The peer
must independently authorize the challenge/scope and authenticate its actual
provider context. The local synthetic process fixture demonstrates IPC and
key-based statement verification, not isolation of real key custody or real
provider authentication. No provider endpoint, OAuth client or credentials
are shipped; durability and deletion authorization remain unknown/false.

### Scoped producer authorization

`ScopedCollectorAuthority` is an injectable server-side exchange, not an
installed service. It independently verifies the receipt, pinned uploader
signature, verifier-supplied scope digest and declared ancestry before any
provider request. It accepts only the exact two parent-first sweeps and three
identity checks, with a fixed field list, bounded unique nonces and a shared
deadline. Before the first provider call it requires an injected atomic,
durable one-shot challenge claim bound to the scope, manifest and time window.
An admitted failure burns the in-memory session; there is no resume. Only
validated, normalized metadata is signed by the independent callback via a
domain-separated message digest. A failed claim, foreign object, identity
mismatch, non-200/redirect, deadline or malformed signature cannot produce a
successful statement. The fixture uses SQLite and a separate OpenSSL signing
process; recreating the authority cannot reuse a claimed challenge in that
fixture. SQLite alone is not rollback-resistant: the real claim implementation
must be backed by an independently protected monotonic authority. Provider
authentication, actual signing-key custody, independent mapping completeness,
trusted clock and nonrollbackable persistence remain operator prerequisites.
No provider client or credentials are installed.

### Optional independent object-set and collector commitment (scope schema 2)

A verifier can now supply the existing scope fields with `schema: 2` and
two additional required lowercase SHA-256 hex fields:
`object_set_sha256` and `collector_key_sha256`. Manifest and observation
schemas are unchanged; existing scope schema 1 remains supported and does
not imply the new commitments. The collector key commitment must match the
independently pinned observation/collector public key at issue, authenticated
collection, and final verification. A mismatching pin fails closed.

The object-set commitment is SHA-256 over the ASCII domain
`StreamRec scoped object set v1`, a NUL, and the canonical ASCII JSON array
of normalized `object_fields` descriptors plus their declared `role`, sorted
by unique object ID (sorted JSON keys, compact separators, ASCII escaping).
It covers media, metadata, folders and ancillary objects, including their
names, parents and revision/checksum where applicable. The verifier must obtain
this commitment from an independently reviewed complete encryption mapping,
not calculate its expected value from the untrusted uploader manifest. The
check rejects omissions, additions, substitutions and role changes relative to
that commitment; it cannot discover missing objects absent from the independently
approved list or prove correct encryption or provider durability. No producer
private key, provider authentication implementation, rollback-proof storage,
deletion authorization or production integration is supplied.

Collector exchanges and authority calls share their elapsed-time budgets;
signature verification receives only the remaining bounded call budget.
Fractional wall-clock deadlines are not rounded up, and the final comparison
is fenced by the same deadline. A blocked external adapter or kernel operation
still cannot be forcibly interrupted by this contract alone. Nested duplicate
and nonfinite JSON values are rejected before acceptance.

### Optional independently consumed final-verification challenge

Library callers may issue a session with `require_independent_claim=True`
and an independently reviewed scope schema 2. The existing receipt commitment
column stores a distinct `v3:` tagged commitment; no SQLite schema migration
or reinterpretation of legacy challenges occurs. Verification must pass
`claim_final(challenge, commitment, manifest_pin, observation_pin, issued,
expires, *, timeout)`. This trusted adapter must atomically consume the
final-verification challenge in an independent, protected authority and
return exactly `True`; the adapter must authenticate and authorize the
entire bound tuple. Its timeout is at most the remaining session budget.
The local challenge is durably consumed first even if the adapter or later
signature verification fails. The independent claim now precedes any
caller-supplied evidence file reads, including malformed or missing inputs.
The authority must validate the exact issued tuple against its own state;
a local ledger restored from an old snapshot must not permit a second
independent claim. No fallback to a local-only claim is allowed.
The final claim is distinct from the producer's pre-collection claim.

The separate SQLite authority fixture rejects reuse after restoring a local
ledger snapshot, but neither SQLite file is inherently rollback resistant.
A real authority requires independent durable monotonic state, authenticated
access, trusted time and key custody. No production provider integration,
signing keys, or deletion authorization is supplied. A blocking adapter or
filesystem operation is not forcibly interrupted by elapsed-time checks;
late results cannot be accepted. Legacy session modes remain supported and
do not acquire the new guarantee merely by using the updated verifier.

### Optional independently reviewed encryption mapping (scope schema 3)

Scope schema 3 retains the scope-2 object-set and collector-key commitments
and additionally requires `mapping_sha256`. The schema-2 manifest includes
an explicit `ancillary_mapping` array (empty only when the reviewed object
set contains no ancillary objects). Each entry has exactly `logical_id`,
`plaintext_sha256`, `plaintext_bytes`, and `object_ids`. Logical IDs are
unique stable labels selected by the independent mapping reviewer; do not
include private paths or credentials. Every declared ancillary object ID
must appear exactly once, and no folder or media/metadata ID may appear in
that array. Plaintext byte counts are nonnegative integers and SHA-256 is
lowercase hex. A ciphertext group's object ID order is preserved.

The digest is SHA-256 of the ASCII domain `StreamRec scoped encryption
mapping v1` (on one line), a NUL, and canonical ASCII JSON containing
`mapping` (sorted by role) and `ancillary_mapping` (sorted by logical ID),
sorted JSON keys and compact separators. The ID arrays retain their order.
This binds exact grouping, order and declared plaintext commitments, not
just a set of ciphertext identities. The independent reviewer must obtain
the expected mapping separately from the uploader's manifest.

Ledger issue/consume with this scope requires the existing opt-in independent
final-verification claim. Scope 1 and 2 remain compatible and do not imply
this additional mapping check. Library comparison alone is not a replay
authority. Synthetic tests use actual detached Ed25519 signatures and a
separate SQLite final-claim fixture; rolling back only the local ledger
cannot replay that fixture. This does not prove that an encryption adapter
actually produced the reviewed plaintext-to-ciphertext mapping, that a
provider authenticated its responses, or that independently protected key
custody, nonrollbackable authority storage or cloud durability exist.
Deletion authorization remains false.

### Optional retained transport transcript (scope schema 4)

Schema 4 adds `transport_key_sha256` to schema 3, independently pinned
and distinct from both manifest and final observation signing keys. Use
`collect_authenticated_transcript` to receive the observation and exact
signed transport transcript bytes together. Ordinary unsigned and
non-retaining collection modes cannot collect this scope. The final
observation commits to `transcript_sha256`; pass the retained
`transcript_path` and `transport_key` to authenticated comparison or
session consumption. Independent final challenge consumption remains
mandatory for the session API.

The binary format begins with the domain marker
`StreamRec collector transcript v1\0` (NUL terminated). Each frame uses
two unsigned big-endian 32-bit lengths, exact request bytes, then exact
reply bytes (64-byte detached signature followed by response bytes).
Limits are 16 MiB total, 2051 frames, 4096 request bytes and 64 KiB
response bytes plus signature. Verification repeats the expected
parent-first object sequence twice with three identity checks, validates
each exact request, unique nonce, challenge, scope and pinned transport
signature, and checks the observed identity and object metadata. A final
observation signature alone cannot substitute for a missing or changed
transport transcript. All verification remains within the session budget.

Retain these bytes privately: object identifiers, names and metadata may
be sensitive. Do not publish them or place them in general application
logs. Three pinned keys do not establish genuinely separate custody.
The transport signature authenticates a collector's statement, not a
provider-issued signature or a proof of encryption. A real independent
provider adapter, protected keys, trusted clock and nonrollbackable final
claim authority are still required. The fixture demonstrates independent
signature checking and rejection of local ledger replay against a separate
claim callback, not production durability. Cloud durability remains
unknown and deletion authorization remains false.


### Optional durable scope-4 evidence publication (library API)

Supply `archive_dir` to `scripts.upload_evidence_session.consume`, in addition
to the independently issued scope-4 commitment, `claim_final`, exact
`transcript_path`, `transport_key` and existing signed evidence inputs.
This is opt-in: existing non-archive callers and receipt formats are unchanged.
No provider connector, private key, backup-worker integration, or CLI adapter
for a real independent authority is installed.

After local and independent challenge consumption, the verifier reads bounded
input bytes into a private snapshot, verifies that snapshot, and rechecks its
bytes before publication. The archive contains exact receipt, scope, manifest,
observation, three DER public keys, two detached signatures, and the signed
transport transcript. It never contains signing private keys or media content.
The version-1 binary framing starts with `StreamRec retained upload evidence
v1\0` (NUL terminated, one line), a four-byte big-endian JSON-header length,
and the canonical header. Each field then has a four-byte big-endian length
and exact original bytes in the order specified by `evidence_archive.LIMITS`.
The header is bounded to 4096 bytes, each JSON document to 2 MiB, the transcript
to 16 MiB, each key to 44 bytes and each signature to 64 bytes; the complete
archive is limited to 25,170,262 bytes. Extra or truncated frames are rejected.

Use an independently provisioned, trusted private **local POSIX** directory,
owned by the verifier with no group/other access. Directory and file inode
checks, no-follow opens, exclusive mode-0600 staging, file fsync, no-replace
hard-link publication, staging unlink, directory fsync, and bounded public
inode reread fence successful acknowledgement. The final name is
`<challenge>.srev`. Existing names are never overwritten. Failure or process
crash may retain a private stage or an ambiguous final archive; do not delete
or silently retry those names. A two-link interrupted publication is rejected
by normal historical reading. A failed publication or elapsed deadline is
never a successful session. This is not a WORM filesystem, an atomic defence
against malicious same-UID writers, a guarantee of crash durability on arbitrary
filesystems, or a way to interrupt a kernel-blocked operation. Do not use a
FUSE or cloud-backed retention directory.

The successful session result includes `archive.name`, `archive.sha256` and
`archive.context`. Retain the digest and context independently in protected,
nonrollbackable verifier/authority records; do not derive the expected trust
pins or digest from the archive under review. The context includes the
challenge, exact receipt and scope SHA-256, manifest/observation key
fingerprints, issuance, expiry and verifier admission timestamp. The scope
digest commits the independent transport-key pin and complete ordered
mapping. The admission timestamp is not a provider timestamp or an
independent signed completion acknowledgement.

For later review, call `scripts.evidence_archive.review(path,
expected_sha256=trusted_digest, expected_context=trusted_context)`. The review
rechecks exact bundle digest and header, receipt/scope commitment, signatures,
ordered complete mapping and every signed collector request/reply against the
historical admission window. It supports historical keys using externally
retained original pins rather than current key replacement or trust-on-first-use.
Its result is `historical_signed_statements_verified`, with
`freshness: not_established`, `cloud_durability: unknown`, and
`deletion_authorized: false`. Without the optional completion lookup below, it does not establish original
independent authority acceptance. It does not consume a new challenge, prove
current provider presence, or itself retain the external digest/authority state.
A real authority, separately protected keys and provider authentication,
trusted time, and independently approved encryption mapping remain required.
Keep both the archive and its metadata private. No production backup or
restore layout, cloud deletion authority, or live receipt semantics change.


### Optional independent archive completion checkpoint

Library callers can additionally supply `retain_final(statement, *, timeout)`
to `consume` when an independently claimed scope-4 archive is requested.
This is separate from the initial independent challenge claim. After local
publication and snapshot cleanup, the verifier constructs an immutable
canonical byte statement: ASCII domain `StreamRec retained evidence checkpoint
v1` (one line), NUL, then compact sorted-key ASCII JSON with exactly
`schema: 1`, `context` (the original archive header), `archive_sha256`, and
`issuance_commitment` (the exact v3-tagged receipt/scope commitment). The
archive digest and context are checked before the callback; the digest and
elapsed budget are checked again after it. The callback must return exactly
True. The session adds `archive_checkpoint: adapter_acknowledged` only on
success; existing callers without the callback retain their original API.

The independently authenticated authority must match the exact challenge,
commitment, original signing pins and issue/expiry window against its own
issued and consumed record, enforce trusted time, and atomically persist a
single immutable completion statement. Never silently replace a checkpoint,
reissue the same challenge, or accept arbitrary verifier-provided trust pins.
There is no supplied production authority, network endpoint or signing key.
A lost acknowledgement, denied or late callback, crash or archive change
does not turn the session into a success. The local challenge remains consumed
and any final archive is retained for reconciliation, not overwritten or
deleted. The authority may already have committed despite a failed reply.

Historical review optionally accepts `check_final(statement, *, timeout)`;
after re-verifying the exact archive and its original signed statements, it
requires an exact positive independent lookup of that checkpoint and rechecks
the local bytes. Success adds `archive_checkpoint: adapter_confirmed`. The
expected context and digest must come from independently protected records,
not from trusting the archive itself. This also binds the otherwise unsigned
verifier admission timestamp to the original completion. Original keys remain
necessary for historical review after rotation; current pins cannot be
substituted. The synthetic fixture rotates all three actual
Ed25519 keys and uses two distinct challenges, a separate SQLite authority,
lost acknowledgement and local ledger rollback. SQLite alone is not protected
against authority rollback. Neither callback proves provider authentication,
protected custody, real encryption or cloud durability. Both historical modes
still report no freshness or deletion authorization. These optional interfaces
do not change the archive format, receipt format or backup layout.


### Optional signed completion acknowledgements

The completion and historical lookup APIs also accept a pair
`authority_key` (44-byte DER Ed25519 public-key file) and
`authority_fingerprint` (independently provisioned SHA-256 pin). Both
are required together, along with the applicable callback. The key must
differ from the three archive signing keys. The existing boolean callback
contract is retained when neither parameter is supplied; it is not
cryptographically authenticated by this library.

In signed mode the callback receives the same exact checkpoint statement,
plus keyword arguments `nonce` (a fresh 32-byte random value in lowercase
hex), `purpose` (retain or lookup), and bounded `timeout`. It must return
a detached 64-byte Ed25519 signature, not a boolean or hex string, over
`checkpoint_ack_message(statement, nonce, purpose=purpose)`. This message
uses the ASCII domain StreamRec evidence checkpoint acknowledgement v1,
NUL, the ASCII purpose, NUL, raw nonce and SHA-256 of the exact statement.
The verifier pins the key bytes before the call, checks signature and
elapsed budget and rereads the archive after it. A retained completion
signature, previous lookup response or signature for the other purpose
cannot satisfy a fresh lookup.

Successful signed calls report signed_completion_verified or
signed_lookup_verified, and return checkpoint_ack with authority pin,
purpose, nonce and signature hex. Retain that acknowledgement and exact
checkpoint separately if needed for historical audit; no change to archive
framing or receipt schema. It is not added to the archive whose hash it
signs. Historical re-verification still uses the original archive pins,
with an externally authorized currently trusted lookup key. Authority key
rotation policy, authenticated issuance, protected custody, immutable
authority state, reliable time and actual provider authentication remain
the responsibility of separately controlled infrastructure. The signature
authenticates the exact fresh response, not the truth of the authority's
database, its resistance to rollback, or provider durability. The
synthetic authority fixture uses a fourth real signing key and explicitly
rejects replay, cross-purpose signatures, evidence-key substitution and
absent authority records. No production authority is installed.

### Canonical checkpoint parsing and offline acknowledgement audit

`parse_checkpoint(statement)` validates the bounded v1 domain and strict
JSON shape, then reconstructs the canonical statement including the
issuance commitment and requires byte equality. The acknowledgement
message helper rejects noncanonical or inconsistent statements before
signing. This does not replace the authority's own issued/consumed record
comparison.

`verify_historical_ack` validates a separately retained acknowledgement
with the original externally trusted authority public key and pin, original
expected nonce and purpose, exact statement, and independently known
transport pin (distinct from the other three pins). This is an offline
signature check, not a full archive verification or a current lookup.
The caller must separately retain and authenticate the trust inputs.
A rotated authority can answer fresh lookups only under its separately
approved new pin; historical signatures remain verifiable under their
original pins. Results deliberately report freshness not established,
cloud durability unknown and deletion_authorized false. The synthetic
rotation and replay fixtures do not establish production key custody,
provider authentication or nonrollbackable authority state.

### Optional signed final-claim acknowledgement

The library issuance interface accepts claim_authority_fingerprint alongside
require_independent_claim. It records a v4-tagged local ledger commitment
containing the existing scoped commitment digest and the authority pin.
This is an issuance tag, not scope schema 5 or an archive format change.
Consumption of that tag requires the independently supplied public key and
pin; the legacy boolean claim response cannot satisfy it. The pinned key
must differ from the manifest, observation and scope-4 transport keys.
After the local durable claim, the authority callback receives the exact
issued tuple, fresh nonce and remaining timeout. It must atomically compare
and consume that issued tuple before signing final_claim_message(), a
domain-separated commitment to the nonce and exact tuple. Only the exact
64-byte Ed25519 signature is accepted. The acknowledgement is returned
separately in claim_ack; preserve it with the historical trust inputs.
Completion and historical lookup remain separate acknowledgement purposes;
the archive completion statement retains its existing v3 scoped digest,
so the authority must correlate it with the exact tagged issuance by
challenge. V1-v3 issuance, schema-4 transcripts and existing archive bytes
remain compatible. V3 boolean claims retain their weaker trust assumption.
The optional v4 interface is not enabled by the legacy CLI.

Local ledger directory/file identities are sampled around transaction
boundaries and callbacks. The archive directory is held across completion
or lookup acknowledgement; exact file identity and bytes are checked
before and after it, including identical-byte substitution. These checks
are not atomic protection against arbitrary same-user changes. The
authority must enforce its own monotonic claim state, deadlines, key
custody and authenticated transport. No real provider or external authority
has been installed; signature validity is not cloud durability, provider
authentication or deletion authorization.

### Historical claim review and publication continuity

The library review interface optionally accepts claim_ack,
claim_authority_key, claim_authority_fingerprint and expected_claim_nonce
together. It reconstructs the original v4 issuance commitment from the
independently retained context, requires the exact original issued tuple,
nonce and four distinct pins (including the transport pin from scope 4),
and verifies the original Ed25519 signature. Historical verification can
be combined with a fresh completion lookup under a separately approved
rotated authority key. Missing/mixed claim arguments, changed commitments
and cross-challenge acknowledgements fail closed. No old claim is consumed
again; the archive/transcript bytes and historical signature domains are
unchanged. Keep the original acknowledgement, pin, nonce and expected
context independently; an archive cannot authorize its own trust inputs.

A consume call carries the private file/directory identity sampled at
publication through cleanup, optional completion acknowledgement and return.
Review carries the sampled identity from the original exact-byte read
through verification, optional lookup and return. Byte-identical replacement
between stages is refused, not merely replacement during an acknowledgement
callback. These process-local stamps are not permanent custody evidence.
No real provider authentication, protected monotonic authority, cloud
durability or deletion authorization is established.

### Claim-bound completion and same-inode ledger continuity

Each issuance and consumed-session boundary additionally reopens the private
ledger read-only and checks the exact challenge row, including the issued
commitment, original pins, expiry and integer consumed flag. An unchanged
inode does not suffice when its row has been rolled back or revoked. These
checks run after the local transaction, after the independent claim, after
signature verification, before completion and before returning. The same
elapsed budget applies; an independent callback or publication can have an
ambiguous outcome even when the verifier fails closed. This is sampled
continuity, not a rollback-resistant local database.

For scope 4, issue(..., require_independent_claim=True,
claim_authority_fingerprint=..., require_bound_completion=True) opts into a
v5 issuance tag (not a new receipt, scope, transcript or archive format).
The tag requires the pinned signed final claim and a signed completion
adapter with archive retention. Omitting them burns the local challenge
without returning a verified result. The authority must independently
compare and consume the exact issued tuple, including the v5 tag, before
signing. Existing v1-v4 issuance and v1 completion statements retain their
original semantics and bytes.

The v2 completion statement commits the exact original v5 claim
acknowledgement (signature, challenge, commitment, pins, times and nonce)
alongside the verified archive digest and original context. It remains
canonical, bounded and separate from the archive whose bytes it binds.
parse_checkpoint validates both v1 and v2 structures; the original signed
claim must still be checked using its independently retained public key,
pin and nonce. The signed completion/lookup domain continues to hash the
whole statement, including its version and original claim. The authority
must atomically retain the exact v2 statement, refuse replacement and
never accept a v1 downgrade for that v5 issuance.

If completion commits but its acknowledgement is lost, a trusted authority
may return its retained v2 statement through an independently authenticated
recovery channel. Supply the original context/digest, claim_ack and original
claim pin/key/nonce to review(), plus a fresh signed check_final lookup
under the separately approved current completion key. The v5 claim causes
review to reconstruct the exact v2 statement; an absent signed lookup
cannot satisfy that bound review. A fresh response must bind the original
statement and a new nonce. Do not recover those trust inputs merely from a
local archive. The real Ed25519 fixture exercises v4 historical rotation,
v3 lost completion, v5 lost completion, an independently committed exact
statement, reopen, wrong nonce, downgrade refusal and replayed ledger.
Its SQLite authority is synthetic, not nonrollbackable custody. The
archive remains evidence only: cloud durability unknown, freshness not
established by historical review, deletion_authorized false.

### Exact checkpoint recovery and local publication fence

The consumed ledger tuple is sampled under a short SQLite writer fence spanning
final no-replace archive link, directory synchronization and exact-byte reread.
Staging precedes the fence; independent authority callbacks follow it. Neither
SQLite nor this fence supplies independent rollback resistance. Failure after
link remains ambiguous and retains the archive for review.

The library's review_checkpoint entry point accepts independently retained
canonical checkpoint bytes and an explicitly selected schema. It requires a
fresh signed lookup of those exact bytes, with independently supplied original
claim key, fingerprint and nonce for v2, and returns the statement digest.
Historical v1 remains supported explicitly; callers expecting v2 must not
infer policy from an untrusted archive. No provider durability, freshness of
the original upload or deletion authorization is established by historical review.

The exact ledger-row samples, including the short publication writer fence,
now also require the original DELETE journal mode. Changing to WAL during
verification is refused even when the main inode and consumed tuple match.
No mode is automatically repaired or switched back; external rollback
resistance and independent authority remain prerequisites.

### Exact archive linking and optional signed collector admission

Archive framing now requires the exact ASCII canonical header emitted by
all historical encode() calls; signed receipt, manifest, observation, key,
signature and transcript bytes are not normalized or rewritten. Linux
publication holds the fsynced staging descriptor through the no-replace
link using /proc/self/fd, samples the linked and staging inodes before
cleanup, fsyncs the resulting one-link file and parent, and checks the
public identity again after the short ledger guard exits. On non-Linux
POSIX, the existing pathname link remains a sampled boundary; missing
Linux descriptor-link support fails closed. A displaced stage or ambiguous
post-link outcome is preserved, not repaired or overwritten.

Scope-4 ScopedCollectorAuthority optionally requires a separately pinned
Ed25519 collector-claim acknowledgement before any provider adapter call.
Explicit require_signed_claim=True and both key/pin are required; omission,
boolean fallback, evidence-key substitution and replay fail closed. The
new domain binds the exact challenge, scope digest, manifest digest,
issued/expiry and fresh nonce. A separately retainable original admission
acknowledgement is available, without changing transcript or archive bytes.
The existing legacy boolean adapter remains supported only when the signed
mode is not requested. Actual durable one-use authority, provider identity,
revocation after the last sample and independent key custody remain external
requirements; the original collector claim is not part of v1 archive
completion evidence and does not itself authorize deletion.

The final checkpoint deadline callback is now followed by a private directory
and exact archive file identity sample, including mode, link count, size,
mtime and ctime, plus comparison of the retained context. Identical-byte
replacement during the final callback cannot return a successful lookup or
retention acknowledgement. The original canonical statement, transcript,
signatures, historical pins and acknowledgement domains are unchanged.
The last sample is not an independent durability or deletion authorization.
