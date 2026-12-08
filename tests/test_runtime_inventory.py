"""Offline acceptance tests for exact-image and package advisory evidence."""
import json
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import audit_runtime_inventory as audit


class RuntimeInventoryTests(unittest.TestCase):
    def test_dpkg_source_versions_deduplicate_binary_packages(self):
        rows = ('ii \tlibssl3t64:amd64\t3.5.10-1+b1\topenssl\t3.5.10-1\n'
                'ii \topenssl\t3.5.10-1\topenssl\t3.5.10-1\n'
                'rc \told\t1\told\t1\n')
        binaries, queries = audit.debian_inventory('ID=debian\nVERSION_ID="13"\n', rows)
        self.assertEqual(len(binaries), 2)
        self.assertEqual(queries, {('Debian:13', 'openssl', '3.5.10-1')})
        with self.assertRaises(ValueError):
            audit.debian_inventory('ID=other\nVERSION_ID=13\n', rows)

    def test_python_inventory_verifies_lock_and_includes_extra_installed_packages(self):
        installed = json.dumps([['Fast_API', '1.0'], ['pip', '2.0']])
        self.assertEqual(audit.python_inventory(installed, 'fast-api==1.0 \\\n'),
                         {('PyPI', 'fast-api', '1.0'), ('PyPI', 'pip', '2.0')})
        for lock in ('fast-api==2.0', 'missing==1.0', ''):
            with self.subTest(lock=lock), self.assertRaises(ValueError):
                audit.python_inventory(installed, lock)
        self.assertEqual(audit.python_inventory(installed),
                         {('PyPI', 'fast-api', '1.0'), ('PyPI', 'pip', '2.0')})
        with self.assertRaises(ValueError):
            audit.python_inventory(json.dumps([['pip', '1'], ['PIP', '2']]))
        extra = json.dumps([['uvicorn', '0.54.0'], ['pip', '26.3']])
        self.assertEqual(audit.python_inventory(extra, 'uvicorn[standard]==0.54.0 \\\n'),
                         {('PyPI', 'uvicorn', '0.54.0'), ('PyPI', 'pip', '26.3')})
        with self.assertRaises(ValueError):
            audit.python_inventory(installed, 'fast-api==1.0\nuvicorn[standard]==0.54.0')
        with self.assertRaises(ValueError):
            audit.python_inventory(extra, 'uvicorn[standard]==0.54.0\nuvicorn==0.53.0')

    def test_duplicate_normalized_distribution_identity_is_ambiguous(self):
        for rows in ([['curl_cffi','0.17.0'],['curl-cffi','0.17.0']],
                     [['pip','26.3'],['pip','26.3']]):
            with self.subTest(rows=rows),self.assertRaisesRegex(ValueError,'installed Python'):
                audit.python_inventory(json.dumps(rows))

    def test_proxy_inventory_verifies_exact_source_and_observes_unlocked_python_extras(self):
        revision = 'a' * 40
        identity = 'sha256:' + '1' * 64
        content = b'synthetic committed proxy source'
        for kind, source, destination in (
            ('ingress', 'ingress.py', '/app/ingress.py'),
            ('egress', 'squid.conf', '/etc/squid/squid.conf'),
        ):
            expected = {destination: hashlib.sha256(content).hexdigest()}
            with self.subTest(kind=kind), \
                    patch.object(audit.images, 'revision', return_value=revision), \
                    patch.object(audit.images, 'git', return_value=revision.encode()), \
                    patch.object(audit.images, 'source', return_value=content) as read, \
                    patch.object(audit, 'immutable_id', return_value=identity), \
                    patch.object(audit, 'in_image', side_effect=[
                        'ID=debian\nVERSION_ID="13"\n',
                        'ii \tlibzstd1:amd64\t1\tlibzstd\t1\n',
                        json.dumps([['pip', '26.3']]),
                    ]), patch.object(audit, 'native_python_inventory', return_value={'python': '3.12.16'}) as native, \
                    patch.object(audit, 'native_python_file_inventory', return_value={'python': '1' * 64}) as native_files, \
                    patch.object(audit, 'native_linked_library_inventory', return_value={'libc': '2' * 64}) as linked, \
                    patch.object(audit, 'digest_files', return_value=expected) as digest:
                report = audit.inspect(kind, identity, revision)
                read.assert_called_once_with(revision, source)
                digest.assert_called_once_with(identity, [destination])
                self.assertEqual(report['verified_file_sha256'], expected)
                self.assertEqual(report['public_package_versions'],
                                 [('Debian:13', 'libzstd', '1'), ('PyPI', 'pip', '26.3')])
                self.assertFalse(report['osv']['complete'])
                native.assert_called_once_with(identity)
                self.assertEqual(report['native_runtime_versions'], {'python': '3.12.16'})
                native_files.assert_called_once_with(identity)
                self.assertEqual(report['native_runtime_file_sha256'], {'python': '1' * 64})
                linked.assert_called_once_with(identity)
                self.assertEqual(report['native_linked_library_sha256'], {'libc': '2' * 64})
            with self.subTest(kind=kind, wrong_hash=True), \
                    patch.object(audit.images, 'revision', return_value=revision), \
                    patch.object(audit.images, 'git', return_value=revision.encode()), \
                    patch.object(audit.images, 'source', return_value=content), \
                    patch.object(audit, 'immutable_id', return_value=identity), \
                    patch.object(audit, 'in_image', side_effect=[
                        'ID=debian\nVERSION_ID="13"\n',
                        'ii \tlibzstd1:amd64\t1\tlibzstd\t1\n',
                    ]), patch.object(audit, 'digest_files', return_value={destination: 'b' * 64}):
                with self.assertRaisesRegex(ValueError, 'Proxy image source differs'):
                    audit.inspect(kind, identity, revision)

    def test_partial_advisory_response_is_not_reported_as_complete(self):
        queries = [('PyPI', f'fixture-{i:02}', '1') for i in range(51)]
        responses = iter([{'results': [{'vulns': [{'id': 'FIXTURE-1'}]}] + [{}] * 49},
                          {'results': []}])
        report = audit.osv_query(queries, fetch=lambda _: next(responses))
        self.assertEqual((report['checked'], report['total'], report['complete']), (50, 51, False))
        self.assertEqual(report['matches'][0]['advisories'], ['FIXTURE-1'])
        for response in ({'results': [{'vulns': [{'id': 'bad\nlog'}]}]}, {'results': [None]}):
            self.assertFalse(audit.osv_query(queries[:1], fetch=lambda _: response)['complete'])
        complete = audit.osv_query(queries[:1], fetch=lambda _: {'results': [{}]})
        self.assertTrue(complete['complete']); self.assertEqual(complete['matches'], [])

    def test_error_shaped_advisory_rows_cannot_claim_coverage(self):
        queries=[('PyPI','fixture','1')]
        for response in (
            {'results':[{'error':{'code':429}}]},
            {'results':[{}],'error':{'code':503}},
            {'results':[{'next_page_token':False}]},
            {'results':[{'next_page_token':None}]},
            {'results':[{'vulns':[],'unknown':True}]},
        ):
            with self.subTest(response=response):
                report=audit.osv_query(queries,fetch=lambda _:response)
                self.assertEqual((report['checked'],report['complete']),(0,False))
        self.assertTrue(audit.osv_query(queries,fetch=lambda _: {'results':[{'next_page_token':'','vulns':[]}]})['complete'])

    def test_nested_advisory_error_or_duplicate_identity_refuses_batch(self):
        queries=[('PyPI','fixture','1')]
        for vulns in ([{'id':'FIXTURE-1','error':{'code':503}}],[{'id':'FIXTURE-1'},{'id':'FIXTURE-1'}]):
            with self.subTest(vulns=vulns):
                row=audit.osv_query(queries,fetch=lambda _: {'results':[{'vulns':vulns}]})
                self.assertEqual((row['checked'],row['complete']),(0,False))
        self.assertTrue(audit.osv_query(queries,fetch=lambda _: {'results':[{'vulns':[{'id':'FIXTURE-1','modified':'2026-01-01T00:00:00Z'}]}]})['complete'])

    def test_transient_advisory_failure_retries_without_double_counting(self):
        from urllib.error import HTTPError
        queries=[('PyPI',f'fixture-{i:02}','1') for i in range(51)]
        calls=[]
        def fetch(batch):
            calls.append(batch)
            if len(calls)==2:
                raise TimeoutError('fixture transient timeout')
            return {'results':[{'vulns':[{'id':'FIXTURE-1'}]}]+[{}]*(len(batch)-1)}
        report=audit.osv_query(queries,fetch=fetch)
        self.assertEqual((report['checked'],report['total'],report['complete']),(51,51,True))
        self.assertEqual(len(report['matches']),2)
        self.assertEqual(calls[1],calls[2])
        for code,count in ((429,3),(403,1)):
            calls.clear()
            def unavailable(batch):
                calls.append(batch)
                raise HTTPError('https://api.osv.dev/v1/querybatch',code,'fixture',None,None)
            report=audit.osv_query(queries,fetch=unavailable)
            self.assertFalse(report['complete'])
            self.assertEqual(report['checked'],0)
            self.assertEqual(len(calls),count)

    def test_advisory_deadline_and_unfinished_page_are_not_complete(self):
        queries = [('PyPI', 'fixture', '1')]
        with patch.object(audit.time, 'monotonic', side_effect=[0, 0, 76]):
            report = audit.osv_query(queries, fetch=lambda _: {'results': [{}]})
        self.assertEqual(report['checked'], 0)
        self.assertFalse(report['complete'])
        report = audit.osv_query(queries, fetch=lambda _: {'results': [{'next_page_token': 'more'}]})
        self.assertFalse(report['complete'])

    def test_advisory_transport_rejects_ambiguous_json_and_redirects(self):
        from unittest.mock import MagicMock
        queries = [('PyPI', 'fixture', '1')]
        for raw in (b'{"results":[{"vulns":[{"id":"A"}],"vulns":[]}]}',
                    b'{"results":[{}],"extra":1e999}',
                    b'{"results":[{}],"extra":NaN}'):
            with self.subTest(raw=raw), patch.object(audit.urllib.request, 'build_opener') as factory:
                response = MagicMock()
                response.__enter__.return_value.read.return_value = raw
                factory.return_value.open.return_value = response
                self.assertFalse(audit.osv_query(queries)['complete'])
                with self.assertRaises(ValueError):
                    factory.call_args.args[0].redirect_request(None, None, 302, None, None, 'https://example.invalid')
        with patch.object(audit.urllib.request, 'build_opener') as factory:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = b'{"results":[{}]}'
            factory.return_value.open.return_value = response
            self.assertTrue(audit.osv_query(queries)['complete'])

    def test_image_identity_and_digest_checks_fail_closed(self):
        identity = 'sha256:' + '1' * 64
        with patch.object(audit, 'command', return_value=identity + '\n') as command:
            self.assertEqual(audit.immutable_id(identity), identity)
            with self.assertRaises(ValueError): audit.immutable_id('streamrec:latest')
            command.assert_called_once()
        with patch.object(audit, 'command', return_value='sha256:' + '2' * 64):
            with self.assertRaises(ValueError): audit.immutable_id(identity)
        with patch.object(audit, 'in_image', return_value='a' * 64 + '  /app/main.py\n'):
            self.assertEqual(audit.digest_files(identity, ['/app/main.py']), {'/app/main.py': 'a' * 64})
            with self.assertRaises(ValueError): audit.digest_files(identity, ['/app/main.py', '/app/index.html'])

    def test_rust_inventory_only_registry_packages(self):
        lock = '''[[package]]
name = "fixture"
version = "0.1.0"
[[package]]
name = "serde_json"
version = "1.0.157"
source = "registry+https://github.com/rust-lang/crates.io-index"
'''
        self.assertEqual(audit.rust_inventory(lock), {('crates.io', 'serde_json', '1.0.157')})

    def test_signer_native_source_checks_actual_archive_and_extracted_header(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); registry=root/'registry';cache=registry/'cache'/'index.crates.io-fixture';cache.mkdir(parents=True)
            headers={'rquickjs-sys':b'#define QJS_VERSION_MAJOR 0\n#define QJS_VERSION_MINOR 18\n#define QJS_VERSION_PATCH 0\n',
                     'aws-lc-sys':b'#define AWSLC_VERSION_NUMBER_STRING "5.12.0"\n'}
            lock='';extracted=[]
            for name,relative in audit.SIGNER_NATIVE_HEADERS.items():
                stem=name+'-1.0.0';raw=headers[name];archive=cache/(stem+'.crate')
                with tarfile.open(archive,'w:gz') as t:
                    member=tarfile.TarInfo(stem+'/'+relative);member.size=len(raw);t.addfile(member,io.BytesIO(raw))
                path=registry/'src'/cache.name/stem/relative;path.parent.mkdir(parents=True);path.write_bytes(raw);extracted.append(path)
                lock+=f'[[package]]\nname="{name}"\nversion="1.0.0"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="{hashlib.sha256(archive.read_bytes()).hexdigest()}"\n'
            def probe(image,exe,*args):
                self.assertEqual(exe,'python3')
                return subprocess.check_output([sys.executable,*args],env={**os.environ,'CARGO_HOME':folder},stderr=subprocess.DEVNULL,timeout=5,text=True)
            with patch.object(audit,'in_image',side_effect=probe):
                result=audit.signer_native_source_inventory('fixture',lock.encode())
                self.assertEqual({k:v['native_version'] for k,v in result.items()},{'rquickjs-sys':'0.18.0','aws-lc-sys':'5.12.0'})
                extracted[0].write_bytes(b'changed')
                with self.assertRaises(subprocess.CalledProcessError):audit.signer_native_source_inventory('fixture',lock.encode())
                extracted[0].write_bytes(headers['rquickjs-sys'])
                next(cache.glob('rquickjs-sys-*.crate')).write_bytes(b'changed')
                with self.assertRaises(subprocess.CalledProcessError):audit.signer_native_source_inventory('fixture',lock.encode())

    def test_signer_notice_index_binds_every_builder_and_runtime_file(self):
        lock=b'[[package]]\nname="fixture"\nversion="1"\nchecksum="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'
        index={'distribution_approved':False,'lock_sha256':hashlib.sha256(lock).hexdigest(),
               'registry_packages':1,'notice_files':1,'notice_bytes':3,'notice_gaps':[],
               'packages':[{'package':'fixture','version':'1','registry_checksum':'a'*64,
                            'files':[{'path':'LICENSE','bytes':3,'sha256':hashlib.sha256(b'MIT').hexdigest()}]}]}
        raw=json.dumps(index)
        def digests(image,paths):
            return {p:hashlib.sha256(raw.encode() if p.endswith('INDEX.json') else b'MIT').hexdigest() for p in paths}
        with patch.object(audit,'in_image',return_value=raw),patch.object(audit,'digest_files',side_effect=digests) as digest:
            result=audit.signer_notice_inventory('builder','runtime',lock)
            self.assertEqual(result['notice_files'],1);self.assertFalse(result['distribution_approved']);self.assertEqual(digest.call_count,2)
        def altered(image,paths):
            result=digests(image,paths)
            if image=='runtime':result[paths[-1]]='0'*64
            return result
        with patch.object(audit,'in_image',return_value=raw),patch.object(audit,'digest_files',side_effect=altered):
            with self.assertRaisesRegex(ValueError,'indexed bytes'):audit.signer_notice_inventory('builder','runtime',lock)
        index['packages'][0]['files'][0]['path']='../foreign'
        with patch.object(audit,'in_image',return_value=json.dumps(index)),patch.object(audit,'digest_files') as digest:
            with self.assertRaisesRegex(ValueError,'notice path'):audit.signer_notice_inventory('builder','runtime',lock)
            digest.assert_not_called()

    def test_signer_notice_index_rejects_missing_native_and_unmarked_empty_rows(self):
        lock=b''.join((f'[[package]]\nname="{name}"\nversion="1"\n'
            'source="registry+https://github.com/rust-lang/crates.io-index"\n'
            f'checksum="{"a"*64}"\n').encode() for name in ('rquickjs-sys','aws-lc-sys','fixture'))
        rows=[{'package':name,'version':'1','registry_checksum':'a'*64,
               'files':[{'path':'LICENSE','bytes':3,'sha256':hashlib.sha256(b'MIT').hexdigest()}]}
              for name in ('rquickjs-sys','aws-lc-sys','fixture')]
        for fault in ('omitted_native','empty_unmarked'):
            selected=[dict(row) for row in rows]
            if fault=='omitted_native':selected.pop(0)
            else:selected[-1]['files']=[]
            count=sum(len(row['files']) for row in selected)
            index={'distribution_approved':False,'lock_sha256':hashlib.sha256(lock).hexdigest(),
                   'registry_packages':len(selected),'notice_files':count,'notice_bytes':3*count,
                   'notice_gaps':[],'packages':selected}
            raw=json.dumps(index)
            def digests(image,paths):
                return {p:hashlib.sha256(raw.encode() if p.endswith('INDEX.json') else b'MIT').hexdigest() for p in paths}
            with self.subTest(fault=fault),patch.object(audit,'in_image',return_value=raw), \
                    patch.object(audit,'digest_files',side_effect=digests):
                with self.assertRaises(ValueError):
                    audit.signer_notice_inventory('builder','runtime',lock)

    def test_native_observations_are_bounded_and_separate_from_package_queries(self):
        identity = 'sha256:' + '1' * 64
        base = {'python': '3.12.16', 'python_ssl': 'OpenSSL 3.5.10 29 Sep 2026',
                'python_sqlite': '3.46.1', 'python_zlib': '1.3.1'}
        recorder = {**base, 'curl_cffi': 'libcurl/8.23.0-IMPERSONATE BoringSSL zlib/1.3.1',
                    'lxml_libxml': '2.14.6', 'lxml_libxslt': '1.1.43'}
        for extended, expected in ((False, base), (True, recorder)):
            with patch.object(audit, 'in_image', return_value=json.dumps(expected)) as probe:
                self.assertEqual(audit.native_python_inventory(identity, recorder=extended), expected)
                self.assertEqual(probe.call_args.args[:4], (identity, 'python', '-B', '-c'))
                self.assertEqual('from curl_cffi import Curl' in probe.call_args.args[4], extended)
        for invalid in ({}, {**base, 'python_ssl': 'bad\nvalue'}, {**base, 'python': '1' * 513},
                        {**base, 'unknown': '1'}):
            with patch.object(audit, 'in_image', return_value=json.dumps(invalid)), self.assertRaises(ValueError):
                audit.native_python_inventory(identity)

    def test_native_artifact_hashes_are_exact_bounded_and_component_labeled(self):
        identity = 'sha256:' + '1' * 64
        base = {k: 'a' * 64 for k in ('python', 'ssl_extension', 'sqlite_extension', 'zlib_extension')}
        recorder = {**base, 'curl_cffi_extension': 'b' * 64, 'lxml_etree_extension': 'c' * 64}
        for extended, expected in ((False, base), (True, recorder)):
            with patch.object(audit, 'in_image', return_value=json.dumps(expected)) as probe:
                self.assertEqual(audit.native_python_file_inventory(identity, recorder=extended), expected)
                self.assertEqual(probe.call_args.args[:4], (identity, 'python', '-B', '-c'))
        for invalid in ({}, {**base, 'python': '/private/path'}, {**base, 'extra': 'a' * 64}):
            with patch.object(audit, 'in_image', return_value=json.dumps(invalid)), self.assertRaises(ValueError):
                audit.native_python_file_inventory(identity)

    def test_mapped_library_identities_are_bounded_and_require_expected_components(self):
        identity='sha256:'+'1'*64
        base={k:'a'*64 for k in ('libc','libcrypto','libssl','libpython','libsqlite3','libz')}
        for expected in (base,{**base,'libzstd':'b'*64}):
            with patch.object(audit,'in_image',return_value=json.dumps(expected)) as probe:
                self.assertEqual(audit.native_linked_library_inventory(identity),expected)
                self.assertIn('/proc/self/maps',probe.call_args.args[4])
        for invalid in ({}, {**base,'libssl':'bad'}, {**base,'private/path':'a'*64},
                        {k:v for k,v in base.items() if k!='libcrypto'}):
            with patch.object(audit,'in_image',return_value=json.dumps(invalid)),self.assertRaises(ValueError):
                audit.native_linked_library_inventory(identity)
