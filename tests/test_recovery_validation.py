import tempfile
import unittest
import os
import sys
from pathlib import Path
from unittest.mock import patch

from recovery import recover_record, publish_recovered_capture


class RecoveryValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        self.raw={'id':'r1','status':'completed','filename':'test.mp4','created_at':123,'bytes':100}
        self.ref={'media':'test.mp4','bytes':100,'verified_at':1000}

    def recover(self, raw=None, ref=None, **kwargs):
        return recover_record({'recording':self.raw if raw is None else raw,
                               'ref':self.ref if ref is None else ref},self.root,**kwargs)

    def quick_receipt(self):
        return {'media':'test.mp4','bytes':100,'verification_method':'size_and_metadata',
                'destination':'/mnt/fixture','destination_identity':{'device':7,'inode':9},
                'remote_mtime_ns':0,'quick_checked_at':999}

    def test_valid_record_does_not_create_or_overwrite_media(self):
        result=self.recover()
        self.assertEqual(result['bytes'],100)
        self.assertEqual(result['local_removed_at'],1000)
        self.assertNotIn('catalog_recovered_at',result)
        self.assertFalse(Path(result['filepath']).exists())
        self.assertEqual(list(self.root.iterdir()),[])

    def test_quick_recovery_requires_explicit_opt_in_and_no_checksum_claim(self):
        ref=self.quick_receipt()
        with patch('recovery.time.time',return_value=1000):
            for candidate in (ref,{**ref,'verified_at':1000}):
                with self.assertRaises(ValueError):self.recover(ref=candidate)
            with self.assertRaises(ValueError):self.recover(ref=ref,allow_quick=1)
            for candidate in (ref,{**ref,'verified_at':None,'signature':None}):
                result=self.recover(ref=candidate,allow_quick=True)
                self.assertEqual(result['backup'],candidate)
                self.assertEqual(result['catalog_recovered_at'],999)
                self.assertNotIn('local_removed_at',result)
                self.assertFalse(Path(result['filepath']).exists())
                self.assertEqual(list(self.root.iterdir()),[])
            for method in (None,'checksum','other'):
                with self.assertRaises(ValueError):self.recover(ref={**ref,'verification_method':method},allow_quick=True)
            self.assertEqual(self.recover(allow_quick=True)['local_removed_at'],1000)

    def test_quick_recovery_rejects_malformed_evidence(self):
        ref=self.quick_receipt()
        invalid={
            'destination':(None,'fixture:folder','mnt/fixture','/','//mnt/fixture','/mnt//fixture','/mnt/fixture/','/mnt/../fixture','/mnt/./fixture','/mnt/\x00fixture'),
            'destination_identity':(None,[],{}, {'device':True,'inode':9},{'device':7,'inode':9.0},
                                    {'device':-1,'inode':9},{'device':7,'inode':-1},{'device':7,'inode':9,'extra':1}),
            'remote_mtime_ns':(None,-1,True,1.0,'1'),
            'quick_checked_at':(None,0,-1,True,1001,float('inf'),float('nan'),10**5000),
            'verified_at':(0,False,999,float('nan')),
            'signature':([], [100,1,2],False),
        }
        with patch('recovery.time.time',return_value=1000):
            for field,values in invalid.items():
                for value in values:
                    with self.subTest(field=field),self.assertRaises(ValueError):
                        self.recover(ref={**ref,field:value},allow_quick=True)

    def test_quick_recovery_preserves_metadata_and_local_path_validation(self):
        ref=self.quick_receipt()
        with patch('recovery.time.time',return_value=1000):
            for raw in ({**self.raw,'filename':'../test.mp4'},{**self.raw,'bytes':99},
                        {**self.raw,'status':'recording'},{**self.raw,'is_favorite':1}):
                with self.assertRaises(ValueError):self.recover(raw=raw,ref=ref,allow_quick=True)
            target=self.root/'_recovered'/'r1'/'test.mp4'
            target.parent.mkdir(parents=True)
            target.write_bytes(b'preserve')
            with self.assertRaises(ValueError):self.recover(ref=ref,allow_quick=True)
            self.assertEqual(target.read_bytes(),b'preserve')

    def test_extreme_and_nonfinite_values_fail_as_validation_errors(self):
        for value in (10**5000,float('inf'),float('nan'),True,-1):
            with self.assertRaises(ValueError):self.recover(raw={**self.raw,'created_at':value})
            with self.assertRaises(ValueError):self.recover(raw={**self.raw,'viewer_samples':[{'seconds':value,'viewers':5}]})

    def test_invalid_receipt_and_fractional_size(self):
        for value in (True,100.0,-1,0,10**5000):
            with self.assertRaises(ValueError):self.recover(ref={**self.ref,'bytes':value})
        for value in (None,False,0,float('nan'),10**5000):
            with self.assertRaises(ValueError):self.recover(ref={**self.ref,'verified_at':value})
        with self.assertRaises(ValueError):self.recover(raw={**self.raw,'bytes':100.0})
        for payload in (None,[],{}, {'recording':[],'ref':self.ref}):
            with self.assertRaises(ValueError):recover_record(payload,self.root)

    def test_symlink_recovery_paths_fail_closed(self):
        (self.root/'_recovered').symlink_to(self.root/'_recovered',target_is_directory=True)
        with self.assertRaises(ValueError):self.recover()

    def test_recovery_rejects_regular_file_instead_of_directory(self):
        occupied=self.root/'_recovered'
        occupied.write_bytes(b'preserve')
        with self.assertRaises(ValueError):self.recover()
        self.assertEqual(occupied.read_bytes(),b'preserve')
        occupied.unlink()
        occupied.mkdir()
        (occupied/'r1').write_bytes(b'preserve')
        with self.assertRaises(ValueError):self.recover()

    def test_recovery_rejects_dangling_target(self):
        folder=self.root/'_recovered'/'r1'
        folder.mkdir(parents=True)
        (folder/'test.mp4').symlink_to(folder/'absent.mp4')
        with self.assertRaises(ValueError):self.recover()

    def test_nested_media_duration_matches_authoritative_record_duration(self):
        media={'duration_seconds':12.5,'width':1920,'height':1080}
        self.assertEqual(self.recover(raw={**self.raw,'duration_seconds':12.5,'media_metadata':media})['media_metadata'],media)
        for raw in ({**self.raw,'media_metadata':media},
                    {**self.raw,'duration_seconds':12,'media_metadata':media}):
            with self.assertRaises(ValueError):self.recover(raw=raw)


