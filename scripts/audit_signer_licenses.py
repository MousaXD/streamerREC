"""Check the locked Linux broker dependency inventory, not legal clearance.

Input: cargo tree --locked --offline -p ttl-live-api -e normal,build
       --target x86_64-unknown-linux-gnu --prefix none --format '{p}|{l}'
Do not include provider fixtures, Cargo credentials or arbitrary source files.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tomllib

# Exact metadata expressions observed in the reviewed Linux broker graph.
# A new expression requires independent review; this is not an SPDX solver.
OBSERVED = frozenset('''(MIT OR Apache-2.0) AND Unicode-3.0
0BSD OR MIT OR Apache-2.0
Apache-2.0
Apache-2.0 OR BSL-1.0
Apache-2.0 OR ISC OR MIT
Apache-2.0 OR MIT
Apache-2.0 WITH LLVM-exception OR Apache-2.0 OR MIT
BSD-3-Clause
CC0-1.0 OR MIT-0 OR Apache-2.0
CDLA-Permissive-2.0
ISC
ISC AND (Apache-2.0 OR ISC)
ISC AND (Apache-2.0 OR ISC) AND Apache-2.0 AND MIT AND BSD-3-Clause AND (Apache-2.0 OR ISC OR MIT) AND (Apache-2.0 OR ISC OR MIT-0)
MIT
MIT AND BSD-3-Clause
MIT OR Apache-2.0
MIT OR Zlib OR Apache-2.0
MIT/Apache-2.0
Unicode-3.0
Unlicense OR MIT
Zlib'''.splitlines())


def audit(lock_bytes, tree):
    packages = tomllib.loads(lock_bytes.decode('utf-8'))['package']
    locked = {}
    for package in packages:
        key = (package['name'], package['version'])
        if key in locked:
            raise ValueError('Ambiguous lockfile package identity')
        source = package.get('source')
        if source is not None and (source != 'registry+https://github.com/rust-lang/crates.io-index'
                or not re.fullmatch(r'[0-9a-f]{64}', package.get('checksum', ''))):
            raise ValueError('Unreviewed dependency source or missing checksum')
        locked[key] = source
    seen = {}
    for row in tree.splitlines():
        if not row.strip():
            continue
        match = re.fullmatch(r'([\w-]+) v([^\s|]+)(?: [^|]+)?\|(.*)', row)
        if not match:
            raise ValueError('Unexpected Cargo tree row')
        name, version, expression = match.groups()
        expression = expression.removesuffix(' (*)').strip()
        key = (name, version)
        if key not in locked:
            raise ValueError('Dependency absent from lockfile')
        if key in seen and seen[key] != expression:
            raise ValueError('Inconsistent license metadata')
        seen[key] = expression
    if ('ttl-live-api', '0.1.0') not in seen or ('ttl-live-proto', '0.1.0') not in seen:
        raise ValueError('Expected broker and schema dependencies missing')
    unknown = []
    inventory = []
    for (name, version), expression in sorted(seen.items()):
        # The modified AGPL schema is intentionally represented by license-file,
        # not a misleading blanket MIT declaration. Legal review stays mandatory.
        if name == 'ttl-live-proto' and locked[(name, version)] is None and not expression:
            expression = 'LicenseRef-Modified-AGPL-3.0 (LICENSE.upstream; independent review required)'
        elif expression not in OBSERVED:
            unknown.append(f'{name} {version}')
        inventory.append({'name': name, 'version': version, 'license': expression,
                          'source': 'registry' if locked[(name, version)] else 'workspace'})
    return {'scope': 'ttl-live-api Linux x86_64 normal/build dependency graph',
            'lock_sha256': hashlib.sha256(lock_bytes).hexdigest(),
            'lock_packages': len(locked), 'selected_packages': len(seen),
            'unknown_metadata': unknown, 'distribution_approved': False,
            'packages': inventory}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', type=Path, default=Path('signer/Cargo.lock'))
    args = parser.parse_args()
    try:
        result = audit(args.lock.read_bytes(), sys.stdin.read())
    except (OSError, ValueError, KeyError) as error:
        print(f'License inventory failed: {error}', file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result['unknown_metadata'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
