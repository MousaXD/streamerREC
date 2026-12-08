# Fixed-native curl wrapper experiment (not a deployment candidate)

The following records the earlier experimental overlay. The subsequent
canonical amd64 Docker recipe uses the same verified source/native inputs
through `fixed_curl_inputs.py` and `fixed_curl_build.py`, produces a proper
locally hashed wheel, retains the native release's supplied notices, and
requires exact fixed-native provenance in CI/publication evidence. The
experimental commands below are not the canonical installation procedure.
Neither procedure alone authorizes deployment or redistribution.

The stable curl-cffi 0.17.0 Python release normally links curl-impersonate
2.3.1. The separately released stable 2.4.2 native archive contains zstd
1.6.0. The experiment below builds only the small CFFI wrapper against that
prebuilt static archive; it does not rebuild the native dependencies, install
a different wheel in the running application, or change the canonical
Dockerfile, requirements lock, release workflow or production image.

## Reviewed inputs

The offline preparer `scripts/prepare_fixed_curl_wrapper.py` checks the byte
length and SHA-256 of all four archives before writing a new fixture tree.
These are exact public upstream bytes, not a new official curl-cffi wheel.

| Input | Bytes | SHA-256 |
|---|---:|---|
| [curl-cffi 0.17.0 source](https://files.pythonhosted.org/packages/96/4c/69074f9797d83a5401b3c6bc58c5de5aad6d1a085d0497b87a093a152e87/curl_cffi-0.17.0.tar.gz) | 282294 | 31ee8500d06d6502ce1ec0b7ded1c5aa8e8f3401bbe37ccd78d6153d859d8f3c |
| [curl-impersonate 2.4.2 GNU Linux x86-64 native archive](https://github.com/lexiforest/curl-impersonate/releases/download/v2.4.2/libcurl-impersonate-v2.4.2.x86_64-linux-gnu.tar.gz) | 27197479 | 41ef1eabf946270ba55056f5e1505ce28728fc736371a6d1c8810ad6ad2c8dba |
| [cffi 2.1.1 CPython 3.12 x86-64 wheel](https://files.pythonhosted.org/packages/b1/db/dceb9dd5b231e1da801793f8acc9f3c52a7e1afe40bb1aae37e02b0faad5/cffi-2.1.1-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl) | 221822 | c1453022f490d2459a11819d83ad1d586e9ff65a12ac3e705ffebd46d3685dcf |
| [pycparser 3.12 wheel](https://files.pythonhosted.org/packages/b6/ae/315bbeee126a769cbde43cf4908acb4b40408d8bf8bbf334dd7368d8dadf/pycparser-3.12-py3-none-any.whl) | 62600 | a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e |

The extracted static archive is 64783020 bytes, SHA-256
`5827020bad480dba5e452d7b11ea0bb8906a829a2146e8188b97472957d6740a`.
The source tree retains the upstream Python license and applies the existing
exact-source v3 HTTP containment transform. The preparer extracts only the
selected static library from the native release; this is not a complete
native notice collection or a redistribution review.

## Reproduction in a disposable development environment

Run from the repository root on Linux x86-64, with CPython 3.12, a C compiler,
Python headers, setuptools, unprivileged network namespaces and an already
available compatible disposable recorder image. Obtain the four public assets
above into a private scratch parent using bounded HTTPS downloads. Use the
names below and an **absent** fixture output path. Do not pass an existing
installation directory.

```sh
python3 -B -m scripts.prepare_fixed_curl_wrapper \
  --source "$scratch/source.tar.gz" --native "$scratch/native.tar.gz" \
  --cffi "$scratch/cffi.whl" --pycparser "$scratch/pycparser.whl" \
  --output "$scratch/fixture"
fixture="$scratch/fixture"
(
  cd "$fixture/build"
  timeout -k 3s 70s nice -n 15 unshare -Urn env -i \
    PATH=/usr/bin:/bin HOME="$fixture/home" TMPDIR="$fixture/tmp" \
    PYTHONPATH="$fixture/deps" IMPERSONATE_BUILD_DIR="$fixture/native" \
    IMPERSONATE_LINK_TYPE=static PYTHONDONTWRITEBYTECODE=1 \
    SOURCE_DATE_EPOCH=0 "CFLAGS=-g0 -ffile-prefix-map=$fixture=/streamrec-fixed-wrapper" \
    bash -c 'ulimit -v 1048576 -f 262144; exec /usr/bin/python3 -B "$1"' \
    bash "$fixture/src/curl_cffi-0.17.0/scripts/build.py"
)
```

The blank build working directory avoids an older host setuptools interpreting
the project's newer license metadata. No source metadata is edited. Exactly
one generated `_wrapper*.so` must exist in `build/curl_cffi`; hash it and copy
only that file into the disposable `src/curl_cffi-0.17.0/curl_cffi` tree.
Do not copy it into an installed interpreter or a running container.

Use a read-only bind mount of the prepared Python source/extension tree as
`/experiment`, a read-only exact committed application archive as `/src`,
and the verified pinned yt-dlp executable (2026.12.06, SHA-256
`72dc239eb5d7706361f166198753981d5353ef2d44672d0a5034a57ce595b26d`).
The disposable test container must use an explicit local image ID, pull
never, network none, read-only root, dropped capabilities, no-new-privileges,
bounded resources, a private tmpfs and no production data or control mounts.
Set `PYTHONPATH=/experiment`, `RECORDINGS_DIR=/tmp/fixture`, and
`PYTHONDONTWRITEBYTECODE=1`. From `/src`, the following check must run before
the regression suite:

```python
from pathlib import Path
import curl_cffi
from curl_cffi import _wrapper
from curl_content_policy import native_zstd_identity, probe

assert Path(_wrapper.__file__).is_relative_to("/experiment")
identity = native_zstd_identity()
assert identity["version_number"] == 10600
assert identity["symbol_owner"] == "curl_cffi_extension"
assert identity["impersonation_exported"]
assert probe()["checks"] == 33
```

Then run the full offline unittest discovery in that same environment, report
all skips and failures, and remove only the invocation-owned scratch directory.

## Result and boundaries

Two local experimental wrapper builds imported successfully; libcurl reported
8.23.0-IMPERSONATE, BoringSSL, zlib 1.4 and zstd 1.6.0. Both exposed the
extension-owned zstd version 10600 and impersonation symbol, and passed all
33 HTTP identity-policy checks. The second build included the six new fixture
admission tests and the full offline application suite: 1042 executed,
1004 passed, zero failures/errors, 38 expected environment-specific skips.
The first two builds used the host's default compilation flags and had different
output hashes. A subsequent pair used the explicit flags above in two fresh
scratch directories and produced identical 39816248-byte extensions (SHA-256
`82ca7cf3be8ab94a21fb5c1e614ee597870c07c1bc76cc5895415dd4191453ca`).
That actual imported extension passed a raw Curl round trip of 19008 bytes
through a benign valid zstd-compressed, chunked loopback HTTP response, as well
as the 33 HTTP containment checks. This establishes local same-toolchain
binary repeatability, not reproducibility across builders, architectures or
complete wheel/image packaging. The first full application suite used the preceding default-flag experimental
extension. A subsequent exact committed bdcce5c build reproduced the same
deterministic extension hash and reran the entire suite: 1042 executed, 1004
passed, 38 unchanged environment skips, zero failures/errors, 105.376 seconds.
The audit report records the independent verification.

The official stable Python wrapper has not yet been shown to be upstream
supported against 2.4.2. A separately reviewed canonical builder, exact wheel
metadata and provenance, all native dependency and license notices, real
provider/WebSocket/HTTP3 compatibility, canonical image retention, independent
security clearance, and actual-image/worker rollback prerequisites remain
necessary. A passing experimental overlay does not satisfy the canonical
image inventory's fixed-native gate. Never substitute this fixture for the
release or deployment checks.
