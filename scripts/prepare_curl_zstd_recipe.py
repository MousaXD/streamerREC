"""Offline preparation of an experimental zstd-only native build recipe.

Not a build, installation, publication, or remediation claim. Inputs must be
the exact reviewed curl-impersonate 2.3.1 CMakeLists and the independently
verified zstd 1.6.0 release archive. Emit recipe bytes to stdout; never modify
the source tree, dependency lock, installed packages or production image.
"""
import argparse
import hashlib
from pathlib import Path
import sys

from scripts.check_encrypted_upload_evidence import read_bytes

NATIVE_REVISION = '98de20ee6b6ca6f755d59bc502f819079a3c94ac'
SOURCE_SHA256 = 'dc1992ff7577938225e1a5719a095a069bc23f0c43467a6a6da0532570c11be7'
ARCHIVE_SHA256 = '2ba599ae2a257976278e7e71e998433a387bfd18aa7b78678229fd5d84f5e9b8'
ARCHIVE_SIZE = 2564432
RECIPE_SHA256 = '3004a71c13b202d8c1122a3f2d302518dfe7d222bccbfec0360381da987a17bf'
ANCHORS = (
    (b'set(ZSTD_VERSION "1.5.7")', b'set(ZSTD_VERSION "1.6.0")'),
    (b'SHA256=eb33e51f49a15e023950cd7825ca74a4a2b43db8354825ac24fc1b7ee09e6fa3',
     b'SHA256=' + ARCHIVE_SHA256.encode('ascii')),
)


def prepare(source, archive):
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise ValueError('Unreviewed curl-impersonate source recipe')
    if len(archive) != ARCHIVE_SIZE or hashlib.sha256(archive).hexdigest() != ARCHIVE_SHA256:
        raise ValueError('Unreviewed zstd release archive')
    for old, new in ANCHORS:
        if source.count(old) != 1:
            raise ValueError('Unexpected native recipe patch anchor')
        source = source.replace(old,new,1)
    if hashlib.sha256(source).hexdigest() != RECIPE_SHA256:
        raise ValueError('Unreviewed experimental native recipe output')
    return source


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recipe',type=Path,required=True)
    parser.add_argument('--zstd-archive',type=Path,required=True)
    args=parser.parse_args()
    try:
        raw=prepare(read_bytes(args.recipe,128*1024),
                    read_bytes(args.zstd_archive,ARCHIVE_SIZE))
    except (ValueError,OSError) as error:
        parser.exit(2,f'Native recipe rejected: {error}\n')
    sys.stdout.buffer.write(raw)


if __name__=='__main__':
    main()
