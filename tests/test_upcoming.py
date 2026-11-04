"""Synthetic temporary DB only; no provider, reminders, or recording mutations."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from mn import calendar_watch, config, db, server, upcoming, workspace


class UpcomingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.patches = [mock.patch.object(config, 'DATA_DIR', root),
                        mock.patch.object(db, 'DB_PATH', root / 'test.db')]
        for patch in self.patches:
            patch.start()
        db.init()
        self.event = {'uid': 'series@one', 'title': 'Synthetic', 'start_ts': time.time() + 60,
                      'end_ts': time.time() + 3600, 'my_response': 'tentative'}
        self.reader = mock.patch.object(calendar_watch, 'fetch_events', side_effect=lambda **kw: [dict(self.event)])
        self.fetch = self.reader.start()
        self.client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")

    def tearDown(self):
        self.reader.stop()
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def hide(self):
        event = upcoming.current()[0]
        return self.client.post('/api/upcoming/' + event['occurrence_key'] + '/hide',
                                json={'occurrence_version': event['occurrence_version']})

    def test_response_labels_require_evidence(self):
        for fields, state, dismissible in [({}, 'unknown', True), ({'people': []}, 'unknown', True),
                ({'my_response': ''}, 'unknown', True), ({'my_response': 'needsAction'}, 'unanswered', True),
                ({'my_response': 'accepted'}, 'accepted', False), ({'organizer_self': True}, 'owned', False),
                ({'upcoming_response': 'ACCEPTED'}, 'accepted', False), ({'upcoming_owned': True}, 'owned', False)]:
            event = upcoming.decorate({'uid': 'one', 'start_ts': 1, **fields})
            self.assertEqual((event['response_state'], event['dismissible']), (state, dismissible))

    def test_persistent_hide_restore_and_no_inputs_changed(self):
        original = dict(self.event)
        self.assertEqual(self.hide().status_code, 200)
        self.fetch.assert_called_with(force=True)
        result = upcoming.presentation(upcoming.current())
        self.assertEqual(result['upcoming'], [])
        self.assertEqual(len(result['hidden_upcoming']), 1)
        db.init()  # idempotent migration, persisted local state
        self.assertEqual(len(upcoming.presentation(upcoming.current())['hidden_upcoming']), 1)
        self.assertEqual(self.event, original)
        self.assertEqual(calendar_watch.upcoming()[0]['uid'], original['uid'])
        with db.connect() as con:
            self.assertEqual(con.execute('select count(*) from meetings').fetchone()[0], 0)
        key = result['hidden_upcoming'][0]['occurrence_key']
        self.assertEqual(self.client.post('/api/upcoming/' + key + '/restore').status_code, 200)
        self.assertEqual(len(upcoming.presentation(upcoming.current())['upcoming']), 1)

    def test_acceptance_and_ownership_restore_permanently(self):
        for fields in ({'my_response': 'accepted'}, {'organizer_self': True}):
            self.event.update(my_response='tentative', organizer_self=False)
            self.assertEqual(self.hide().status_code, 200)
            self.event.update(fields)
            self.assertEqual(len(upcoming.presentation(upcoming.current())['upcoming']), 1)
            self.event.update(my_response='tentative', organizer_self=False)
            self.assertEqual(len(upcoming.presentation(upcoming.current())['upcoming']), 1)

    def test_moved_and_other_recurrences_visible(self):
        self.hide()
        self.event['start_ts'] += 600
        self.assertEqual(len(upcoming.presentation(upcoming.current())['upcoming']), 1)
        self.event['uid'] = 'series@two'
        self.assertEqual(len(upcoming.presentation(upcoming.current())['upcoming']), 1)

    def test_server_rejects_stale_or_protected_occurrence(self):
        before = upcoming.current()[0]
        for fields in ({'my_response': 'accepted'}, {'organizer_self': True}, {'start_ts': time.time() + 900}):
            self.event.update(fields)
            response = self.client.post('/api/upcoming/' + before['occurrence_key'] + '/hide',
                                        json={'occurrence_version': before['occurrence_version']})
            self.assertEqual(response.status_code, 409)
        self.assertEqual(self.client.post('/api/upcoming/bad/restore').status_code, 422)
        self.assertEqual(self.client.post('/api/upcoming/' + before['occurrence_key'] + '/hide',
                                        json={'occurrence_version': before['occurrence_version'], 'my_response': 'unknown'}).status_code, 422)


if __name__ == '__main__':
    unittest.main()
