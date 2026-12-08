"""Offline build and release contract tests; no package installation/network."""
import copy
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import fixed_curl_build as build
from scripts import verify_release_evidence as gate
from test_release_evidence import report, REVISION


def receipt():
    return {'schema':1,'python_package':'curl-cffi==0.17.0','native_release':'2.4.2',
            'inputs':{k:d for k,(_,d) in build.PINS.items()},
            'static_sha256':build.NATIVE_SHA256,'wheel_sha256':'b'*64,
            'extension_sha256':'a'*64,'notices':{k:'c'*64 for k in build.NOTICES}}


class FixedCurlBuildTests(unittest.TestCase):
    def test_lock_replaces_only_curl_artifact_and_keeps_other_hashes(self):
        lock=(Path(__file__).resolve().parents[1]/'requirements.lock').read_text()
        with tempfile.TemporaryDirectory() as folder:
            wheel=Path(folder)/build.WHEEL
            result=build.runtime_lock(lock,wheel,'a'*64)
            old=lock.splitlines(keepends=True)
            start=next(i for i,l in enumerate(old) if l.startswith('curl-cffi=='))
            end=start+1
            while old[end].rstrip().endswith('\\'):
                end+=1
            self.assertEqual(result,''.join(old[:start])+wheel.as_uri()+' --hash=sha256:'+'a'*64+'\n'+''.join(old[end+1:]))
            for bad in (lock.replace('curl-cffi==0.17.0','curl-cffi==0.17.1'),
                        lock+'\ncurl_cffi==0.17.0\n',lock.replace('curl-cffi==0.17.0 \\','curl-cffi==0.17.0; python_version > "3" \\')):
                with self.subTest(bad=bad[:40]),self.assertRaises(ValueError):
                    build.runtime_lock(bad,wheel,'a'*64)

    def test_native_notices_require_all_exact_named_regular_members(self):
        def archive(names):
            raw=io.BytesIO()
            with tarfile.open(fileobj=raw,mode='w:gz') as t:
                for n in names:
                    data=b'fixture license'
                    member=tarfile.TarInfo(n);member.size=len(data)
                    t.addfile(member,io.BytesIO(data))
            return raw.getvalue()
        self.assertEqual(set(build.native_notices(archive(sorted(build.NOTICES)))),build.NOTICES)
        names=sorted(build.NOTICES)
        for bad in (names[:-1],names+[names[0]]):
            with self.assertRaises(ValueError):build.native_notices(archive(bad))

    def test_provenance_binds_native_source_build_tool_notices_and_binary(self):
        r=receipt();build.validate_receipt(r,'a'*64)
        for change in ({'native_release':'2.3.1'},{'extension_sha256':'d'*64},
                       {'inputs':{**r['inputs'],'native':'d'*64}},{'notices':{}},
                       {'schema':True},{'wheel_sha256':int('1'*64)}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                build.validate_receipt({**r,**change},'a'*64)

    def test_fixed_release_gate_requires_actual_build_receipt(self):
        row=report('recorder')
        row['native_runtime_versions']={'python':'3.12.16','python_ssl':'OpenSSL 3.5.10',
            'python_sqlite':'3.46.1','python_zlib':'1.3.1','curl_cffi':'libcurl/8.23.0-IMPERSONATE zstd/1.6.0',
            'lxml_libxml':'2.14.6','lxml_libxslt':'1.1.43'}
        row['native_runtime_file_sha256']={k:'a'*64 for k in ('python','ssl_extension',
            'sqlite_extension','zlib_extension','curl_cffi_extension','lxml_etree_extension')}
        source='713c47affd7394cdf9ad97cbae1eb9603df60f954fd19abce89f2ddcd9c7cfa4'
        row['verified_file_sha256'].update({'/app/curl_content_policy.py':'a'*64,
            '/app/fixed_curl_build.py':'b'*64,'/app/fixed_curl_inputs.py':'b'*64,
            '/usr/local/lib/python3.12/site-packages/curl_cffi/requests/utils.py':source})
        row['curl_content_policy']={'policy':'identity-only-v3','checks':33,'source_sha256':source}
        row['curl_native_zstd']={'schema':1,'version_number':10600,'extension_sha256':'a'*64,
            'symbol_owner':'curl_cffi_extension','impersonation_exported':True}
        with self.assertRaises(ValueError):
            gate.validate(row,'recorder',REVISION,require_fixed_native_zstd=True)
        row['curl_build_provenance']=receipt()
        gate.validate(row,'recorder',REVISION,require_fixed_native_zstd=True)
        for fault in ('missing-source','wrong-extension','old-decoder'):
            altered=copy.deepcopy(row)
            if fault=='missing-source':del altered['verified_file_sha256']['/app/fixed_curl_inputs.py']
            elif fault=='wrong-extension':altered['curl_build_provenance']['extension_sha256']='e'*64
            else:
                altered['curl_native_zstd']['version_number']=10507
                altered['native_runtime_versions']['curl_cffi']=altered['native_runtime_versions']['curl_cffi'].replace('1.6.0','1.5.7')
            with self.subTest(fault=fault),self.assertRaises(ValueError):
                gate.validate(altered,'recorder',REVISION,require_fixed_native_zstd=True)

    def test_install_refuses_changed_wheel_before_pip(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            r=receipt()
            import json
            (root/build.RECEIPT).write_text(json.dumps(r))
            with patch.object(build,'check_platform'),patch.object(build,'wheel_identity',return_value=('e'*64,'a'*64)),patch.object(build.subprocess,'run') as run:
                with self.assertRaisesRegex(ValueError,'Wheel digest'):
                    build.install(root,root/'lock',root/'result')
                run.assert_not_called()


if __name__=='__main__':
    unittest.main()
