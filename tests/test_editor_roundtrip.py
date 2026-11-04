"""Real bundled editor output through the backend API; disposable SQLite only."""
import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, db, richdoc, server, workspace


class EditorRoundtripTest(unittest.TestCase):
    def test_real_editor_clipboard_save_reload(self):
        fixture = Path(__file__).with_name('test_editor_clipboard.js')
        result = subprocess.run(['node', str(fixture), '--documents'], capture_output=True, text=True, timeout=25, check=True)
        bodies = json.loads(result.stdout)
        self.assertGreaterEqual(len(bodies), 12)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(config, 'DATA_DIR', Path(directory)), patch.object(db, 'DB_PATH', Path(directory) / 'test.sqlite'):
                db.init()
                page = workspace.create_page('Synthetic clipboard', 'other', richdoc.EMPTY)
                client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
                endpoint = '/api/note-pages/' + page['id']
                meeting = db.create_meeting('Synthetic ordered list')
                meeting_endpoint = '/api/meetings/' + meeting + '/document'
                meeting_revision = client.get(meeting_endpoint).json()['revision']
                for body in bodies:
                    richdoc.validate(body)
                    response = client.put(endpoint, json={'base_revision': page['revision'], 'fields': {'body': body}})
                    self.assertEqual(response.status_code, 200, response.text)
                    page = response.json()
                    self.assertEqual(client.get(endpoint).json()['body'], body)
                    self.assertEqual(workspace.read_page(page['id'])['body'], body)
                    self.assertIsInstance(richdoc.to_markdown(body), str)
                    response = client.put(meeting_endpoint, json={'base_revision': meeting_revision, 'body': body})
                    self.assertEqual(response.status_code, 200, response.text)
                    meeting_revision = response.json()['revision']
                    persisted = response.json()['body']
                    self.assertEqual(client.get(meeting_endpoint).json()['body'], persisted)
                    self.assertEqual(richdoc.to_markdown(persisted), richdoc.to_markdown(body))
                    from mn import meeting_document
                    self.assertTrue(all(node.get('attrs', {}).get('blockId') for node in meeting_document.blocks(persisted)))

    def test_ordered_attributes_are_narrow(self):
        body = {'type': 'doc', 'content': [{'type': 'orderedList', 'content': [
            {'type': 'listItem', 'content': [{'type': 'paragraph'}]}]}]}
        for attrs in [{}, {'start': 1}, *({'start': 7, 'type': value} for value in [None, '1', 'a', 'A', 'i', 'I'])]:
            body['content'][0]['attrs'] = attrs
            self.assertIs(richdoc.validate(body), body)
        for attrs in [{'type': value} for value in ['', 'decimal', 'script', 1, True, [], {}]] + [
            {'start': value} for value in [None, 0, -1, True, 1.5, '1', 100001]
        ] + [{'start': 1, 'type': None, 'style': 'evil'}, {'onclick': 'evil'}, {'reversed': True}]:
            invalid = copy.deepcopy(body)
            invalid['content'][0]['attrs'] = attrs
            with self.assertRaises(ValueError, msg=repr(attrs)):
                richdoc.validate(invalid)


if __name__ == '__main__':
    unittest.main()
