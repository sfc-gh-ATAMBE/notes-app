"""Offline UI API regressions: temporary storage, mocked authentication/capture."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from mn import config, db, integrations, nova, server, snow, workspace


class CleanupAPI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.patches = [mock.patch.object(config, 'DATA_DIR', root),
                        mock.patch.object(config, 'CONFIG_PATH', root / 'config.json'),
                        mock.patch.object(db, 'DB_PATH', root / 'meetings.db'),
                        mock.patch.object(snow, '_conns', {}),
                        mock.patch.object(snow, '_signin_status', 'idle')]
        for patch in self.patches:
            patch.start()
        db.init()
        self.client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def test_create_assigns_atomically_before_recording_without_join(self):
        child = workspace.create_stream('Child', 'atlas')
        def start(mid, join):
            meeting = db.get_meeting(mid)
            self.assertEqual(meeting['workstream_id'], child['id'])
            self.assertEqual(meeting['workstream_manual'], 1)
            self.assertFalse(join)
        with mock.patch.object(server, '_start', side_effect=start) as recording:
            result = self.client.post('/api/meetings', json={'title': 'Finance Suite', 'workstream_id': child['id']})
            self.assertEqual(result.status_code, 200)
            recording.assert_called_once()
            self.assertEqual(set(result.json()), {'id'})
        db.init()
        self.assertEqual(db.get_meeting(result.json()['id'])['workstream_id'], child['id'])

    def test_invalid_stream_no_orphan_or_capture(self):
        with mock.patch.object(server, '_start') as start:
            result = self.client.post('/api/meetings', json={'workstream_id': 'missing'})
            self.assertEqual(result.status_code, 422)
            self.assertEqual(db.list_meetings(), [])
            start.assert_not_called()
        # A failed insert rolls back its transaction as well.
        with self.assertRaises(Exception):
            db.create_meeting('Test', attendees=object(), workstream_id='atlas')
        self.assertEqual(db.list_meetings(), [])

    def test_overview_read_and_status_save_preserve_legacy_then_explicit_merge(self):
        legacy = workspace.update_stream('atlas', 0, {'explanation': 'x' * 20000, 'summary': 'y' * 20000})
        read = self.client.get('/api/workstreams/atlas').json()['workstream']
        self.assertEqual(read, legacy)
        changed = self.client.put('/api/workstreams/atlas', json={'base_revision': 1, 'fields': {'status': 'Blocked'}}).json()
        self.assertEqual(changed['explanation'], legacy['explanation'])
        combined = legacy['explanation'] + '\n\n' + legacy['summary']
        saved = self.client.put('/api/workstreams/atlas', json={'base_revision': 2, 'fields': {'summary': combined, 'explanation': ''}})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()['summary'], combined)
        self.assertEqual(saved.json()['explanation'], '')
        self.assertEqual(self.client.put('/api/workstreams/atlas', json={'base_revision': 1, 'fields': {'summary': 'stale'}}).status_code, 409)

    def test_signin_explicit_background_nonblocking_and_no_content(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        conn = mock.Mock()
        conn.is_closed.return_value = False
        def connect(**kwargs):
            entered.set()
            release.wait(3)
            return conn
        real_thread = threading.Thread
        threads = []
        def thread(**kwargs):
            target = kwargs['target']
            def run():
                try:
                    target()
                finally:
                    finished.set()
            result = real_thread(target=run, daemon=True)
            threads.append(result)
            return result
        with mock.patch.object(snow.snowflake.connector, 'connect', side_effect=connect) as connector, \
                mock.patch.object(snow.threading, 'Thread', side_effect=thread):
            self.assertEqual(self.client.get('/api/snowflake/session').json(), {'status': 'idle'})
            connector.assert_not_called()
            self.assertEqual(self.client.post('/api/snowflake/signin').json(), {'status': 'signing_in'})
            self.assertTrue(entered.wait(1))
            self.assertFalse(snow.has_session())
            self.assertEqual(self.client.get('/api/snowflake/session').json(), {'status': 'signing_in'})
            self.assertEqual(self.client.post('/api/snowflake/signin').json(), {'status': 'signing_in'})
            self.assertEqual(len(threads), 1)
            with self.assertRaises(snow.SessionRequired):
                snow.complete_existing('Never sent')
            conn.cursor.assert_not_called()
            release.set()
            self.assertTrue(finished.wait(1))
            threads[0].join(1)
            self.assertEqual(self.client.get('/api/snowflake/session').json(), {'status': 'signed_in'})
            self.assertEqual(self.client.post('/api/snowflake/signin').json(), {'status': 'signed_in'})
            self.assertEqual(connector.call_count, 1)
            self.assertEqual(set(connector.call_args.kwargs), {'connection_name', 'role', 'client_store_temporary_credential', 'session_parameters'})
            conn.is_closed.return_value = True
            self.assertEqual(self.client.get('/api/snowflake/session').json(), {'status': 'idle'})
            self.assertEqual(connector.call_count, 1)

    def test_provider_status_local_only_and_allowlisted_signin(self):
        with mock.patch.object(integrations, '_states', {}), \
                mock.patch.object(nova, 'connected', side_effect=lambda service: service != 'drive'), \
                mock.patch.object(nova, 'login') as login, \
                mock.patch.object(integrations.threading, 'Thread') as thread:
            status = self.client.get('/api/signin/status').json()
            self.assertEqual(status['snowflake']['status'], 'idle')
            self.assertEqual(status['calendar']['status'], 'signed_in')
            self.assertEqual(status['drive']['status'], 'idle')
            login.assert_not_called()
            thread.assert_not_called()
            self.assertEqual(self.client.post('/api/signin/invalid').status_code, 404)
            self.assertEqual(self.client.post('/api/signin/drive', headers={'Origin': 'https://evil.test'}).status_code, 403)
            self.assertEqual(self.client.post('/api/signin/drive', headers={'Host': 'evil.test'}).status_code, 403)
            self.assertEqual(self.client.post('/api/signin/drive').json()['status'], 'signing_in')
            self.assertEqual(self.client.post('/api/signin/drive').json()['status'], 'signing_in')
            self.assertEqual(self.client.post('/api/signin/slack').json()['status'], 'busy')
            self.assertEqual(thread.call_count, 1)
            thread.call_args.kwargs['target']()
            login.assert_called_once_with('drive')
            self.assertEqual(integrations._states['drive'], 'signed_in')
            thread.return_value.start.side_effect = RuntimeError('secret diagnostic')
            self.assertEqual(self.client.post('/api/signin/slack').json(), {'status': 'error'})
            self.assertNotIn('secret', str(self.client.get('/api/signin/status').json()))

    def test_provider_login_failure_retry(self):
        with mock.patch.object(integrations, '_states', {}), \
                mock.patch.object(nova, 'login', side_effect=RuntimeError('private credentials')), \
                mock.patch.object(integrations.threading, 'Thread') as thread:
            self.client.post('/api/signin/calendar')
            thread.call_args.kwargs['target']()
            self.assertEqual(integrations._states['calendar'], 'error')
            self.assertEqual(self.client.post('/api/signin/calendar').json(), {'status': 'signing_in'})

    def test_auth_failure_redacted_and_local_guards(self):
        with mock.patch.object(snow.threading, 'Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError('secret diagnostic')
            result = self.client.post('/api/snowflake/signin')
            self.assertEqual(result.json(), {'status': 'error'})
            self.assertEqual(self.client.post('/api/snowflake/signin', headers={'Origin': 'https://evil.test'}).status_code, 403)
            self.assertEqual(self.client.post('/api/snowflake/signin', headers={'Host': 'evil.test'}).status_code, 403)
            self.assertEqual(thread.call_count, 1)


if __name__ == '__main__':
    unittest.main()
