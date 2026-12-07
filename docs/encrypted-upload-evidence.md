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
