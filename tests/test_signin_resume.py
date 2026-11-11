"""Jobs that stopped only because Snowflake was signed out re-run after sign-in."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mn import config, db, pipeline, snow, summarize


class SigninResumeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        directory = Path(self.temp.name)
        self.patches = [mock.patch.object(config, 'DATA_DIR', directory),
                        mock.patch.object(config, 'CONFIG_PATH', directory / 'config.json'),
                        mock.patch.object(db, 'DB_PATH', directory / 'meetings.db'),
                        mock.patch.object(pipeline, 'try_zoom'),
                        mock.patch.object(pipeline.overview, 'meeting_finished'),
                        mock.patch.object(summarize, 'export_markdown')]
        for patch in self.patches:
            patch.start()
        db.init()
        while not pipeline.jobs.empty():
            pipeline.jobs.get_nowait()
        pipeline._pending_documents.clear()
        self.mid = db.create_meeting('Sizing sync')
        db.replace_segments(self.mid, 'local', [{'start': 0, 'end': 2, 'speaker': 'Others', 'text': 'hello'}])
        db.update_meeting(self.mid, transcript_source='local')

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def queued(self):
        out = []
        while not pipeline.jobs.empty():
            out.append(pipeline.jobs.get_nowait())
        return out

    def test_old_and_new_signin_errors_wait_then_queue_once_signed_in(self):
        other = db.create_meeting('Broken')
        db.update_meeting(self.mid, status='error', error='Sign in to Snowflake to enable Slack suggestions.')
        db.update_meeting(other, status='error', error='ffmpeg exploded')
        with mock.patch.object(snow, 'has_session', return_value=False):
            self.assertEqual(pipeline.resume_after_signin(), 0)
        self.assertEqual(self.queued(), [])
        with mock.patch.object(snow, 'has_session', return_value=True):
            self.assertEqual(pipeline.resume_after_signin(), 1)
        self.assertEqual(self.queued(), [('resume', self.mid)])

    def test_resume_summarizes_without_retranscribing(self):
        db.update_meeting(self.mid, status='error', error=pipeline.AWAITING_SIGNIN)
        with mock.patch.object(summarize, 'summarize') as run, \
             mock.patch.object(pipeline, '_transcript') as transcript:
            self.assertTrue(pipeline.resume(self.mid))
        run.assert_called_once()
        transcript.assert_not_called()
        m = db.get_meeting(self.mid)
        self.assertEqual((m['status'], m['error']), ('done', None))
        self.assertFalse(pipeline.resume(self.mid))  # not waiting any more

    def test_still_signed_out_goes_back_to_waiting(self):
        db.update_meeting(self.mid, status='error', error=pipeline.AWAITING_SIGNIN)
        with mock.patch.object(summarize, 'summarize', side_effect=snow.SessionRequired('sign in')):
            pipeline.resume(self.mid)
        m = db.get_meeting(self.mid)
        self.assertEqual((m['status'], m['error']), ('error', pipeline.AWAITING_SIGNIN))

    def test_process_marks_signin_failure_as_waiting(self):
        with mock.patch.object(pipeline.audio_retention, 'audio_available', return_value=True), \
             mock.patch.object(pipeline, '_transcript', return_value=[{'start': 0, 'end': 2, 'speaker': 'Others', 'text': 'hi'}]), \
             mock.patch.object(summarize, 'summarize', side_effect=snow.SessionRequired('sign in')):
            pipeline.process(self.mid)
        m = db.get_meeting(self.mid)
        self.assertEqual((m['status'], m['error']), ('error', pipeline.AWAITING_SIGNIN))
        self.assertTrue(db.get_segments(self.mid))

    def test_signed_out_regeneration_is_retried(self):
        pipeline._pending_documents.add(self.mid)
        with mock.patch.object(snow, 'has_session', return_value=True):
            pipeline.resume_after_signin()
        self.assertEqual(self.queued(), [('document', self.mid)])
        self.assertEqual(pipeline._pending_documents, set())


if __name__ == '__main__':
    unittest.main()
