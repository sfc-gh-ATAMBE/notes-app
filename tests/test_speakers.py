"""Synthetic attribution/occurrence fixtures only: no provider content, DB or models."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, Mock

from mn import config, db, live, postmeeting, snow, speakers, summarize, transcribe, pipeline


class EvidenceTest(unittest.TestCase):
    def test_channels_do_not_follow_changed_names(self):
        mic = speakers.local({'start': 1, 'end': 2, 'speaker': 'Others', 'text': 'same echo words'}, 'mic')
        system = speakers.local({'start': 1, 'end': 2, 'speaker': 'Alice', 'text': 'same echo words'}, 'system')
        output = transcribe.finalize([mic, system], {'my_names': ['Me']})
        self.assertEqual(output, [system])
        self.assertEqual(speakers.label(mic), 'Microphone (identity unknown)')
        self.assertIsNone(system['speaker_id'])

    def test_live_echo_uses_channel_not_named_label(self):
        session = live.LiveSession.__new__(live.LiveSession)
        session.base, session.mid, session.names = 0, 'fixture', ['Me']
        track = live.TrackState('mic', 'Alice', Path('unused'), 0)
        with patch.object(db, 'get_segments', return_value=[{'audio_channel': 'system', 'speaker': 'Bob',
                 'start_s': 1, 'end_s': 2, 'text': 'same echo words'}]), patch.object(db, 'append_segments') as append:
            session._commit(track, [{'start': 1, 'end': 2, 'speaker': 'Alice', 'text': 'same echo words'}])
        self.assertEqual(append.call_args.args[2], [])

    def test_guests_duplicate_names_overlap_and_negative_clock(self):
        output = postmeeting.zoom_segments([('00:00:01', '00:00:03', 'Guest: hi'),
                  ('00:00:02', '00:00:04', 'Alex: overlapping'), ('00:00:03', '00:00:05', 'Alex: again'),
                  ('00:00:04', '00:00:06', 'unlabeled')], recording_start=100, local_start=102,
                  local_end=120, occurrence='123', snapshot='version')
        self.assertEqual([s['speaker'] for s in output], ['Guest', 'Alex', 'Alex', 'Unknown'])
        self.assertEqual(output[0]['start'], -1)
        self.assertTrue(all(s['speaker_id'] is None and s['speaker_confidence'] is None for s in output))
        self.assertEqual(output[0]['speaker_evidence']['provider_start'], 1)

    def test_malformed_clocks_never_default_to_zero(self):
        for value in ('bad', '00:90:00', None, True, float('nan')):
            with self.subTest(value=value), self.assertRaises(postmeeting.ImportUnavailable):
                postmeeting.seconds(value)
        with self.assertRaises(postmeeting.ImportUnavailable):
            postmeeting.epoch('2026-01-01T12:00:00')

    def test_actual_zoom_schema_does_not_imply_names(self):
        output = postmeeting.recording_resource({'transcripts': [{'timeline': [
            {'ts': '00:00:01', 'end_ts': '00:00:02', 'text': 'Alice: hello', 'display_name': 'Guess'}]}]},
            occurrence='exact-uuid', recording_start='2026-01-01T00:00:00Z',
            local_start='2026-01-01T00:00:00Z', local_end='2026-01-01T01:00:00Z')
        self.assertEqual(output[0]['speaker'], 'Unknown')
        self.assertEqual(output[0]['text'], 'Alice: hello')
        self.assertEqual(output[0]['speaker_provenance'], 'unknown')
        with self.assertRaises(postmeeting.ImportUnavailable):
            postmeeting.recording_resource({}, occurrence='123456789', recording_start=100, local_start=100, local_end=200)

    def test_join_id_only_not_guessed_from_people(self):
        self.assertEqual(speakers.zoom_id('https://snowflake.zoom.us/j/12345678901?pwd=secret'), '12345678901')
        for location in ('Alice 12345678901', 'https://zoom.us.evil/j/12345678901', 'https://user@zoom.us/j/12345678901', 'https://zoom.us:443/j/12345678901'):
            self.assertIsNone(speakers.zoom_id(location))

    def test_self_speech_is_channel_estimate_never_verified_identity(self):
        cfg = {'my_names': ['Alice'], 'my_label': 'Alice'}
        # A participant named like the owner on system audio is not the owner.
        self.assertEqual(summarize.my_speech([{'speaker': 'Others', 'text': 'Alice will do it'}], 'local', cfg)[0], 0)
        # Local captures: the owner's microphone channel is likely-mine evidence (unverified).
        mixed = [{'speaker': 'Alice', 'audio_channel': 'mic', 'text': 'I will send the deck'},
                 {'speaker': 'Others', 'audio_channel': 'system', 'text': 'Great, thanks. ' * 4}]
        words, total, in_person, mine = summarize.my_speech(mixed, 'local', cfg)
        self.assertEqual((words, in_person, mine(mixed[0]), mine(mixed[1])), (5, False, True, False))
        # A microphone carrying nearly all speech picked up the room: no line is attributed.
        room = [{'speaker': 'Alice', 'audio_channel': 'mic', 'text': 'everyone talking here ' * 20}]
        _, _, in_person, mine = summarize.my_speech(room, 'local', cfg)
        self.assertTrue(in_person); self.assertFalse(mine(room[0]))
        # Platform transcripts: provider-reported display name only.
        self.assertGreater(summarize.my_speech([{'speaker': 'Alice', 'text': 'I will do it'}], 'zoom', cfg)[0], 0)
        self.assertEqual(summarize.my_speech([{'speaker': 'Bob', 'text': 'I will do it'}], 'zoom', cfg)[0], 0)
        # Transcript labels shown to models still never claim identity.
        self.assertIn('never', summarize.speaker_guidance([], 'zoom', cfg).lower())
        self.assertIn('identity unknown', summarize.transcript_text([{'start': 0, 'speaker': 'Alice', 'text': 'hello'}]))

    def test_capabilities_do_not_login_or_fabricate_meet(self):
        with patch.object(postmeeting.nova, 'Session') as session:
            self.assertEqual(postmeeting.capabilities()['meet']['status'], 'connector_absent')
            self.assertEqual(postmeeting.capabilities()['zoom_connector']['status'], 'connector_absent')
        session.assert_not_called()


class OccurrenceTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {'zoom_role': 'fixture', 'zoom_transcript_view': 'FIXTURE_DB.ZOOM.TRANSCRIPT_VW'}
        self.conn = Mock()
        self.conn.is_closed.return_value = False
        self.start = datetime.fromtimestamp(100, timezone.utc).replace(tzinfo=None)
        self.patches = [patch.object(config, 'load', return_value=self.cfg), patch.dict(snow._conns, {'fixture': self.conn}, clear=True)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()

    def test_nonoverlap_inventory_budget_and_deadline_reject(self):
        with patch.object(snow, '_query_existing', side_effect=[[( '123456789', self.start, 'snap')],
                [('00:10:00', '00:10:01', 'Alice: unrelated')]]):
            self.assertIsNone(snow.find_zoom_transcript(100, 200, 'title', [], meeting_id='123456789'))
        with patch.object(snow, '_query_existing', return_value=[('123456789', self.start, 'snap')] * 21), \
                self.assertRaisesRegex(postmeeting.ImportUnavailable, 'budget'):
            snow.find_zoom_transcript(100, 200, 'title', [], meeting_id='123456789')
        with patch.object(snow.time, 'monotonic', side_effect=[0, 61]), patch.object(snow, '_query_existing') as query, \
                self.assertRaisesRegex(postmeeting.ImportUnavailable, 'deadline'):
            snow.find_zoom_transcript(100, 200, 'title', [], meeting_id='123456789')
        query.assert_not_called()

    def test_missing_identity_no_query_even_matching_names(self):
        with patch.object(snow, '_query_existing') as query, self.assertRaises(postmeeting.ImportUnavailable):
            snow.find_zoom_transcript(100, 200, 'Exact title', ['Alice'])
        query.assert_not_called()

    def test_no_reconnect(self):
        with patch.dict(snow._conns, {}, clear=True), patch.object(snow, '_conn') as connect, self.assertRaises(snow.SessionRequired):
            snow.find_zoom_transcript(100, 200, 'title', [], meeting_id='123456789')
        connect.assert_not_called()

    def test_unique_occurrence_pinned_snapshot_and_bounds(self):
        with patch.object(snow, '_query_existing', side_effect=[[( '123456789', self.start, 'snap')],
                [('00:00:01', '00:00:03', 'Alex: hi')]]) as query:
            result = snow.find_zoom_transcript(100, 200, 'ignored', ['Guess'], meeting_id='123456789')
        self.assertEqual(result[1][0]['speaker'], 'Alex')
        self.assertEqual(query.call_args_list[1].args[2], ('123456789', self.start, 'snap'))
        self.assertTrue(all('my_lines' not in call.args[1] and 'meeting_topic' not in call.args[1] for call in query.call_args_list))

    def test_ambiguous_overlap_never_selects_nearest(self):
        other = datetime.fromtimestamp(101, timezone.utc).replace(tzinfo=None)
        with patch.object(snow, '_query_existing', side_effect=[[( '123456789', self.start, 'snap'),
                ('123456789', other, 'snap')], [('00:00:01', '00:00:03', 'Alex: hi')],
                [('00:00:01', '00:00:03', 'Alice: hi')]]), self.assertRaisesRegex(postmeeting.ImportUnavailable, 'ambiguous'):
            snow.find_zoom_transcript(100, 200, 'title', ['Alice'], meeting_id='123456789')

    def test_pinned_occurrence_excludes_other_recordings(self):
        other = datetime.fromtimestamp(101, timezone.utc).replace(tzinfo=None)
        with patch.object(snow, '_query_existing', side_effect=[[( '123456789', self.start, 'snap'),
                ('123456789', other, 'snap')], [('00:00:01', '00:00:03', 'Alex: hi')]]) as query:
            self.assertTrue(snow.find_zoom_transcript(100, 200, 'title', [], meeting_id='123456789', recording_start='100.0'))
        self.assertEqual(query.call_count, 2)


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 'fixture.db')]
        for item in self.patches:
            item.start()
        db.init()
        self.mid = db.create_meeting('fixture', start_ts=100, end_ts=200, location='https://zoom.us/j/123456789')
        db.update_meeting(self.mid, status='done', rec_started_at=100, rec_stopped_at=200, transcript_source='local')

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_metadata_roundtrip_and_invalid_write_preserves_existing(self):
        row = speakers.local({'start': 1, 'end': 2, 'speaker': 'Me', 'text': 'hello'}, 'mic')
        db.replace_segments(self.mid, 'local', [row])
        db.init()
        stored = db.get_segments(self.mid, 'local')[0]
        self.assertEqual(stored['audio_channel'], 'mic')
        self.assertIsNone(stored['speaker_confidence'])
        with self.assertRaises(ValueError):
            db.replace_segments(self.mid, 'local', [{**row, 'speaker_confidence': float('nan')}])
        self.assertEqual(db.get_segments(self.mid, 'local')[0], stored)
        db.replace_segments(self.mid, 'local', [{**row, 'text': 'changed'}])
        with db.connect() as con:
            self.assertTrue(con.execute("select 1 from meeting_document_sources where meeting_id=? and kind='transcript'", (self.mid,)).fetchone())

    def test_import_keeps_local_and_forces_review_not_native_summary(self):
        row = speakers.local({'start': 1, 'end': 2, 'speaker': 'Me', 'text': 'original'}, 'mic')
        db.replace_segments(self.mid, 'local', [row])
        local_before = db.get_segments(self.mid, 'local')
        segments = postmeeting.zoom_segments([('00:00:01', '00:00:02', 'Guest: platform')],
            recording_start=100, local_start=100, local_end=200, occurrence='123456789')
        with patch.object(snow, 'find_zoom_transcript', return_value=('123456789', segments)), \
                patch.object(snow, 'find_zoom_summary') as native, patch.object(summarize, 'summarize') as summary, \
                patch.object(summarize, 'export_markdown'), patch.object(pipeline.overview, 'meeting_finished'):
            self.assertTrue(pipeline.try_zoom(self.mid))
            self.assertFalse(pipeline.try_zoom(self.mid))
        self.assertEqual(db.get_segments(self.mid, 'local'), local_before)
        summary.assert_called_once()
        self.assertFalse(summary.call_args.kwargs['automatic'])
        native.assert_not_called()
    def test_api_capabilities_and_busy_import_no_provider(self):
        from fastapi.testclient import TestClient
        from mn import server
        client = TestClient(server.app, base_url='http://127.0.0.1:8787')
        with patch.object(config, 'load', return_value={'port': 8787}), patch.object(postmeeting.nova, 'Session') as session:
            self.assertEqual(client.get('/api/transcripts/capabilities').json()['meet']['status'], 'connector_absent')
            db.update_meeting(self.mid, status='recording')
            with patch.object(pipeline.jobs, 'put') as queue:
                self.assertEqual(client.post(f'/api/meetings/{self.mid}/zoom').status_code, 409)
            queue.assert_not_called()
        session.assert_not_called()

    def test_failed_candidate_can_retry_unchanged_transcript(self):
        segments = postmeeting.zoom_segments([('00:00:01', '00:00:02', 'Guest: platform')],
            recording_start=100, local_start=100, local_end=200, occurrence='123456789')
        with patch.object(snow, 'find_zoom_transcript', return_value=('123456789', segments)), \
                patch.object(summarize, 'summarize', side_effect=[RuntimeError('fixture'), 'summary']) as summary, \
                patch.object(summarize, 'export_markdown'), patch.object(pipeline.overview, 'meeting_finished'):
            with self.assertRaises(RuntimeError):
                pipeline.try_zoom(self.mid)
            self.assertEqual(db.get_meeting(self.mid)['transcript_import_status'], 'imported_candidate_failed_retry_available')
            self.assertTrue(pipeline.try_zoom(self.mid))
            self.assertEqual(summary.call_count, 2)

    def test_changed_meeting_cas_rejects_without_replacing_local(self):
        from mn.workspace import Conflict
        row = speakers.local({'start': 1, 'end': 2, 'speaker': 'Me', 'text': 'original'}, 'mic')
        db.replace_segments(self.mid, 'local', [row])
        with self.assertRaises(Conflict):
            db.replace_segments(self.mid, 'local', [{**row, 'text': 'wrong'}], expected_meeting={'status': 'recording'})
        self.assertEqual(db.get_segments(self.mid, 'local')[0]['text'], 'original')

    def test_read_race_never_imports_into_recording(self):
        segments = postmeeting.zoom_segments([('00:00:01', '00:00:02', 'Guest: platform')],
            recording_start=100, local_start=100, local_end=200, occurrence='123456789')
        def changed(*args, **kwargs):
            db.update_meeting(self.mid, status='recording')
            return '123456789', segments
        with patch.object(snow, 'find_zoom_transcript', side_effect=changed), patch.object(summarize, 'summarize') as summary:
            self.assertFalse(pipeline.try_zoom(self.mid))
        self.assertEqual(db.get_segments(self.mid, 'zoom'), [])
        summary.assert_not_called()

    def test_postmeeting_synthesis_keeps_untouched_editor_for_review(self):
        from mn import meeting_document as documents, richdoc
        segments = postmeeting.zoom_segments([('00:00:01', '00:00:02', 'Guest: platform')],
            recording_start=100, local_start=100, local_end=200, occurrence='123456789')
        db.replace_segments(self.mid, 'zoom', segments)
        before = documents.read(self.mid)
        body = richdoc.from_markdown('## Discussion\nPlatform\n## Next steps\nNone')
        with patch.object(summarize, 'synthesize_document', return_value=(body, {})):
            summarize.summarize(self.mid, 'zoom', {'llm_model': 'fixture'}, automatic=False)
        self.assertEqual(documents.markdown(documents.read(self.mid)['body']), documents.markdown(before['body']))
        self.assertNotIn('Platform', documents.markdown(documents.read(self.mid)['body']))
        with db.connect() as con:
            self.assertTrue(con.execute('select 1 from meeting_document_candidates where meeting_id=?', (self.mid,)).fetchone())


if __name__ == '__main__':
    unittest.main()
