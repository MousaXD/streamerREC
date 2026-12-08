"""Release inventory comparison is offline and fails closed on drift."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from scripts import verify_release_evidence as gate


REVISION = 'a' * 40


def report(kind):
    files = {'recorder': ['/app/main.py', '/app/index.html', '/app/requirements.lock', '/usr/local/bin/yt-dlp'],
             'ingress': ['/app/ingress.py'], 'egress': ['/etc/squid/squid.conf'],
             'signer': ['/usr/local/bin/ttl-live-api']}[kind]
    row = {'schema': 1, 'kind': kind, 'revision': REVISION, 'image_id': 'sha256:' + 'b' * 64,
           'os_packages': [{'binary': 'libfixture', 'version': '1', 'source': 'fixture', 'source_version': '1'}],
           'public_package_versions': [['Debian:13', 'fixture', '1']],
           'verified_file_sha256': {path: 'c' * 64 for path in files},
           'osv': {'complete': True, 'checked': 1, 'total': 1, 'matches': []},
           'limitations': 'Synthetic fixture, not clearance'}
    if kind == 'signer':
        row.update(builder_image_id='sha256:' + 'd' * 64,
                   builder_file_sha256={'/src/Cargo.lock': 'e' * 64,
                                        '/src/target/release/ttl-live-api': 'c' * 64})
    return row


class ReleaseEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.reviewed = Path(temp.name) / 'reviewed'
        self.actual = Path(temp.name) / 'actual'
        self.reviewed.mkdir(); self.actual.mkdir()
        for kind in gate.KINDS:
            row = report(kind)
            self.write(self.reviewed, row)
            row['image_id'] = 'sha256:' + 'f' * 64
            self.write(self.actual, row)
        self.digest = gate.load_bundle(self.reviewed, REVISION)[1]

    def write(self, directory, row):
        (directory / (row['kind'] + '-inventory.json')).write_text(json.dumps(row))

    def compare(self):
        return gate.compare(self.reviewed, self.actual, REVISION, self.digest)

    def test_bundle_refuses_replaced_earlier_inventory_during_later_read(self):
        from unittest.mock import patch
        original=gate.read_json
        first=self.reviewed/'recorder-inventory.json'
        raw=first.read_bytes()
        def read(path,*args,**kwargs):
            if path.name=='egress-inventory.json':
                clone=first.with_suffix('.clone');clone.write_bytes(raw);clone.replace(first)
            return original(path,*args,**kwargs)
        with patch.object(gate,'read_json',side_effect=read):
            with self.assertRaises(ValueError):gate.load_bundle(self.reviewed,REVISION)
        self.assertEqual(first.read_bytes(),raw)

    def test_strict_inventory_rejects_noncanonical_advisory_and_digest_types(self):
        row=report('recorder')
        for fault in ('advisory','digest'):
            altered=copy.deepcopy(row)
            if fault=='advisory':
                altered['osv']['matches']=[{'ecosystem':'Debian:13','name':'fixture','version':'1','advisories':['bad\nlog']}]
            else:
                altered['verified_file_sha256']['/app/main.py']=int('1'*64)
            with self.subTest(fault=fault),self.assertRaises(ValueError):
                gate.validate(altered,'recorder',REVISION)

    def test_complete_inventory_rejects_error_and_pagination_fields(self):
        for fault in ({'error':{'code':429}},{'next_page_token':'more'},{'failed':True}):
            row=report('recorder');row['osv'].update(fault)
            with self.subTest(fault=fault),self.assertRaises(ValueError):
                gate.validate(row,'recorder',REVISION)

    def test_signer_hash_fields_require_exact_string_types(self):
        row=report('signer')
        for name,version,native in (('rquickjs-sys','0.15.0','0.18.0'),('aws-lc-sys','0.47.0','5.12.0')):
            row['public_package_versions'].append(['crates.io',name,version])
            row.setdefault('signer_native_source',{})[name]={'crate_version':version,'native_version':native,'crate_sha256':'a'*64,'source_header_sha256':'b'*64}
        row['osv'].update(checked=3,total=3)
        row['signer_notices']={'index_sha256':'c'*64,'registry_packages':2,'notice_files':2,'notice_bytes':10,'notice_gaps':[],'distribution_approved':False}
        gate.validate(row,'signer',REVISION,require_signer_native=True)
        for field,key in (('builder_file_sha256','/src/Cargo.lock'),('signer_notices','index_sha256')):
            altered=copy.deepcopy(row);altered[field][key]=int('1'*64)
            with self.subTest(field=field),self.assertRaises(ValueError):
                gate.validate(altered,'signer',REVISION,require_signer_native=True)

    def test_same_observations_different_label_image_ids(self):
        result = self.compare()
        self.assertEqual(result['reviewed_inventory_sha256'], self.digest)
        self.assertNotEqual(result['publication_inventory_sha256'], self.digest)
        self.assertEqual(result['image_ids'], {k: 'sha256:' + 'f' * 64 for k in gate.KINDS})

    def test_bundled_zstd_symbol_evidence_is_not_system_version_or_banner_only(self):
        row={'native_runtime_versions':{'curl_cffi':'libcurl/8.23.0-IMPERSONATE BoringSSL zstd/1.5.7'},
             'native_runtime_file_sha256':{'curl_cffi_extension':'a'*64},
             'curl_native_zstd':{'schema':1,'version_number':10507,'extension_sha256':'a'*64,
                                 'symbol_owner':'curl_cffi_extension','impersonation_exported':True}}
        gate.validate_curl_native_zstd(row,'recorder')
        with self.assertRaisesRegex(ValueError,'fixed zstd'):
            gate.validate_curl_native_zstd(row,'recorder',require_fixed=True)
        for fault in ({'version_number':10600},{'symbol_owner':'libzstd'},
                      {'extension_sha256':'b'*64},{'schema':True},{'impersonation_exported':False}):
            changed=copy.deepcopy(row);changed['curl_native_zstd'].update(fault)
            with self.subTest(fault=fault),self.assertRaises(ValueError):
                gate.validate_curl_native_zstd(changed,'recorder')
        row['curl_native_zstd']['version_number']=10600
        row['native_runtime_versions']['curl_cffi']=row['native_runtime_versions']['curl_cffi'].replace('1.5.7','1.6.0')
        gate.validate_curl_native_zstd(row,'recorder',require_fixed=True)
        with self.assertRaises(ValueError):gate.validate_curl_native_zstd(row,'ingress')
        with self.assertRaises(ValueError):gate.load_bundle(self.reviewed,REVISION,require_fixed_native_zstd=True)

    def test_new_review_requires_bundled_symbol_observation_without_claiming_fixed(self):
        row=report('recorder')
        row['native_runtime_versions']={'python':'3.12.16','python_ssl':'OpenSSL 3.5.10',
            'python_sqlite':'3.46.1','python_zlib':'1.3.1','curl_cffi':'libcurl/8.23.0-IMPERSONATE zstd/1.5.7',
            'lxml_libxml':'2.14.6','lxml_libxslt':'1.1.43'}
        row['native_runtime_file_sha256']={k:'a'*64 for k in ('python','ssl_extension',
            'sqlite_extension','zlib_extension','curl_cffi_extension','lxml_etree_extension')}
        row['native_linked_library_sha256']={k:'b'*64 for k in ('libc','libcrypto','libssl','libpython','libsqlite3','libz','libzstd')}
        source='713c47affd7394cdf9ad97cbae1eb9603df60f954fd19abce89f2ddcd9c7cfa4'
        row['verified_file_sha256'].update({'/app/curl_content_policy.py':'a'*64,
            '/usr/local/lib/python3.12/site-packages/curl_cffi/requests/utils.py':source})
        row['curl_content_policy']={'policy':'identity-only-v3','checks':33,'source_sha256':source}
        # Historical native+policy gate alone accepted this omission.
        gate.validate(row,'recorder',REVISION,require_native=True,require_curl_policy=True)
        with self.assertRaisesRegex(ValueError,'bundled zstd symbol'):
            gate.validate(row,'recorder',REVISION,require_native=True,require_curl_policy=True,
                          require_curl_native_zstd=True)
        self.write(self.reviewed,row)
        with self.assertRaisesRegex(ValueError,'bundled zstd symbol'):
            gate.load_bundle(self.reviewed,REVISION,require_curl_native_zstd=True)
        row['curl_native_zstd']={'schema':1,'version_number':10507,'extension_sha256':'a'*64,
            'symbol_owner':'curl_cffi_extension','impersonation_exported':True}
        self.write(self.reviewed,row);self.write(self.actual,row)
        digest=gate.load_bundle(self.reviewed,REVISION,require_curl_native_zstd=True)[1]
        gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_native_zstd=True)
        with self.assertRaisesRegex(ValueError,'fixed zstd'):
            gate.load_bundle(self.reviewed,REVISION,require_fixed_native_zstd=True)
        del row['curl_native_zstd'];self.write(self.actual,row)
        with self.assertRaisesRegex(ValueError,'bundled zstd symbol'):
            gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_native_zstd=True)

    def test_incomplete_or_wrong_reviewed_bundle(self):
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            gate.compare(self.reviewed, self.actual, REVISION, '0' * 64)
        (self.reviewed / 'egress-inventory.json').unlink()
        with self.assertRaises(ValueError):
            self.compare()

    def test_actual_drift_is_not_approved_by_source_revision(self):
        original = json.loads((self.actual / 'recorder-inventory.json').read_text())
        for change in ('package', 'file', 'advisory', 'partial', 'revision'):
            with self.subTest(change=change):
                row = copy.deepcopy(original)
                if change == 'package':
                    row['os_packages'][0].update(version='2', source_version='2')
                    row['public_package_versions'][0][2] = '2'
                elif change == 'file':
                    row['verified_file_sha256']['/app/main.py'] = '0' * 64
                elif change == 'advisory':
                    row['osv']['matches'] = [{'ecosystem': 'Debian:13', 'name': 'fixture', 'version': '1', 'advisories': ['CVE-fixture']}]
                elif change == 'partial':
                    row['osv'].update(complete=False, checked=0)
                else:
                    row['revision'] = '0' * 40
                self.write(self.actual, row)
                with self.assertRaises(ValueError):
                    self.compare()

    def test_signer_executable_drift_even_when_builder_matches(self):
        row = report('signer')
        row['verified_file_sha256']['/usr/local/bin/ttl-live-api'] = '0' * 64
        row['builder_file_sha256']['/src/target/release/ttl-live-api'] = '0' * 64
        self.write(self.actual, row)
        with self.assertRaisesRegex(ValueError, 'differs'):
            self.compare()

    def test_signer_native_source_and_notice_gate_rejects_missing_or_changed_evidence(self):
        with self.assertRaisesRegex(ValueError,'Missing signer native'):
            gate.load_bundle(self.reviewed,REVISION,require_signer_native=True)
        row=report('signer')
        for name,version,native in (('rquickjs-sys','0.15.0','0.18.0'),('aws-lc-sys','0.47.0','5.12.0')):
            row['public_package_versions'].append(['crates.io',name,version])
            row.setdefault('signer_native_source',{})[name]={'crate_version':version,'native_version':native,'crate_sha256':'a'*64,'source_header_sha256':'b'*64}
        row['osv'].update(checked=3,total=3)
        row['signer_notices']={'index_sha256':'c'*64,'registry_packages':2,'notice_files':2,'notice_bytes':10,'notice_gaps':[],'distribution_approved':False}
        self.write(self.reviewed,row);self.write(self.actual,row)
        digest=gate.load_bundle(self.reviewed,REVISION,require_signer_native=True)[1]
        gate.compare(self.reviewed,self.actual,REVISION,digest,require_signer_native=True)
        row['signer_native_source']['rquickjs-sys']['source_header_sha256']='d'*64;self.write(self.actual,row)
        with self.assertRaisesRegex(ValueError,'differs'):gate.compare(self.reviewed,self.actual,REVISION,digest,require_signer_native=True)
        del row['signer_notices'];self.write(self.actual,row)
        with self.assertRaisesRegex(ValueError,'notice evidence'):gate.compare(self.reviewed,self.actual,REVISION,digest,require_signer_native=True)

    def test_curl_policy_requires_behavior_evidence_bound_to_patched_source(self):
        with self.assertRaisesRegex(ValueError, 'decoding policy'):
            gate.load_bundle(self.reviewed, REVISION, require_curl_policy=True)
        row = report('recorder')
        source = '/usr/local/lib/python3.12/site-packages/curl_cffi/requests/utils.py'
        v1='6eca853b7fec5755a0f618abf9f5fc31e206a0c462acc07013bd92438880e432'
        v2='7b714b04eb57dff91057427de87a62de65ac1e1b03aef3e030639945ea019483'
        row['verified_file_sha256'].update({'/app/curl_content_policy.py':'a'*64, source:v1})
        row['curl_content_policy'] = {'policy':'identity-only-v1','checks':20,'source_sha256':v1}
        self.write(self.reviewed,row);self.write(self.actual,row)
        digest = gate.load_bundle(self.reviewed,REVISION,require_curl_policy=True)[1]
        gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_policy=True)
        for change in ('hash','count','missing'):
            actual = copy.deepcopy(row)
            if change=='hash':actual['verified_file_sha256'][source]='d'*64
            elif change=='count':actual['curl_content_policy']['checks']=19
            else:del actual['curl_content_policy']
            self.write(self.actual,actual)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError,'decoding policy'):
                gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_policy=True)
        row['verified_file_sha256'][source]=v2
        row['curl_content_policy']={'policy':'identity-only-v2','checks':25,'source_sha256':v2}
        self.write(self.reviewed,row);self.write(self.actual,row)
        digest=gate.load_bundle(self.reviewed,REVISION,require_curl_policy=True)[1]
        gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_policy=True)
        for name,count,hash_value in (('identity-only-v1',20,v2),('identity-only-v2',20,v2),
                                     ('identity-only-v2',25,v1),('identity-only-v3',25,v2)):
            actual=copy.deepcopy(row)
            actual['verified_file_sha256'][source]=hash_value
            actual['curl_content_policy']={'policy':name,'checks':count,'source_sha256':hash_value}
            self.write(self.actual,actual)
            with self.subTest(name=name,count=count,hash_value=hash_value),self.assertRaisesRegex(ValueError,'decoding policy'):
                gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_policy=True)

    def test_v3_policy_binds_new_probe_count_and_exact_source(self):
        row=report('recorder')
        source='/usr/local/lib/python3.12/site-packages/curl_cffi/requests/utils.py'
        v3='713c47affd7394cdf9ad97cbae1eb9603df60f954fd19abce89f2ddcd9c7cfa4'
        row['verified_file_sha256'].update({'/app/curl_content_policy.py':'a'*64,source:v3})
        row['curl_content_policy']={'policy':'identity-only-v3','checks':33,'source_sha256':v3}
        self.write(self.reviewed,row);self.write(self.actual,row)
        digest=gate.load_bundle(self.reviewed,REVISION,require_curl_policy=True)[1]
        gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_policy=True)
        row['curl_content_policy']['checks']=25
        self.write(self.actual,row)
        with self.assertRaisesRegex(ValueError,'decoding policy'):
            gate.compare(self.reviewed,self.actual,REVISION,digest,require_curl_policy=True)

    def test_native_binary_drift_rejected_even_when_versions_unchanged(self):
        row = report('recorder')
        row['native_runtime_file_sha256'] = {k: 'c' * 64 for k in ('python', 'ssl_extension',
            'sqlite_extension', 'zlib_extension', 'curl_cffi_extension', 'lxml_etree_extension')}
        self.write(self.reviewed, row)
        self.write(self.actual, row)
        self.digest = gate.load_bundle(self.reviewed, REVISION)[1]
        self.compare()
        row['native_runtime_file_sha256']['lxml_etree_extension'] = 'd' * 64
        self.write(self.actual, row)
        with self.assertRaisesRegex(ValueError, 'differs'):
            self.compare()
        del row['native_runtime_file_sha256']['lxml_etree_extension']
        self.write(self.actual, row)
        with self.assertRaisesRegex(ValueError, 'native artifact identity'):
            self.compare()

    def test_signer_notice_counts_and_gaps_must_match_registry_identities(self):
        row=report('signer')
        for name,version,native in (('rquickjs-sys','0.15.0','0.18.0'),('aws-lc-sys','0.47.0','5.12.0')):
            row['public_package_versions'].append(['crates.io',name,version])
            row.setdefault('signer_native_source',{})[name]={'crate_version':version,'native_version':native,'crate_sha256':'a'*64,'source_header_sha256':'b'*64}
        row['osv'].update(checked=3,total=3)
        row['signer_notices']={'index_sha256':'c'*64,'registry_packages':2,'notice_files':2,'notice_bytes':10,'notice_gaps':[],'distribution_approved':False}
        gate.validate(row,'signer',REVISION,require_signer_native=True)
        for fault in ({'registry_packages':1},{'notice_gaps':['unobserved-1']}):
            with self.subTest(fault=fault):
                altered=copy.deepcopy(row);altered['signer_notices'].update(fault)
                with self.assertRaises(ValueError):gate.validate(altered,'signer',REVISION,require_signer_native=True)

    def test_coverage_counts_do_not_accept_ambiguous_package_identity(self):
        for extra in ([['PyPI','curl-cffi','0.17.0'],['PyPI','curl_cffi','0.17.0']],
                      [['PyPI','curl-cffi','0.17.0'],['PyPI','curl-cffi','0.18.0']],
                      [['Debian:12','fixture','1']],
                      [['Debian:13','unobserved','1']],
                      [['unknown','fixture','1']]):
            with self.subTest(extra=extra):
                row=report('recorder')
                row['public_package_versions']+=extra
                row['osv'].update(checked=len(row['public_package_versions']),total=len(row['public_package_versions']))
                with self.assertRaises(ValueError):gate.validate(row,'recorder',REVISION)
        row=report('signer')
        row['public_package_versions'] += [['crates.io','fixture','1'],['crates.io','fixture','2']]
        row['osv'].update(checked=3,total=3)
        gate.validate(row,'signer',REVISION)

    def test_duplicate_json_keys_and_duplicate_package_rows_rejected(self):
        path = self.actual / 'egress-inventory.json'
        path.write_text('{"schema":1,"schema":1}')
        with self.assertRaisesRegex(ValueError, 'Duplicate JSON'):
            self.compare()
        row = report('egress')
        row['public_package_versions'] *= 2
        self.write(self.actual, row)
        with self.assertRaisesRegex(ValueError, 'Duplicate public package'):
            self.compare()

    def test_nonfinite_and_nonregular_inventory_rejected(self):
        path = self.actual / 'egress-inventory.json'
        for raw in (b'{"value":NaN}', b'{"value":Infinity}', b'{"value":1e999}'):
            path.write_bytes(raw)
            with self.assertRaises(ValueError):
                gate.read_json(path)
        path.unlink()
        target = self.reviewed / 'egress-inventory.json'
        try:
            path.symlink_to(target)
        except (OSError, NotImplementedError):
            return
        with self.assertRaises(ValueError):
            gate.read_json(path)

    def test_new_publication_requires_native_versions_extensions_and_mapped_libraries(self):
        with self.assertRaisesRegex(ValueError,'native artifact'):
            gate.load_bundle(self.reviewed,REVISION,require_native=True)
        for kind in ('recorder','ingress','egress'):
            row=report(kind)
            keys=('python','ssl_extension','sqlite_extension','zlib_extension')
            versions={'python':'3.12.16','python_ssl':'OpenSSL 3.5.10','python_sqlite':'3.46.1','python_zlib':'1.3.1'}
            if kind=='recorder':
                keys+=('curl_cffi_extension','lxml_etree_extension')
                versions.update(curl_cffi='libcurl/8.23.0 zstd/1.5.7',lxml_libxml='2.14.6',lxml_libxslt='1.1.43')
            row['native_runtime_versions']=versions
            row['native_runtime_file_sha256']={k:'a'*64 for k in keys}
            row['native_linked_library_sha256']={k:'b'*64 for k in ('libc','libcrypto','libssl','libpython','libsqlite3','libz')}
            self.write(self.reviewed,row);self.write(self.actual,row)
        digest=gate.load_bundle(self.reviewed,REVISION,require_native=True)[1]
        gate.compare(self.reviewed,self.actual,REVISION,digest,require_native=True)
        row=json.loads((self.actual/'recorder-inventory.json').read_text())
        row['native_linked_library_sha256']['libcrypto']='d'*64;self.write(self.actual,row)
        with self.assertRaisesRegex(ValueError,'differs'):
            gate.compare(self.reviewed,self.actual,REVISION,digest,require_native=True)
        del row['native_linked_library_sha256']['libcrypto'];self.write(self.actual,row)
        with self.assertRaisesRegex(ValueError,'mapped native library'):
            gate.compare(self.reviewed,self.actual,REVISION,digest,require_native=True)
