"""Offline transcription regression tests; all media and model stubs are synthetic."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import offline_transcription as adapter


@unittest.skipUnless(adapter._runtime_available(), 'Linux offline toolchain required')
class OfflineTranscriptionTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.media = self.root/'fixture.wav'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi',
                        '-i', 'sine=frequency=440:duration=2', '-ar', '16000',
                        str(self.media)], check=True, timeout=10)
        self.model = self.root/'model.bin'
        self.model.write_bytes(b'synthetic model stub')
        self.cli = self.root/'whisper-stub'

    def stub(self, code):
        self.cli.write_text('#!/usr/bin/env python3\nimport os,sys,pathlib,wave\n'
                            'args=sys.argv\n'
                            'out=pathlib.Path(args[args.index("-of")+1]+".vtt")\n'
                            + code + '\n')
        self.cli.chmod(0o700)
        return str(self.cli), str(self.model)

    def test_real_extraction_and_stub_cues_with_scrubbed_environment(self):
        engine = self.stub(
            'assert "STREAMREC_FIXTURE_PRIVATE" not in os.environ\n'
            'with wave.open(args[args.index("-f")+1]) as f:\n'
            ' assert f.getframerate()==16000 and f.getnchannels()==1\n'
            'out.write_text("WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\nSynthetic cue\\n")')
        with patch.dict(os.environ, {'STREAMREC_FIXTURE_PRIVATE':'synthetic secret'}):
            result = adapter.transcribe_file(self.media, 'en', engine=engine)
        self.assertEqual(result, [{'start':0.,'end':1.,'text':'Synthetic cue'}])
        self.assertTrue(self.media.exists())

    def test_empty_model_and_invalid_paths_not_configured(self):
        self.stub('pass')
        with patch.dict(os.environ, {'STREAMREC_WHISPER_CLI':str(self.cli),
                                    'STREAMREC_WHISPER_MODEL':str(self.model)}):
            self.assertTrue(adapter.configured_engine())
            self.model.write_bytes(b'')
            self.assertIsNone(adapter.configured_engine())
            with self.assertRaisesRegex(RuntimeError, 'not configured'):
                adapter.transcribe_file(self.media)
        self.assertIsNone(adapter._engine_paths(self.cli, self.root))

    def test_media_symlink_and_fifo_rejected_before_spawn(self):
        engine = self.stub('pass')
        linked = self.root/'link.wav'
        linked.symlink_to(self.media)
        fifo = self.root/'fifo.wav'
        os.mkfifo(fifo)
        with patch.object(adapter, '_run') as run:
            for path in (linked, fifo, Path('relative.wav')):
                with self.subTest(path=path), self.assertRaises((ValueError, RuntimeError)):
                    adapter.transcribe_file(path, engine=engine)
            run.assert_not_called()

    def test_header_only_silence_and_bad_subtitles(self):
        self.assertEqual(adapter.transcribe_file(self.media, engine=self.stub('out.write_text("WEBVTT\\n")')), [])
        with self.assertRaisesRegex(RuntimeError, 'Invalid local transcription subtitles'):
            adapter.transcribe_file(self.media, engine=self.stub('out.write_bytes(b"\\xff")'))

    def test_invalid_outputs_do_not_follow_links_or_block_on_fifo(self):
        private = self.root/'private.vtt'
        private.write_text('synthetic fixture')
        for code in (f'out.symlink_to({str(private)!r})',
                     'os.mkfifo(out)',
                     f'os.link({str(private)!r},out)'):
            with self.subTest(code=code), self.assertRaisesRegex(RuntimeError, 'Invalid local transcription output'):
                adapter.transcribe_file(self.media, engine=self.stub(code))
        self.assertEqual(private.read_text(),'synthetic fixture')

    def test_output_limit_is_enforced_by_real_child(self):
        engine = self.stub('out.write_bytes(b"x"*4096)')
        with patch.object(adapter, 'MAX_TRANSCRIPT_BYTES', 128):
            with self.assertRaisesRegex(RuntimeError, 'tool failed'):
                adapter.transcribe_file(self.media, engine=engine)

    def test_probe_output_limit_and_malformed_duration(self):
        fake_probe = self.root/'ffprobe'
        engine = self.stub('raise AssertionError("must not transcribe")')
        for payload in ('x'*4096, '{"format":{"duration":true}}', '{"format":{"duration":"NaN"}}'):
            fake_probe.write_text('#!/usr/bin/env python3\nprint('+repr(payload)+')\n')
            fake_probe.chmod(0o700)
            with self.subTest(payload=payload[:30]), patch.dict(os.environ, {
                    'PATH':str(self.root)+os.pathsep+os.environ.get('PATH',os.defpath)}), patch.object(adapter,'MAX_PROBE_BYTES',128):
                with self.assertRaisesRegex(RuntimeError,'tool failed|four hours'):
                    adapter.transcribe_file(self.media,engine=engine)

    def test_chunk_offsets_use_fresh_workspaces_and_clip_to_chunk_end(self):
        engine = self.stub(
            'assert not out.exists()\n'
            'out.write_text("WEBVTT\\n\\n00:00:00.000 --> 00:00:01.500\\nSynthetic cue\\n")')
        with patch.object(adapter,'CHUNK_SECONDS',1):
            result = adapter.transcribe_file(self.media,engine=engine)
        self.assertEqual(result,[{'start':0.,'end':1.,'text':'Synthetic cue'},
                                 {'start':1.,'end':2.,'text':'Synthetic cue'}])

    def test_source_or_model_change_rejects_results(self):
        for path in (self.media, self.model):
            before = path.stat()
            # Preserve size and mtime: ctime must still detect the mutation.
            code = (f'p=pathlib.Path({str(path)!r}); b=p.read_bytes(); '
                    'p.write_bytes(b); '
                    f'os.utime(p,ns=({before.st_atime_ns},{before.st_mtime_ns})); '
                    'out.write_text("WEBVTT\\n")')
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError,'changed'):
                adapter.transcribe_file(self.media, engine=self.stub(code))

    def test_timeout_kills_process_group_and_discards_diagnostics(self):
        # A child that would otherwise leave an artifact after the parent dies.
        marker = self.root/'late-marker'
        command = [str(self.cli), '-of', str(self.root/'fixture')]
        self.stub('import subprocess,time\n'
                  'subprocess.Popen([sys.executable,"-c",'
                  + repr('import time,pathlib; time.sleep(1); pathlib.Path('+repr(str(marker))+').touch()')
                  + '])\n'
                  'print("synthetic private diagnostics",file=sys.stderr)\n'
                  'time.sleep(10)')
        with self.assertRaisesRegex(RuntimeError,'tool timed out') as error:
            adapter._run(command,folder=self.root,deadline=time.monotonic()+10,
                         timeout=.3,file_limit=1024)
        self.assertNotIn('synthetic private diagnostics', str(error.exception))
        time.sleep(1.1)
        self.assertFalse(marker.exists())

    def test_expired_job_deadline_starts_no_process(self):
        with patch.object(adapter.subprocess,'Popen') as spawn:
            with self.assertRaisesRegex(RuntimeError,'deadline exceeded'):
                adapter._run(['fixture'],folder=self.root,deadline=time.monotonic()-1,
                             timeout=1,file_limit=1024)
            spawn.assert_not_called()
