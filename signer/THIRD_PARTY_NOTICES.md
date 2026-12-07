# Third-party notices

## TikTok Webcast Protobuf v3 schemas

`crates/ttl-live-proto/proto/v3/` is vendored verbatim from
[isaackogan/TikTok-Webcast-Protobuf](https://github.com/isaackogan/TikTok-Webcast-Protobuf),
path `src/slim/v3`, commit `cf7bcd49d59926b44c1c4e2632df5558bf3e8169` (2026-07-22). It is the
schema source behind the `tiktok-live-proto` npm package used by `TikTok-Live-Connector`.

Copyright (c) Isaac Kogan and contributors.

**These files are not MIT.** They are licensed under a modified AGPL-3.0 — the stock AGPL text
plus Section 7 additional permissions — reproduced unmodified in
`crates/ttl-live-proto/LICENSE.upstream`.

Section 18 grants an exception allowing the schemas and their generated bindings to be
integrated into downstream client libraries and applications, commercial or not, without those
downstream projects becoming AGPL. Section 19 withdraws that exception where the code powers a
commercial, closed-source or hosted service offered to third parties over a network — such as a
WebSocket relay or a managed API — in which case the unmodified AGPL, including its network-use
provision, applies instead. Section 21 exempts two named parties from Section 19.

Because this repository ships a server (`ttl-sign-server`) and a Dockerfile, Section 19 is the
operative clause for anyone hosting it for third parties. See
`crates/ttl-live-proto/README.md` for the full account.

The schemas are confined to `ttl-live-proto` (which sets `publish = false`), but that crate is
**not** isolated from the rest of the workspace: `ttl-live-events` depends on it for message
decoding, and anything consuming decoded events depends on `ttl-live-events`.
The shipped server binary therefore contains AGPL-licensed schema material, which is what makes
Section 19 operative for anyone hosting it. Only `ttl-sign-core` and `ttl-live-ws` remain free of
that dependency.

## TikTokLiveSharp schema snapshot (removed)

`crates/ttl-sign-core/proto/tiktok_schema.proto`, vendored from
[frankvHoof93/TikTokLiveSharp](https://github.com/frankvHoof93/TikTokLiveSharp) under the MIT
License (Copyright (c) 2024 Frank van Hoof), was **removed** once the v3 schemas above became
the single schema source. `ttl-sign-core` no longer bundles or builds any protobuf schema.

The note is kept because the file is still reachable in this repository's git history.

## Locked registry dependencies in the dedicated StreamRec image

The canonical build runs `scripts/collect_registry_notices.py` with networking
disabled against the selected `ttl-live-api` locked Cargo normal/build graph.
The runtime includes the resulting `registry-notices/INDEX.json` and verbatim
selected package license/notice texts under `/usr/share/doc/ttl-live-api/`.
The index lists crate/version, declared license, registry checksum, crate
source link, available upstream commit, notice paths and content SHA-256;
the exact monorepo source revision is recorded by the release image OCI labels.
This is a bounded package inventory, not a determination of final linkage or
all attribution obligations (including embedded source headers, OS packages,
or corresponding-source obligations). No SDK or provider data is collected.

The locked Linux x86-64 cache inspected on 2026-12-01 contained 183 selected
registry packages and 304 conventionally named notice files (1,456,191
bytes before the index). These include AWS-LC's native and Fiat license
texts, QuickJS's native license and vendored wasi-libc notice, and the
regex-syntax Unicode license. Eleven explicit crate-root gaps remain:
nine `protoc-bin-vendored` 3.3.0 packages in the build-only graph publish
MIT metadata but no standalone license text; `rquickjs-core` and
`rquickjs-sys` 0.14.0 omit their own root MIT file, while the selected
`rquickjs` 0.14.0 package contains a project MIT license and all three
published manifests identify the same upstream commit. The index records
these gaps without inventing replacement texts. The later 0.15.0 upgrade
was independently checked against the checksum-pinned crate archives:
`rquickjs`, `rquickjs-core` and `rquickjs-sys` share upstream commit
`65683b3eb73a1818287357ddf2c3fddd23d281d4`; the umbrella crate supplies its
MIT license, core and sys still lack root notices, and sys supplies the
QuickJS-NG native `quickjs/LICENSE`. The exact-version gap remains explicit;
the new build must regenerate and review the actual selected inventory.
Unknown missing root license
files fail packaging. Independent review of the known gaps, actual license
obligations, the modified AGPL schema and the source distribution remains
required; neither metadata nor this bundled text inventory grants clearance.
