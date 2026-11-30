# Third-Party Notices

## Streamlink BIGO web-protection behavior

The BIGO HLS protection handling in `bigo_recorder.py` is adapted from
Streamlink's BIGO plugin work from August 2026.

Streamlink license:

Copyright (c) 2011-2016, Christopher Rosell
Copyright (c) 2016-2026, Streamlink Team
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR
ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
(INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND
ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
(INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.


## rust-srec BIGO integrity-token protocol

The BIGO integrity-token fallback in `bigo.py` is informed by the August 2026
BIGO extractor work in `hua0512/rust-srec`.

Copyright (c) 2025 the rust-srec project authors

MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## TikTok signer source snapshot

`signer/` imports the exact source tree of the StreamRec fork
[`MousaXD/tiktok-signer`](https://github.com/MousaXD/tiktok-signer) at
`e7866d477bc169b63354e20fd22a6db24e64bb22` (Git tree
`9dd6dc23922bd186bb113f84f46866492d50ebbb`), followed by separate local changes.
The pinned upstream `Cargo.toml` declares the workspace MIT license, and its
README explicitly distinguishes that license from the separately licensed
schemas. `crates/ttl-live-native/Cargo.toml` inherits the workspace license;
that crate's README calls it the workspace license and describes its inclusion
in distributed artifacts. The unmodified MIT text and upstream copyright
notice (Copyright (c) 2026 tiktok-signer contributors) are copied from
`signer/crates/ttl-live-native/LICENSE` to [`signer/LICENSE`](signer/LICENSE)
for the MIT-declared workspace code. The dedicated image retains that notice.
The pinned repository lacked a root LICENSE file; this copy records the
existing upstream grant and does not assign a new license to any file.
The protobuf terms, other third-party dependencies and proprietary provider
assets remain separately governed. This is source attribution evidence, not
a certification of all binary distribution obligations.

The vendored TikTok Webcast Protobuf v3 schemas and generated bindings are
subject to a modified AGPL-3.0 with additional permissions and exceptions.
Copyright (c) Isaac Kogan and contributors. The upstream schema revision is
`cf7bcd49d59926b44c1c4e2632df5558bf3e8169` in
`isaackogan/TikTok-Webcast-Protobuf`. The full unmodified terms are in
[`signer/crates/ttl-live-proto/LICENSE.upstream`](signer/crates/ttl-live-proto/LICENSE.upstream).
See [`signer/THIRD_PARTY_NOTICES.md`](signer/THIRD_PARTY_NOTICES.md) for the
upstream notices. In particular, section 19 withdraws section 18's integration
exception for the described network services to third parties; the broker
links these schemas through `ttl-live-events`. The root project's MIT notice
does not relicense these components. Review the license obligations before
distributing images or offering a hosted service.

The TikTok `webmssdk.js` runtime asset is not included in the pinned tree or
dedicated image. Its public availability does not establish redistribution
rights. The image does not download it; any permitted use requires a separately
obtained, checksum-verified read-only runtime asset. No provider requests or
redistribution authorization are implied by this source import.
