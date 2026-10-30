"""Document authority tests run against disposable SQLite and local exports only."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, db, meeting_document as documents, overview, richdoc, server, summarize, workspace


class DocumentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.mid = db.create_meeting('Atlas document')

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_migration_order_identity_and_immutable_rows(self):
        with db.connect() as con:
            con.execute('delete from meeting_documents where meeting_id=?', (self.mid,))
            for offset, text, stream in [(20, 'Later\nsecond paragraph', 'finance-suite'), (5, '**First**', None)]:
                con.execute('insert into notes(meeting_id,offset_s,text,created_at,workstream_id) values(?,?,?,?,?)', (self.mid, offset, text, 123, stream))
        before = db.get_legacy_notes(self.mid)
        db.init()
        document = documents.read(self.mid)
        nodes = list(documents.blocks(document['body']))
        self.assertEqual([node['attrs']['timing']['legacyNoteId'] for node in nodes], [2, 1, 1])
        self.assertEqual([node['attrs']['timing']['offset'] for node in nodes], [5, 20, 20])
        self.assertEqual(nodes[1]['attrs']['timing']['workstreamId'], 'finance-suite')
        self.assertTrue(all(node['attrs']['timing']['kind'] == 'legacy' for node in nodes))
        db.init()
        self.assertEqual(document, documents.read(self.mid))
        workspace.update_note(self.mid, 1, 0, richdoc.from_markdown('Changed'), None)
        self.assertEqual(before, db.get_legacy_notes(self.mid))
        self.assertIn('Changed', documents.markdown(documents.read(self.mid)['body']))

    def test_single_authority_compatibility_and_conflicts(self):
        nid = db.add_note(self.mid, 'Old', 9)
        current = documents.read(self.mid)
        alias = workspace.read_note(self.mid, nid)
        changed = copy.deepcopy(current['body'])
        list(documents.blocks(changed))[-1]['content'] = [{'type': 'text', 'text': 'New canonical text'}]
        updated = documents.update(self.mid, current['revision'], changed)
        self.assertIn('New canonical text', summarize.notes_text(db.get_notes(self.mid)))
        with self.assertRaises(workspace.Conflict):
            workspace.update_note(self.mid, nid, alias['revision'], richdoc.from_markdown('stale'), None)
        with self.assertRaises(workspace.Conflict):
            documents.update(self.mid, current['revision'], changed)
        self.assertEqual(db.get_legacy_notes(self.mid), [])
        db.reindex(self.mid)
        self.assertTrue(db.search('canonical'))
        self.assertFalse(db.search('Old'))
        self.assertEqual(updated['revision'], current['revision'] + 1)

    def test_metadata_bounds(self):
        body = documents.annotate(richdoc.from_markdown('One\nTwo'), {'kind': 'authored', 'authoredAt': 100})
        richdoc.validate(body)
        for value in [True, float('nan'), -1, '100']:
            invalid = copy.deepcopy(body)
            invalid['content'][0]['attrs']['timing']['authoredAt'] = value
            with self.assertRaises(ValueError):
                richdoc.validate(invalid)
        for mutate in [lambda value: value['content'][1]['attrs'].update(blockId=value['content'][0]['attrs']['blockId']),
                       lambda value: value['content'][0]['attrs'].update(blockId='bad'),
                       lambda value: value['content'][0]['attrs']['timing'].update(kind='spoken')]:
            invalid = copy.deepcopy(body)
            mutate(invalid)
            with self.assertRaises(ValueError):
                richdoc.validate(invalid)

    def test_document_api_finish_source_and_export(self):
        client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        endpoint = '/api/meetings/' + self.mid + '/document'
        first_response = client.get(endpoint)
        self.assertEqual(first_response.status_code, 200, first_response.text)
        first = first_response.json()
        body = documents.annotate(richdoc.from_markdown('## Heading\n- **Decision**\n> Quote'), {'kind': 'authored', 'authoredAt': 123})
        result = client.put(endpoint, json={'base_revision': first['revision'], 'body': body})
        self.assertEqual(result.status_code, 200)
        revision = result.json()['revision']
        self.assertEqual(client.put(endpoint, json={'base_revision': first['revision'], 'body': body}).status_code, 409)
        self.assertTrue(client.post(endpoint + '/finish', json={'base_revision': revision}).json()['queued'])
        self.assertFalse(client.post(endpoint + '/finish', json={'base_revision': revision}).json()['queued'])
        db.update_meeting(self.mid, status='done')
        with db.connect() as con:
            _, context, _ = overview.snapshot(con, 'atlas')
            source = next(item for item in context['sources'] if item['id'] == 'document:' + self.mid)
            self.assertEqual(source['revision'], revision)
            self.assertIn('## Heading', source['text'])
        exported = (config.meeting_dir(self.mid) / 'notes.md').read_text()
        self.assertIn('## Heading', exported)
        self.assertIn('- **Decision**', exported)
        self.assertIn('meeting-block', exported)
        self.assertNotIn('- `[00:00]`', exported)
        self.assertEqual(client.get('/api/meetings/missing/document').status_code, 404)
