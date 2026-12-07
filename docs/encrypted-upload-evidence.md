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
