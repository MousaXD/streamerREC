import ssl
import io
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout

from bigo import BigoError
from bigo_recorder import (
    BigoM3U8Parser,
    TLS12Adapter,
    _ProtectedResponse,
    _rank_variants,
    _open_stream,
    _open_best_source,
    _SourceSample,
    _select_sample,
    _write_chunk,
    record,
    main,
)
from unittest.mock import Mock, patch


class DummyResponse:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def iter_content(self, _chunk_size):
        yield from self._chunks


class BigoRecorderTests(unittest.TestCase):
    def test_session_closed_on_startup_failure_and_fresh_capture_after_disconnect(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch('bigo_recorder.Streamlink') as session,patch('bigo_recorder._open_best_source',side_effect=OSError('startup')):
                with self.assertRaisesRegex(OSError,'startup'):
                    record('https://example.invalid/live',root/'startup.ts')
                session.return_value.http.close.assert_called_once()
                self.assertFalse((root/'startup.ts').exists())
            chunk=b'\x47'*65536
            for name,tail in [('partial',OSError('disconnect')),('fresh',b'')]:
                reader=Mock()
                reader.read.side_effect=[chunk]*64+[tail]
                with patch('bigo_recorder.Streamlink') as session,patch('bigo_recorder._open_best_source',return_value=reader),redirect_stdout(io.StringIO()):
                    if name=='partial':
                        with self.assertRaisesRegex(OSError,'disconnect'):
                            record('https://example.invalid/live',root/(name+'.ts'))
                    else:
                        self.assertEqual(record('https://example.invalid/live',root/(name+'.ts')),0)
                    reader.close.assert_called_once()
                    session.return_value.http.close.assert_called_once()
                self.assertEqual((root/(name+'.ts')).read_bytes(),chunk*64)
            self.assertEqual((root/'partial.ts').read_bytes(),chunk*64)

    def test_short_writes_are_completed_or_fail_explicitly(self):
        writer=Mock()
        writer.write.side_effect=[2,3]
        _write_chunk(writer,b'abcde')
        self.assertEqual([bytes(c.args[0]) for c in writer.write.call_args_list],[b'abcde',b'cde'])
        writer.write.side_effect=[0]
        with self.assertRaises(OSError):_write_chunk(writer,b'abc')

    def test_existing_destination_is_never_truncated_or_opened(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'existing.ts'
            path.write_bytes(b'prior recording')
            with patch('bigo_recorder.Streamlink') as session:
                with self.assertRaises(FileExistsError):record('https://example.invalid/live',path)
                session.assert_not_called()
            self.assertEqual(path.read_bytes(),b'prior recording')

    def test_destination_race_retains_existing_bytes_and_closes_reader(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'race.ts'
            reader=Mock()
            def open_source(*args):
                path.write_bytes(b'other recording')
                return reader
            with patch('bigo_recorder.Streamlink'),patch('bigo_recorder._open_best_source',side_effect=open_source),redirect_stdout(io.StringIO()) as logs:
                with self.assertRaises(FileExistsError):record('https://example.invalid/live',path)
            self.assertNotIn('[BIGO] capture-opened',logs.getvalue())
            self.assertEqual(path.read_bytes(),b'other recording')
            reader.close.assert_called_once()
            reader.read.assert_not_called()

    def test_capture_opened_marker_requires_ownership_and_precedes_first_read(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'new.ts'
            reader=Mock()
            logs=io.StringIO()
            chunks=iter((b'first media bytes',b''))
            def read(*args):
                self.assertTrue(path.is_file())
                self.assertEqual(logs.getvalue().splitlines(),['[BIGO] capture-opened'])
                return next(chunks)
            reader.read.side_effect=read
            with patch('bigo_recorder.Streamlink'),patch('bigo_recorder._open_best_source',return_value=reader),redirect_stdout(logs):
                self.assertEqual(record('https://example.invalid/live',path),0)
            self.assertEqual(path.read_bytes(),b'first media bytes')
            self.assertEqual(logs.getvalue().count('[BIGO] capture-opened'),1)
            reader.close.assert_called_once()

    def test_cli_does_not_log_signed_urls_in_exception_messages(self):
        with patch('sys.argv',['bigo_recorder','--url','https://example.invalid/live','--output','fixture.ts']),patch('bigo_recorder.record',side_effect=OSError('https://example.invalid/live?token=private-fixture')),redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(),1)
        self.assertNotIn('private-fixture',err.getvalue())
        self.assertIn('OSError',err.getvalue())

    def test_child_evidence_precedes_first_media_read_and_marker(self):
        from capture_evidence import read_open_evidence
        with tempfile.TemporaryDirectory() as d:
            path=Path(d).resolve()/'new.ts'; nonce='a'*32
            info=path.parent.stat(); workspace=[info.st_dev,info.st_ino]
            reader=Mock(); chunks=iter((b'fixture',b''))
            def read(*args):
                self.assertIsNotNone(read_open_evidence(path,nonce,workspace))
                return next(chunks)
            reader.read.side_effect=read
            with patch('bigo_recorder.Streamlink'),patch('bigo_recorder._open_best_source',return_value=reader),redirect_stdout(io.StringIO()):
                self.assertEqual(record('https://example.invalid/live',path,ownership_nonce=nonce),0)
            self.assertEqual(path.read_bytes(),b'fixture')

    def test_evidence_failure_does_not_read_media_or_emit_marker(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d).resolve()/'new.ts'; reader=Mock()
            with patch('bigo_recorder.Streamlink'),patch('bigo_recorder._open_best_source',return_value=reader),patch('bigo_recorder.write_open_evidence',side_effect=OSError('fixture')),redirect_stdout(io.StringIO()) as logs:
                with self.assertRaises(OSError):record('https://example.invalid/live',path,ownership_nonce='a'*32)
            self.assertNotIn('[BIGO] capture-opened',logs.getvalue())
            reader.read.assert_not_called()
            reader.close.assert_called_once()

    def test_separate_sources_skip_failed_candidate_and_keep_probe_bytes(self):
        reader = Mock()
        reader.read.return_value = b"remaining"
        sample = _SourceSample(reader, b"initial", 720, 1280, 2000000)
        with patch("bigo_recorder._open_stream", side_effect=[OSError("private URL"), reader]), patch("bigo_recorder._sample_source", return_value=sample):
            selected = _open_best_source(Mock(), ["https://example.invalid/a.m3u8", "https://example.invalid/b.m3u8"], "best")
        self.assertIs(selected, sample)
        self.assertEqual(selected.read(3), b"ini")
        self.assertEqual(selected.read(10), b"tial")
        self.assertEqual(selected.read(10), b"remaining")

    def test_explicit_refusal_does_not_switch_advertised_source_or_rendition(self):
        from bigo_recorder import BigoAccessRefused
        from streamlink.exceptions import StreamError
        reader=Mock()
        with patch("bigo_recorder._open_stream",side_effect=[StreamError("HTTP Error 429 https://example.invalid/?token=fixture"),reader]) as open_stream:
            with self.assertRaisesRegex(BigoAccessRefused,"^HTTP Error 429$"):
                _open_best_source(Mock(),["https://example.invalid/a","https://example.invalid/b"],"best")
            self.assertEqual(open_stream.call_count,1)
        first,second=Mock(),Mock()
        first.open.side_effect=StreamError("HTTP Error 403")
        with patch("bigo_recorder.BigoHLSStream.parse_variant_playlist",return_value={"720p|1000k":first,"360p|500k":second}):
            with self.assertRaises(BigoAccessRefused):_open_stream(Mock(),"https://example.invalid/a","best")
            second.open.assert_not_called()

    def test_streamlink_logged_failures_are_sanitized_even_when_reader_swallows_error(self):
        import logging
        def capture(*args):
            logging.getLogger('streamlink.stream.hls').error('HTTP Error 403 https://example.invalid/?token=fixture')
            logging.getLogger('streamlink.stream.hls').warning('signed URL fixture-secret')
            return 0
        with patch('sys.argv',['bigo_recorder','--url','https://example.invalid/live','--output','fixture.ts']),patch('bigo_recorder.record',side_effect=capture),redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(),0)
        self.assertEqual(err.getvalue().splitlines(),['[BIGO] HTTP Error 403','[BIGO] HLS request or stream warning (details omitted)'])

    def test_streamlink_warning_flood_is_bounded_and_distinct_refusals_survive(self):
        import logging
        from bigo_recorder import _SafeStreamlinkDiagnostics
        handler=_SafeStreamlinkDiagnostics(logging.WARNING)
        def emit(message):
            handler.handle(logging.LogRecord('streamlink.stream.hls',logging.WARNING,'fixture',1,message,(),None))
        with redirect_stderr(io.StringIO()) as err,patch('bigo_recorder.time.monotonic',return_value=100) as clock:
            for _ in range(2000):
                emit('signed URL fixture-secret')
                emit('HTTP Error 403 fixture-secret')
            for status in (401,407,429,451):emit(f'HTTP Error {status} fixture-secret')
            clock.return_value=104.99;emit('HTTP Error 429 fixture-secret');emit('other warning fixture-secret')
            clock.return_value=105;emit('HTTP Error 429 fixture-secret');emit('other warning fixture-secret')
        lines=err.getvalue().splitlines()
        self.assertEqual(len(lines),8)
        self.assertEqual(lines.count('[BIGO] HTTP Error 429'),2)
        self.assertEqual(lines.count('[BIGO] HLS request or stream warning (details omitted)'),2)
        for status in (401,403,407,451):self.assertIn(f'[BIGO] HTTP Error {status}',lines)
        self.assertNotIn('fixture-secret',err.getvalue())

    def test_refusal_cli_diagnostic_contains_status_not_url(self):
        with patch('sys.argv',['bigo_recorder','--url','https://example.invalid/live','--output','fixture.ts']),patch('bigo_recorder.record',side_effect=OSError('HTTP Error 429 https://example.invalid/?token=fixture')),redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(),1)
        self.assertEqual(err.getvalue().strip(),'[BIGO] recorder error: HTTP Error 429')

    def test_cross_source_quality_ranking(self):
        low = _SourceSample(Mock(), b"x", 360, 640, 700000)
        high = _SourceSample(Mock(), b"x", 1080, 1920, 3000000)
        unknown = _SourceSample(Mock(), b"x")
        same = _SourceSample(Mock(), b"x", 1920, 1080, 5000000)
        samples = [unknown, high, low, same]
        self.assertIs(_select_sample(samples, "best"), same)
        self.assertIs(_select_sample(samples, "1080p"), same)
        self.assertIs(_select_sample(samples, "720p"), low)
        self.assertIs(_select_sample(samples, "worst"), low)
        self.assertIs(_select_sample(samples, "240p"), low)
        self.assertIs(_select_sample([unknown], "best"), unknown)

    def test_quality_ranking_prefers_resolution_then_bitrate(self):
        streams = dict.fromkeys(("360p|500k", "720p|2000k", "720p|3000k", "1080p|4000k", "540p|1000k"))
        self.assertEqual(_rank_variants(streams, "best")[0], "1080p|4000k")
        self.assertEqual(_rank_variants(streams, "720p")[:2], ["720p|3000k", "720p|2000k"])
        self.assertEqual(_rank_variants(streams, "480p"), ["360p|500k"])
        self.assertEqual(_rank_variants(streams, "worst")[0], "360p|500k")
        self.assertEqual(_rank_variants({"None|500k": None, "None|1000k": None}, "best")[0], "None|1000k")

    def test_unavailable_highest_rendition_tries_next(self):
        high, low = Mock(), Mock()
        high.open.side_effect = OSError("unavailable")
        with patch("bigo_recorder.BigoHLSStream.parse_variant_playlist", return_value={"720p|2000k": high, "540p|1000k": low}):
            self.assertIs(_open_stream(Mock(), "https://cdn.example.invalid/master.m3u8", "best"), low.open.return_value)
        high.open.assert_called_once()
        low.open.assert_called_once()

    def test_tls_adapter_caps_media_at_tls12(self):
        context = TLS12Adapter().get_ssl_context()
        self.assertEqual(context.maximum_version, ssl.TLSVersion.TLSv1_2)

    def test_parser_attaches_web_protection_seed_to_segment(self):
        parser = BigoM3U8Parser("https://cdn.example.invalid/live/")
        playlist = parser.parse(
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:6\n"
            "#EXT-X-MEDIA-SEQUENCE:1\n"
            "#EXT-X-BIGO-WEB-PROTECTION:VERSION=1,SEED=2239971888\n"
            "#EXTINF:6,\n"
            "segment1.ts\n"
        )
        self.assertEqual(len(playlist.segments), 1)
        self.assertEqual(playlist.segments[0].seed, 2239971888)

    def test_protected_response_handles_split_http_chunks(self):
        protected = bytearray(376)
        protected[:16] = bytes.fromhex("ccf42fbfdc1217ee518d9c76139d5ba6")
        response = DummyResponse([
            bytes(protected[:73]),
            bytes(protected[73:241]),
            bytes(protected[241:]) + b"tail",
        ])

        output = b"".join(_ProtectedResponse(response, 2239971888).iter_content(8192))
        self.assertEqual(output[:16], bytes.fromhex("474000100000b00d0001c100000001f0"))
        self.assertTrue(output.endswith(b"tail"))

    def test_unprotected_response_is_passthrough(self):
        response = DummyResponse([b"abc", b"def"])
        output = b"".join(_ProtectedResponse(response, None).iter_content(8192))
        self.assertEqual(output, b"abcdef")

    def test_truncated_protected_segment_fails_closed(self):
        response = DummyResponse([b"x" * 375])
        with self.assertRaises(BigoError):
            b"".join(_ProtectedResponse(response, 1).iter_content(8192))


if __name__ == "__main__":
    unittest.main()
