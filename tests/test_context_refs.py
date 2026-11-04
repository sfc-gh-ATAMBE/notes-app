"""Step-one references use disposable databases; no live app or connector access."""
import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, context_refs as refs, db, meeting_document as documents, richdoc, server, workspace


class ContextRefsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.mid = db.create_meeting('Source meeting')
        self.target = workspace.create_page('Target page', 'other', richdoc.EMPTY)

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def linked(self, ref, label='Read target'):
        return richdoc.from_markdown('[' + label + '](' + refs.href(ref) + ')')

    def graph(self, ref):
        with db.connect() as con:
            return refs.graph(con, ref)

    def test_strict_reference_and_markdown_export(self):
        for value in ['page:one', 'meeting:one', 'todo:one', 'document:one', 'note:one:1', 'summary:one:zoom_native', 'transcript:one:live', 'slack:C123:123.456']:
            self.assertEqual(refs.parse(value), value)
            body = self.linked(value)
            richdoc.validate(body)
            self.assertEqual(richdoc.to_markdown(body), '[Read target](#/ref/' + value + ')')
        for value in ['#/p/one', '/api/todos', '//evil.com', '#/ref/page:one?redirect=https://evil.com', '#/ref/page:one%2f', '#/ref/page:one\n', '#/ref/page:../one', '#/ref/note:one:0', '#/ref/transcript:one:zoom_native', 'mn:page:one']:
            self.assertFalse(richdoc.safe_url(value), value)
        with self.assertRaises(ValueError):
            workspace.create_page('Bad', 'other', self.linked('page:absent'))

    def test_index_replacement_revision_rollback_and_cycles(self):
        target_ref = 'page:' + self.target['id']
        source = workspace.create_page('Source', 'other', self.linked(target_ref))
        self.assertEqual(len(self.graph(target_ref)['backlinks']), 1)
        workspace.update_page(self.target['id'], 0, {'body': self.linked('page:' + source['id'])})
        self.assertEqual(len(self.graph(target_ref)['links']), 1)
        with self.assertRaises(workspace.Conflict):
            workspace.update_page(source['id'], 8, {'body': richdoc.EMPTY})
        self.assertEqual(len(self.graph(target_ref)['backlinks']), 1)
        with patch.object(refs, 'replace_index', side_effect=RuntimeError('index failure')):
            with self.assertRaises(RuntimeError):
                workspace.update_page(source['id'], 0, {'body': richdoc.EMPTY})
        self.assertEqual(workspace.read_page(source['id'])['revision'], 0)
        self.assertEqual(len(self.graph(target_ref)['backlinks']), 1)
        workspace.update_page(source['id'], 0, {'body': richdoc.EMPTY})
        self.assertEqual(self.graph(target_ref)['backlinks'], [])

    def test_rename_archived_missing_and_retained_broken_links(self):
        ref = 'page:' + self.target['id']
        source = workspace.create_page('Source', 'atlas', self.linked(ref))
        before = self.graph(ref)['resource']
        workspace.update_page(self.target['id'], 0, {'title': 'Renamed', 'workstream_id': 'atlas'})
        workspace.update_stream('atlas', 0, {'archived': True})
        result = self.graph('page:' + source['id'])['links'][0]['target']
        self.assertEqual(result['title'], 'Renamed')
        self.assertEqual(result['ref'], before['ref'])
        self.assertEqual(result['content_hash'], before['content_hash'])
        self.assertTrue(result['archived'])
        with db.connect() as con:
            con.execute('delete from note_pages where id=?', (self.target['id'],))
        self.assertEqual(self.graph(ref)['resource']['availability'], 'missing')
        saved = workspace.update_page(source['id'], 0, {'title': 'Still editable'})
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(self.graph('page:' + source['id'])['links'][0]['target']['availability'], 'missing')

    def test_canonical_aliases_compatibility_and_timing(self):
        nid = db.add_note(self.mid, 'First\nSecond', 12.5)
        original = workspace.read_note(self.mid, nid)
        alias_ref = f'note:{self.mid}:{nid}'
        resolved = self.graph(alias_ref)['resource']
        self.assertEqual(len(resolved['canonical_refs']), 2)
        self.assertEqual(resolved['ref'], 'document:' + self.mid + ':' + original['block_ids'][0])
        page = workspace.create_page('Alias reader', 'other', self.linked(alias_ref))
        self.assertEqual(len(self.graph(resolved['ref'])['backlinks']), 1)
        updated = workspace.update_note(self.mid, nid, original['revision'], self.linked('page:' + self.target['id']), None)
        self.assertEqual(updated['offset_s'], 12.5)
        self.assertEqual(updated['block_ids'][0], original['block_ids'][0])
        self.assertEqual(len(self.graph('page:' + self.target['id'])['backlinks']), 1)
        current = documents.read(self.mid)
        metadata = copy.deepcopy(list(documents.blocks(current['body']))[-1]['attrs'])
        documents.update(self.mid, current['revision'], current['body'])
        self.assertEqual(metadata, list(documents.blocks(documents.read(self.mid)['body']))[-1]['attrs'])
        current = documents.read(self.mid)
        documents.update(self.mid, current['revision'], richdoc.EMPTY)
        self.assertEqual(self.graph('page:' + self.target['id'])['backlinks'], [])
        missing = self.graph(alias_ref)['resource']
        self.assertEqual(missing['availability'], 'available')
        self.assertTrue(missing['historical'])
        self.assertEqual(missing['ref'], resolved['ref'])
        self.assertEqual(len(self.graph(resolved['ref'])['backlinks']), 1)
        self.assertEqual(db.get_legacy_notes(self.mid), [])

    def test_migration_backfill_is_idempotent_and_read_only_resolver(self):
        body = self.linked('meeting:' + self.mid)
        with db.connect() as con:
            con.execute('update note_pages set body_json=? where id=?', (json.dumps(body), self.target['id']))
            con.execute("delete from meta where key='context_links_v1'")
        db.init()
        first = self.graph('meeting:' + self.mid)
        db.init()
        self.assertEqual(first, self.graph('meeting:' + self.mid))
        self.assertEqual(len(first['backlinks']), 1)
        with db.connect() as con:
            con.execute('delete from meeting_documents where meeting_id=?', (self.mid,))
            count = con.total_changes
            result = refs.resolve(con, 'document:' + self.mid)
            self.assertEqual(result['availability'], 'missing')
            self.assertEqual(con.total_changes, count)

    def test_meeting_save_rollback_and_legacy_link_backfill(self):
        ref = 'page:' + self.target['id']
        original = documents.read(self.mid)
        linked = documents.annotate(self.linked(ref), {'kind': 'recording', 'authoredAt': 100, 'offset': 42.5})
        with patch.object(refs, 'replace_index', side_effect=RuntimeError('index failure')):
            with self.assertRaises(RuntimeError):
                documents.update(self.mid, original['revision'], linked)
        self.assertEqual(documents.read(self.mid), original)
        self.assertEqual(self.graph(ref)['backlinks'], [])
        with db.connect() as con:
            con.execute('delete from meeting_documents where meeting_id=?', (self.mid,))
            con.execute('insert into notes(meeting_id,offset_s,text,created_at) values(?,?,?,?)',
                        (self.mid, 42.5, richdoc.to_markdown(self.linked(ref)), 100))
        before = db.get_legacy_notes(self.mid)
        db.init(); db.init()
        result = self.graph(ref)
        self.assertEqual(len(result['backlinks']), 1)
        block_ref = result['backlinks'][0]['source']['ref']
        self.assertTrue(block_ref.startswith('document:' + self.mid + ':'))
        migrated = documents.read(self.mid)
        timing = list(documents.blocks(migrated['body']))[0]['attrs']['timing']
        self.assertEqual(timing['offset'], 42.5)
        self.assertEqual(timing['authoredAt'], 100)
        self.assertEqual(db.get_legacy_notes(self.mid), before)
        with db.connect() as con:
            self.assertEqual(refs.graph(con, f'note:{self.mid}:1')['links'][0]['target']['ref'], ref)

    def test_origins_components_and_retained_slack(self):
        db.suggest_todos(self.mid, [('Task', 'Details')])
        task = db.list_todos('suggested')[0]
        db.save_summary(self.mid, 'local', 'Summary', 'model')
        db.replace_segments(self.mid, 'zoom', [{'start': 12, 'end': 14, 'speaker': 'A', 'text': 'Text'}])
        with db.connect() as con:
            self.assertEqual(refs.origins(con, task['id'])[0]['ref'], 'meeting:' + self.mid)
            self.assertEqual(refs.resolve(con, 'summary:' + self.mid + ':local')['availability'], 'available')
            transcript = refs.resolve(con, 'transcript:' + self.mid + ':zoom')
            self.assertEqual(transcript['availability'], 'available')
            self.assertIn('source=zoom', transcript['navigation_url'])
            con.execute("update todos set meeting_id='bad/legacy' where id=?", (task['id'],))
            self.assertEqual(refs.origins(con, task['id'])[0]['availability'], 'unresolved')
        db.suggest_slack({'key': 'C123:123.456', 'requester': 'A', 'url': 'https://example.slack.com/archives/C123/p123456'}, [{'title': 'Slack task', 'body': 'Description'}])
        with db.connect() as con:
            result = refs.resolve(con, 'slack:C123:123.456')
            self.assertEqual(result['availability'], 'retained')
            self.assertEqual(result['coverage'], 'retained evidence only')
            self.assertIn('.slack.com/', result['navigation_url'])
            self.assertEqual(refs.resolve(con, 'slack:C123:999.999')['availability'], 'missing')

    def test_local_api_search_and_security_boundary(self):
        client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        response = client.get('/api/context-refs/search', params={'q': 'Target'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['title'] for item in response.json()], ['Target page'])
        self.assertEqual(client.get('/api/context-refs/search', params={'limit': 1000}).status_code, 422)
        self.assertEqual(client.get('/api/context-refs/search', params={'q': '%'}).json(), [])
        self.assertEqual(client.get('/api/context-refs/resolve', params={'ref': 'page:missing'}).json()['resource']['availability'], 'missing')
        self.assertEqual(client.get('/api/context-refs/resolve', params={'ref': 'page:../bad'}).status_code, 422)
        self.assertEqual(client.get('/api/context-refs/search', headers={'host': 'evil.example'}).status_code, 403)
        self.assertEqual(client.put('/api/note-pages/' + self.target['id'], headers={'origin': 'https://evil.example'}, json={'base_revision': 0, 'fields': {'title': 'Injected'}}).status_code, 403)


if __name__ == '__main__':
    unittest.main()
