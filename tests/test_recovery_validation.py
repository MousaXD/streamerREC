import tempfile
import unittest
from pathlib import Path

from recovery import recover_record


class RecoveryValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        self.raw={'id':'r1','status':'completed','filename':'test.mp4','created_at':123,'bytes':100}
        self.ref={'media':'test.mp4','bytes':100,'verified_at':1000}

    def recover(self, raw=None, ref=None):
        return recover_record({'recording':self.raw if raw is None else raw,
                               'ref':self.ref if ref is None else ref},self.root)

    def test_valid_record_does_not_create_or_overwrite_media(self):
        result=self.recover()
        self.assertEqual(result['bytes'],100)
        self.assertFalse(Path(result['filepath']).exists())
        self.assertEqual(list(self.root.iterdir()),[])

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

    def test_nested_media_duration_matches_authoritative_record_duration(self):
        media={'duration_seconds':12.5,'width':1920,'height':1080}
        self.assertEqual(self.recover(raw={**self.raw,'duration_seconds':12.5,'media_metadata':media})['media_metadata'],media)
        for raw in ({**self.raw,'media_metadata':media},
                    {**self.raw,'duration_seconds':12,'media_metadata':media}):
            with self.assertRaises(ValueError):self.recover(raw=raw)