class RecoveryPublicationTests(unittest.TestCase):
    def setUp(self):
        fixture=tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root=Path(fixture.name).resolve()
        self.workspace=self.root/'.capture-fixture'
        self.workspace.mkdir(mode=0o700)
        self.source=self.workspace/'fixture.mp4'
        self.source.write_bytes(b'verified fixture')
        self.target=self.root/self.source.name
        info=self.source.stat()
        self.identity=[info.st_dev,info.st_ino]

    def publish(self):
        return publish_recovered_capture(self.source,self.identity,self.target)

    def test_publication_and_retry_keep_source_until_commit(self):
        self.assertEqual(self.publish(),len(b'verified fixture'))
        self.assertEqual(self.publish(),len(b'verified fixture'))
        self.assertTrue(self.source.samefile(self.target))
        self.assertEqual(self.target.read_bytes(),b'verified fixture')

    def test_never_adopts_or_overwrites_foreign_destination(self):
        self.target.write_bytes(b'foreign fixture')
        with self.assertRaises(OSError):self.publish()
        self.assertEqual(self.target.read_bytes(),b'foreign fixture')
        self.assertEqual(self.source.read_bytes(),b'verified fixture')

    def test_deterministic_alternate_publication_and_retry(self):
        self.target.write_bytes(b'foreign fixture')
        alternate=self.root/'fixture-recovered.mp4'
        with self.assertRaises(OSError):self.publish()
        for _ in range(2):
            self.assertEqual(publish_recovered_capture(self.source,self.identity,alternate),len(b'verified fixture'))
        self.assertTrue(self.source.samefile(alternate))
        self.assertEqual(self.source.stat().st_nlink,2)
        self.assertEqual(self.target.read_bytes(),b'foreign fixture')
        with self.assertRaises(OSError):self.publish()

    def test_alternate_never_overwrites_foreign_destination(self):
        alternate=self.root/'fixture-recovered.mp4'
        alternate.write_bytes(b'foreign fixture')
        with self.assertRaises(OSError):publish_recovered_capture(self.source,self.identity,alternate)
        self.assertEqual(alternate.read_bytes(),b'foreign fixture')
        self.assertEqual(self.source.stat().st_nlink,1)

    def test_alternate_rejects_wrong_second_link_and_arbitrary_targets(self):
        self.publish()
        alternate=self.root/'fixture-recovered.mp4'
        with self.assertRaises(OSError):publish_recovered_capture(self.source,self.identity,alternate)
        self.assertFalse(alternate.exists())
        for invalid in (self.root/'fixture-recovered-2.mp4',self.workspace/alternate.name):
            with self.assertRaises(ValueError):publish_recovered_capture(self.source,self.identity,invalid)
            self.assertFalse(invalid.exists())

    def test_rejects_linked_source_without_matching_destination(self):
        unrelated=self.root/'unrelated.mp4'
        os.link(self.source,unrelated)
        with self.assertRaises(OSError):self.publish()
        self.assertFalse(self.target.exists())
        self.assertTrue(self.source.samefile(unrelated))

    def test_rejects_symlink_even_when_it_points_to_source(self):
        self.target.symlink_to(self.source)
        with self.assertRaises(OSError):self.publish()
        self.assertTrue(self.target.is_symlink())

    def test_source_replacement_fails_before_publication(self):
        self.source.rename(self.workspace/'original.mp4')
        self.source.write_bytes(b'replaced')
        with self.assertRaises(OSError):self.publish()
        self.assertFalse(self.target.exists())

    def test_publication_binds_reviewed_size_and_workspace(self):
        with self.assertRaises(OSError):
            publish_recovered_capture(self.source,self.identity,self.target,expected_bytes=1)
        with self.assertRaises(OSError):
            publish_recovered_capture(self.source,self.identity,self.target,workspace_identity=[0,0])
        self.assertFalse(self.target.exists())

    def test_source_growth_during_sync_fails_before_link(self):
        def grow(fd):
            with self.source.open('ab') as stream:
                stream.write(b'new bytes')
        with patch('recovery.os.fsync',side_effect=grow):
            with self.assertRaises(OSError):self.publish()
        self.assertFalse(self.target.exists())
        self.assertTrue(self.source.read_bytes().endswith(b'new bytes'))

    @unittest.skipUnless(sys.platform.startswith('linux'),'Linux descriptor linking')
    def test_source_replacement_at_link_does_not_publish_foreign_inode(self):
        link=os.link
        original=self.workspace/'original.mp4'
        def replace_and_link(*args,**kwargs):
            self.source.rename(original)
            self.source.write_bytes(b'foreign')
            return link(*args,**kwargs)
        with patch('recovery.os.link',side_effect=replace_and_link):
            with self.assertRaises(OSError):self.publish()
        self.assertEqual(self.source.read_bytes(),b'foreign')
        self.assertEqual(original.read_bytes(),b'verified fixture')
        if self.target.exists():
            self.assertTrue(self.target.samefile(original))

    @unittest.skipIf(os.name=='nt','Directory fsync is POSIX-only')
    def test_interrupted_directory_sync_leaves_retryable_copy(self):
        with patch('recovery.os.fsync',side_effect=[None,OSError('fixture directory sync failure')]):
            with self.assertRaises(OSError):self.publish()
        self.assertTrue(self.source.samefile(self.target))
        self.assertEqual(self.publish(),len(b'verified fixture'))
