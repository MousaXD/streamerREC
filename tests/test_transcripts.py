import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main
import state_store
from recovery import recover_record
from transcript_tools import parse_subtitles,render_vtt,validate_cues

SRT = '1\n00:00:01,000 --> 00:00:02,000\nمرحبا Hello\n\n2\n00:00:03,000 --> 00:00:04,000\n<literal> Goodbye\n'

class SubtitleTests(unittest.TestCase):
    def test_srt_and_vtt(self):
        cues=parse_subtitles(SRT.encode(),10)
        self.assertEqual(cues[0],{'start':1.0,'end':2.0,'text':'مرحبا Hello'})
        self.assertIn('&lt;literal&gt;',render_vtt(cues))
        self.assertEqual(parse_subtitles(b'WEBVTT\n\n00:01.000 --> 00:02.000\nword\n')[0]['text'],'word')

    def test_invalid_cues_rejected(self):
        for payload in (b'not subtitles',b'1\n00:00:03,000 --> 00:00:02,000\nbad',b'x'*(1024*1024+1),b'\xff'):
            with self.assertRaises((ValueError,UnicodeError)):parse_subtitles(payload)
        with self.assertRaises(ValueError):parse_subtitles(SRT.encode(),1)
        with self.assertRaises(ValueError):validate_cues([{'start':0,'end':float('inf'),'text':'x'}])
        with self.assertRaises(ValueError):validate_cues([{'start':0,'end':10**1000,'text':'x'}])

    def test_rounded_timestamps_are_idempotent_and_tiny_cues_rejected(self):
        cues=validate_cues([{'start':1.0004,'end':2,'text':'first'},
                            {'start':1.0001,'end':3,'text':'second'}])
        self.assertEqual(validate_cues(cues),cues)
        self.assertEqual([c['start'] for c in cues],[1.,1.])
        with self.assertRaises(ValueError):
            validate_cues([{'start':1.0001,'end':1.0004,'text':'tiny'}])

    def test_long_vtt_header_and_cue_limit(self):
        payload=b'WEBVTT\n'+b'x\n'*50000+b'\n00:01.000 --> 00:02.000\nfixture\n'
        self.assertEqual(parse_subtitles(payload)[0]['text'],'fixture')
        with patch('transcript_tools.MAX_CUES',2),self.assertRaisesRegex(ValueError,'Too many subtitle cues'):
            parse_subtitles(b'00:01.000 --> 00:02.000\nfixture\n\n'*3)

class TranscriptApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_import_search_recovery_and_private_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);file=root/'fixture.mp4';file.write_bytes(b'fixture')
            rec={'id':'r','status':'completed','filename':file.name,'filepath':str(file),'bytes':7,'created_at':123,
                 'duration_seconds':10,'platform':'TikTok','url':'https://www.tiktok.com/@fixture/live','account_username':'fixture'}
            with patch.object(main,'RECORDINGS_DIR',root),patch.object(main,'STATE_FILE',root/'state.json'),patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{}),patch.object(main,'settings',{}),patch.object(main,'_backup_busy',set()),patch.object(main,'_transcription_busy',set()):
                result=await main.import_transcript('r',main.TranscriptImportRequest(text=SRT))
                self.assertEqual(result['count'],2)
                self.assertEqual((await main.get_transcript('r',q='HELLO'))['total'],1)
                matches=(await main.search_library_transcripts('مرحبا'))['matches']
                self.assertEqual((matches[0]['id'],matches[0]['start']),('r',1))
                self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r']['transcript'],rec['transcript'])
                self.assertNotIn('transcript',main._public_recording(rec))
                self.assertEqual(main._public_recording(rec)['transcript_count'],2)
                payload={'recording':main._backup_metadata(rec),'ref':{'media':file.name,'bytes':7,'verified_at':200}}
                self.assertEqual(recover_record(payload,root)['transcript'],rec['transcript'])
                self.assertIn(b'WEBVTT',(await main.export_transcript('r')).body)
                with patch.object(main,'transcription_status',AsyncMock(return_value={'configured':False,'busy':False})):
                    with self.assertRaises(main.HTTPException):await main.start_transcription('r',main.TranscriptionRequest())
                with patch.object(main,'transcription_status',AsyncMock(return_value={'configured':True,'busy':False})),patch.object(main,'_space_available',return_value=True),patch.object(main,'_transcription_task',None),patch.object(main,'call_backup',AsyncMock(return_value={'cues':[{'start':2,'end':3,'text':'fixture recognized text'}]})):
                    await main.start_transcription('r',main.TranscriptionRequest(language='ar'))
                    await main._transcription_task
                    self.assertEqual(rec['transcript_status'],'completed')
                    self.assertEqual(rec['transcript_source'],'local_whisper')
                    self.assertEqual(rec['transcript'][0]['text'],'fixture recognized text')
