"""`mn graph` CLI end-to-end against a disposable DB through the real API; no network or live data."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import cli, config, db, graph_cli, server

URL = 'https://github.com/example-org/demo-repo'


class GraphCliTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path),
                        patch.object(config, 'CONFIG_PATH', self.path / 'config.json'),
                        patch.object(db, 'DB_PATH', self.path / 'test.db')]
        for item in self.patches:
            item.start()
        db.init()
        self.http = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        self.calls = []

        def request(method, path, body=None):
            self.calls.append((method, path, body))
            r = self.http.request(method, path, json=body)
            return r.status_code, r.json()
        self.patches.append(patch.object(graph_cli, 'request', request))
        self.patches[-1].start()
        self.stream = 'forecast-review'

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def mn(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(['graph', *args, '--json'])
        return json.loads(out.getvalue())

    def test_add_resource_is_idempotent_and_findable(self):
        first = self.mn('add-resource', '--title', 'BvA demo repo', '--kind', 'repository', '--url', URL,
                        '--description', 'Internal demo for MS')
        self.assertTrue(first['created'])
        self.assertIn('unverified', first['record']['attribution'])
        again = self.mn('add-resource', '--title', 'Other title', '--kind', 'repository', '--url', URL + '/')
        self.assertFalse(again['created'])
        self.assertEqual(again['record']['id'], first['record']['id'])
        self.assertEqual([r['id'] for r in self.mn('find-url', URL)], [first['record']['id']])
        self.assertEqual(self.mn('find-url', 'https://github.com/other/repo'), [])

    def test_link_show_and_archive(self):
        rid = self.mn('add-resource', '--title', 'Repo', '--kind', 'repository', '--url', URL)['record']['id']
        edge = self.mn('link', 'resource:' + rid, 'workstream:' + self.stream, '--relation', 'supports')
        self.assertTrue(edge['created'])
        self.assertFalse(self.mn('link', 'resource:' + rid, 'workstream:' + self.stream, '--relation', 'supports')['created'])
        shown = self.mn('show', 'resources', rid)
        self.assertEqual([e['target_ref'] for e in shown['edges']], ['workstream:' + self.stream])
        archived = self.mn('archive', 'edges', edge['record']['id'])
        self.assertTrue(archived['archived'])
        self.assertEqual(self.mn('show', 'resources', rid)['edges'], [])
        self.assertEqual(self.mn('list', 'edges'), [])
        self.assertEqual(len(self.mn('list', 'edges', '--all')), 1)
        put = [c for c in self.calls if c[0] == 'PUT'][-1]
        self.assertEqual(put[2]['base_revision'], edge['record']['revision'])

    def test_workstreams_clients_concepts_and_query(self):
        self.assertIn(self.stream, [s['id'] for s in self.mn('workstreams')])
        client = self.mn('add-client', '--title', 'Morgan Stanley')['record']
        self.mn('add-concept', '--title', 'Budget vs actual')
        self.assertEqual([c['id'] for c in self.mn('list', 'clients', '--query', 'morgan')], [client['id']])
        self.assertEqual(self.mn('list', 'clients', '--query', 'nomatch'), [])

    def test_errors_exit_cleanly(self):
        with self.assertRaises(SystemExit) as caught:
            self.mn('link', 'resource:missing', 'workstream:' + self.stream, '--relation', 'supports')
        self.assertIn('422', str(caught.exception))
        with self.assertRaises(SystemExit):
            self.mn('add-resource', '--title', 'X', '--kind', 'web', '--url', 'https://u:p@example.com/')
        with patch.object(graph_cli, 'request', side_effect=graph_cli.GraphError("Meeting Notes isn't running")):
            with self.assertRaises(SystemExit) as caught:
                self.mn('list', 'resources')
        self.assertIn("isn't running", str(caught.exception))

    def test_edit_description_uses_revision(self):
        rec = self.mn('add-resource', '--title', 'Repo', '--kind', 'repository', '--url', URL)['record']
        edited = self.mn('edit', 'resources', rec['id'], '--description', 'Demo for MS, not the internal app')
        self.assertEqual(edited['description'], 'Demo for MS, not the internal app')
        self.assertEqual(edited['revision'], rec['revision'] + 1)
        with self.assertRaises(SystemExit):
            self.mn('edit', 'resources', rec['id'])

    def test_never_calls_credential_access(self):
        rid = self.mn('add-resource', '--title', 'Repo', '--kind', 'repository', '--url', URL)['record']['id']
        self.mn('show', 'resources', rid)
        self.assertFalse(any('/access' in path for _, path, _ in self.calls))


if __name__ == '__main__':
    unittest.main()
