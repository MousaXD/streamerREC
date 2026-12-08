import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from capture_evidence import EVIDENCE_NAME, read_open_evidence
from tiktok_capture import capture, _write_media, validate_stream


class PrivateTikTokEvidenceTests(unittest.TestCase):
    def setUp(self):
        fixture=tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root=Path(fixture.name).resolve()
        self.output=self.root/'capture.flv'
        info=self.root.stat()
        self.workspace=[info.st_dev,info.st_ino]
        self.nonce='a'*32
        self.stream={'type':'http','method':'GET','url':'https://media.example/live','headers':{},'body':None}
        self.response=MagicMock(status_code=200)
        self.session=MagicMock()
        self.session.__enter__.return_value=self.session
        self.session.get.return_value.__enter__.return_value=self.response
        self.response.iter_content.return_value=iter([b'FLV\x01\x05\x00\x00\x00\x09',b'fixture'])

    def run_capture(self):
        with patch('tiktok_capture.requests.Session',return_value=self.session):
            capture(self.stream,self.output,'http://egress:3128',ownership_nonce=self.nonce)

    def test_ambiguous_case_insensitive_headers_rejected_before_network(self):
        self.stream['headers']={'Cookie':'first','cookie':'second'}
        self.assertIsNone(validate_stream(self.stream))
        with self.assertRaisesRegex(ValueError,'Invalid capture handoff'):
            self.run_capture()
        self.session.get.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_partial_stream_preserved_and_transport_closed_on_disconnect(self):
        header=b'FLV\x01\x05\x00\x00\x00\x09'
        chunk=b'x'*8192
        def chunks():
            yield header
            for _ in range(512): yield chunk
            raise OSError('disconnect')
        self.response.iter_content.return_value=chunks()
        with self.assertRaisesRegex(OSError,'disconnect'):
            self.run_capture()
        self.assertEqual(self.output.read_bytes(),header+chunk*512)
        self.session.__exit__.assert_called_once()
        self.session.get.return_value.__exit__.assert_called_once()

    def test_child_proves_inode_before_continuing_media_stream(self):
        def chunks():
            yield b'FLV\x01\x05\x00\x00\x00\x09'
            info=self.output.stat()
            self.assertEqual(read_open_evidence(self.output,self.nonce,self.workspace),[info.st_dev,info.st_ino])
            yield b'fixture'
        self.response.iter_content.return_value=chunks()
        self.run_capture()
        self.assertEqual(self.output.read_bytes(),b'FLV\x01\x05\x00\x00\x00\x09fixture')

    def test_evidence_failure_stops_before_first_media_write(self):
        with patch('tiktok_capture.write_open_evidence',side_effect=OSError('fixture evidence failure')):
            with self.assertRaises(OSError):self.run_capture()
        self.assertEqual(self.output.stat().st_size,0)
        self.assertFalse((self.root/EVIDENCE_NAME).exists())

    def test_existing_output_never_gains_child_evidence(self):
        self.output.write_bytes(b'foreign')
        with self.assertRaises(FileExistsError):self.run_capture()
        self.assertEqual(self.output.read_bytes(),b'foreign')
        self.assertFalse((self.root/EVIDENCE_NAME).exists())

    def test_short_media_writes_are_retried_without_losing_bytes(self):
        data=bytearray()
        target=MagicMock()
        def partial(chunk):
            data.extend(chunk[:2])
            return min(2,len(chunk))
        target.write.side_effect=partial
        _write_media(target,b'fixture')
        self.assertEqual(data,b'fixture')
        self.assertEqual(target.write.call_count,4)

    def test_no_progress_media_write_is_an_error(self):
        target=MagicMock()
        target.write.side_effect=[2,0]
        with self.assertRaisesRegex(OSError,'Incomplete capture media write'):
            _write_media(target,b'fixture')
