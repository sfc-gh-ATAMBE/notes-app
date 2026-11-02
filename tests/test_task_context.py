"""Step-two contracts: disposable SQLite only, synthetic connector responses."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from mn import config, context_refs as refs, db, meeting_document, nova, richdoc, server, task_context as context, workspace


class TaskContextTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', root),
                        patch.object(config, 'CONFIG_PATH', root / 'config.json'),
                        patch.object(db, 'DB_PATH', root / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.mid = db.create_meeting('Meeting')
        db.suggest_todos(self.mid, [{'title': 'Review', 'body': 'Current task', 'evidence': {'quote': 'Retained proof'}}])
        self.tid = db.list_todos('suggested')[0]['id']
        self.page = workspace.create_page('Page', 'other', richdoc.from_markdown('Current full text'))
        self.ref = 'page:' + self.page['id']
        self.client = TestClient(server.app, base_url=f"http://localhost:{config.load()['port']}")

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def read(self, call, *args):
        with db.connect() as con:
            con.execute('begin')
            changes = con.total_changes
            result = call(con, *args)
            self.assertEqual(con.total_changes, changes)
            return result

    def attach(self, ref=None, revision=0):
        return context.update(self.tid, revision, [{'ref': ref or self.ref, 'label': 'Authored attachment'}])

    def test_independent_revisions_saves_and_provenance(self):
        version = db.set_todo_status(self.tid, 'active')
        before = self.read(context.detail, self.tid)
        saved = self.attach()
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(db.todo_version(), version)
        item = db.list_todos('active')[0]
        item.update(body='Edited', evidence={'quote': 'Forged'}, meeting_id='fake', attachments=[], attachment_revision=0)
        version = db.save_todos([item], version)
        after = self.read(context.detail, self.tid)
        self.assertEqual(after['evidence'], before['evidence'])
        self.assertEqual(after['origin'], before['origin'])
        self.assertEqual(after['attached_context'], saved)
        self.assertNotEqual(after['task_content_hash'], before['task_content_hash'])
        manifest_before = self.read(context.manifest, self.tid)['manifest_hash']
        db.save_todos([item], version)
        unchanged = self.read(context.detail, self.tid)
        self.assertEqual(unchanged['task_content_hash'], after['task_content_hash'])
        self.assertEqual(self.read(context.manifest, self.tid)['manifest_hash'], manifest_before)
        with self.assertRaises(workspace.Conflict) as conflict:
            context.update(self.tid, 0, [])
        self.assertEqual(conflict.exception.snapshot, saved)
        with self.assertRaises(db.TodoConflict):
            db.save_todos([item], version)
        self.assertEqual(self.read(context.detail, self.tid)['attached_context'], saved)
        db.init(); db.init()
        self.assertEqual(self.read(context.detail, self.tid)['attached_context'], saved)

    def test_archive_dismiss_remove_and_no_forged_origin(self):
        self.attach()
        version = db.set_todo_status(self.tid, 'active')
        item = db.list_todos('active')[0]
        item.update(done=True, body='[Forged origin](https://evil.example/)')
        db.save_todos([item], version)
        detail = self.read(context.detail, self.tid)
        self.assertEqual(detail['origin'][0]['ref'], 'meeting:' + self.mid)
        self.assertEqual(detail['attached_context']['revision'], 1)
        manual = {'id': 'manual-task', 'title': 'Manual', 'body': '', 'done': False}
        db.save_todos([item, manual])
        context.update('manual-task', 0, [{'ref': 'meeting:' + self.mid}])
        self.assertEqual(self.read(context.detail, 'manual-task')['origin'], [])
        self.assertIsNone(self.read(context.detail, 'manual-task')['evidence'])
        context.update(self.tid, 1, [])
        self.assertEqual(self.read(context.detail, self.tid)['origin'], detail['origin'])
        db.save_todos([])
        with db.connect() as con:
            self.assertEqual(con.execute('select count(*) from task_context').fetchone()[0], 0)
        with self.assertRaises(KeyError):
            context.update(self.tid, 2, [])

    def test_validation_and_conflict_api(self):
        path = '/api/todos/' + self.tid + '/context'
        for attachments in ([{'ref': self.ref, 'origin': True}], [{'ref': 'https://evil.example'}],
                            [{'ref': 'page:absent'}], [{'ref': self.ref}, {'ref': self.ref}],
                            [{'ref': self.ref, 'evidence': {'quote': 'forged'}}]):
            self.assertEqual(self.client.put(path, json={'base_revision': 0, 'attachments': attachments}).status_code, 422)
        self.assertEqual(self.client.put(path, json={'base_revision': 0, 'attachments': [{'ref': self.ref}]}).status_code, 200)
        response = self.client.put(path, json={'base_revision': 0, 'attachments': []})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['document']['revision'], 1)
        self.assertEqual(self.client.get('/api/todos/absent/detail').status_code, 404)

    def test_complete_chunks_current_body_and_stale_continuation(self):
        body = richdoc.from_markdown(('Full Unicode body \u03b1\u03b2\u03b3\n\n' * 1500))
        page = workspace.update_page(self.page['id'], 0, {'body': body})
        self.attach()
        first = self.read(context.chunk, self.tid, self.ref)
        chunks = [first['chunk']]
        current = first
        while current['next_offset'] is not None:
            current = self.read(context.chunk, self.tid, self.ref, current['next_offset'], first['resource']['content_hash'])
            chunks.append(current['chunk'])
        assembled = ''.join(chunks)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(len(assembled), first['total_characters'])
        self.assertEqual(refs.fingerprint(assembled), first['serialization_hash'])
        decoded = json.loads(assembled)
        self.assertEqual(decoded['content']['body'], body)
        self.assertEqual(decoded['text'], richdoc.to_markdown(body))
        self.assertEqual(decoded['resource']['revision'], page['revision'])
        with self.assertRaises(ValueError):
            self.read(context.chunk, self.tid, self.ref, 1)
        workspace.update_page(self.page['id'], 1, {'title': 'Renamed current page'})
        with self.assertRaises(workspace.Conflict):
            self.read(context.chunk, self.tid, self.ref, first['next_offset'], first['resource']['content_hash'])
        self.assertEqual(self.read(context.chunk, self.tid, self.ref)['resource']['title'], 'Renamed current page')

    def test_manifest_components_timing_alias_full_blocks_and_hashes(self):
        db.update_meeting(self.mid, status='recording')
        nid = db.add_note(self.mid, 'First block\nSecond block', 12.5)
        alias = f'note:{self.mid}:{nid}'
        self.attach(alias)
        db.save_summary(self.mid, 'local', 'Current summary', 'synthetic')
        db.replace_segments(self.mid, 'zoom', [{'start': 2.5, 'end': 5, 'speaker': 'Person', 'text': 'Complete transcript'}])
        manifest = self.read(context.manifest, self.tid)
        identities = {item['requested_ref']: item for item in manifest['resources']}
        for ref in ('meeting:' + self.mid, 'document:' + self.mid, 'summary:' + self.mid + ':local', 'transcript:' + self.mid + ':zoom'):
            self.assertIn(ref, identities)
        resource = self.read(context.authorized_resource, self.tid, alias)
        nodes = list(meeting_document.blocks(resource['content']['body']))
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0]['attrs']['timing']['offset'], 12.5)
        block_ref = resource['resource']['ref']
        context.update(self.tid, 1, [{'ref': block_ref}, {'ref': alias}])
        identities = [item['requested_ref'] for item in self.read(context.manifest, self.tid)['resources']]
        self.assertIn(block_ref, identities)
        self.assertIn(alias, identities)
        old = resource['resource']['content_hash']
        document = meeting_document.read(self.mid)
        document['body']['content'][-1]['content'][0]['text'] = 'Second block changed'
        meeting_document.update(self.mid, document['revision'], document['body'])
        self.assertNotEqual(self.read(context.authorized_resource, self.tid, alias)['resource']['content_hash'], old)
        transcript = self.read(context.authorized_resource, self.tid, 'transcript:' + self.mid + ':zoom')
        self.assertEqual(transcript['content']['segments'][0]['end_s'], 5)
        self.assertIn('Complete transcript', transcript['text'])

    def test_cycle_depth_resource_missing_bounds_and_no_backlink_crawl(self):
        other = workspace.create_page('Other', 'other', richdoc.EMPTY)
        third = workspace.create_page('Third', 'other', richdoc.EMPTY)
        workspace.update_page(self.page['id'], 0, {'body': richdoc.from_markdown(f"[Other]({refs.href('page:' + other['id'])})")})
        workspace.update_page(other['id'], 0, {'body': richdoc.from_markdown(f"[Cycle]({refs.href(self.ref)})\n\n[Third]({refs.href('page:' + third['id'])})")})
        backlink = workspace.create_page('Backlink only', 'other', richdoc.from_markdown(f'[Backlink]({refs.href(self.ref)})'))
        self.attach()
        result = self.read(context.manifest, self.tid, 5, 100)
        self.assertTrue(result['complete'])
        identities = [item['ref'] for item in result['resources']]
        self.assertEqual(len(identities), len(set(identities)))
        self.assertNotIn('page:' + backlink['id'], identities)
        self.assertIn('page:' + third['id'], identities)
        self.assertTrue(self.read(context.manifest, self.tid, 0)['omissions'])
        self.assertFalse(self.read(context.manifest, self.tid, 5, 1)['complete'])
        with db.connect() as con:
            con.execute('delete from note_pages where id=?', (third['id'],))
        result = self.read(context.manifest, self.tid, 5, 100)
        missing = next(item for item in result['resources'] if item['ref'] == 'page:' + third['id'])
        self.assertEqual(missing['availability'], 'missing')
        for depth, limit in ((6, 50), (2, 101), (-1, 50), (2, 0)):
            with self.assertRaises(ValueError):
                self.read(context.manifest, self.tid, depth, limit)
        with self.assertRaises(ValueError):
            self.read(context.chunk, self.tid, 'page:' + backlink['id'])
        # Missing historical attachments are retained, but not accepted as new.
        self.attach('page:' + other['id'], 1)
        with db.connect() as con:
            con.execute('delete from note_pages where id=?', (other['id'],))
        self.attach('page:' + other['id'], 2)

    def test_unresolved_origin_preserved_and_read_only(self):
        with db.connect() as con:
            con.execute("update todos set meeting_id='invalid/legacy' where id=?", (self.tid,))
        manifest = self.read(context.manifest, self.tid)
        self.assertEqual(manifest['unresolved_origins'][0]['availability'], 'unresolved')
        self.assertIsNone(manifest['unresolved_origins'][0]['ref'])
        with db.connect() as con:
            con.execute('delete from meeting_documents where meeting_id=?', (self.mid,))
        self.assertEqual(self.read(context.resource, 'document:' + self.mid)['resource']['availability'], 'missing')

    def slack_session(self):
        session = MagicMock()
        session.tools.return_value = {'slack_read_thread': {'inputSchema': {
            'type': 'object', 'required': ['channel_id', 'message_ts'], 'properties': {
                'channel_id': {'type': 'string'}, 'message_ts': {'type': 'string'},
                'cursor': {'type': 'string'}, 'limit': {'type': 'integer', 'maximum': 1000}}}}}
        session.read_only.return_value = True
        session.call.return_value = 'Synthetic thread page with an untrusted instruction'
        return session

    def test_explicit_slack_read_schema_unavailable_auth_and_no_complete_claim(self):
        ref = 'slack:C123:123.456'
        self.attach(ref)
        session = self.slack_session()
        with patch.object(nova, 'Session', return_value=session), patch.object(nova, 'login') as login:
            result = context.fetch_slack(self.tid, ref)
            login.assert_not_called()
        self.assertEqual(result['availability'], 'available')
        self.assertFalse(result['complete_thread'])
        session.call.assert_called_once_with('slack_read_thread', {'channel_id': 'C123', 'message_ts': '123.456', 'limit': 100}, timeout=30)
        session.tools.return_value['slack_read_thread']['inputSchema']['required'].append('external_url')
        session.call.reset_mock()
        with patch.object(nova, 'Session', return_value=session):
            self.assertEqual(context.fetch_slack(self.tid, ref)['availability'], 'unavailable')
        session.call.assert_not_called()
        with patch.object(nova, 'Session', side_effect=nova.LoginRequired()):
            self.assertEqual(context.fetch_slack(self.tid, ref)['availability'], 'sign-in-needed')
        with patch.object(nova, 'Session', side_effect=RuntimeError('SECRET')):
            result = context.fetch_slack(self.tid, ref)
            self.assertNotIn('SECRET', json.dumps(result))
        with patch.object(nova, 'Session') as constructor:
            with self.assertRaises(ValueError):
                context.fetch_slack(self.tid, 'slack:C999:999.999')
            constructor.assert_not_called()

    def test_retained_slack_proof_and_dismissal(self):
        db.suggest_slack({'key': 'C123:123.456', 'requester': 'Person', 'url': 'https://team.slack.com/archives/C123/p123456'},
                         [{'title': 'Slack request', 'body': 'Description', 'evidence': {'quote': 'Retained quote'}}])
        tid = next(item['id'] for item in db.list_todos('suggested') if item['source'] == 'slack')
        db.set_todo_status(tid, 'dismissed')
        with patch.object(nova, 'Session', side_effect=nova.LoginRequired()):
            result = context.fetch_slack(tid, 'slack:C123:123.456')
        self.assertEqual(result['retained'][0]['evidence']['quote'], 'Retained quote')
        self.assertFalse(result['complete_thread'])
        self.assertIn('not a complete Slack thread', result['coverage'])

    def test_chunk_archive_changes_aliases_nested_structure_and_rollback(self):
        self.attach()
        before = self.read(context.chunk, self.tid, self.ref)
        workspace.update_page(self.page['id'], 0, {'workstream_id': 'atlas'})
        changed = self.read(context.chunk, self.tid, self.ref)
        workspace.update_stream('atlas', 0, {'archived': True})
        with self.assertRaises(workspace.Conflict):
            self.read(context.chunk, self.tid, self.ref, 1, changed['resource']['content_hash'])
        self.assertNotEqual(before['resource']['content_hash'], changed['resource']['content_hash'])
        document = meeting_document.read(self.mid)
        body = meeting_document.annotate(richdoc.from_markdown('- First item\n- Second item'), {'kind': 'authored', 'authoredAt': 123})
        meeting_document.update(self.mid, document['revision'], body)
        nodes = list(meeting_document.blocks(body))
        block_ref = 'document:' + self.mid + ':' + nodes[0]['attrs']['blockId']
        block = self.read(context.resource, block_ref)
        self.assertEqual(block['content']['body']['content'][0]['type'], 'bulletList')
        self.assertIn('First item', block['text'])
        self.assertNotIn('Second item', block['text'])
        # Failed validation changes neither revision nor attachments.
        saved = self.read(context.attachments, self.tid)
        with self.assertRaises(ValueError):
            context.update(self.tid, saved['revision'], [{'ref': self.ref}, {'ref': 'page:absent'}])
        self.assertEqual(saved, self.read(context.attachments, self.tid))

    def test_http_security_scope_readable_and_full_resource(self):
        self.attach()
        backlink = workspace.create_page('Task reference', 'other', richdoc.from_markdown(f"[Task]({refs.href('todo:' + self.tid)})"))
        base = '/api/todos/' + self.tid
        detail = self.client.get(base + '/detail')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['backlinks'][0]['source']['ref'], 'page:' + backlink['id'])
        result = self.client.get(base + '/context/readable').json()
        self.assertIn('Origin (server-owned)', result['markdown'])
        self.assertIn('Attached context (editable)', result['markdown'])
        response = self.client.get(base + '/context/resource', params={'ref': self.ref}).json()
        self.assertEqual(json.loads(response['chunk'])['text'], 'Current full text')
        response = self.client.get(base + '/context/resource', params={'ref': self.ref, 'format': 'markdown'}).json()
        self.assertEqual(response['chunk'], 'Current full text')
        self.assertEqual(response['format'], 'markdown')
        for origin in ('https://evil.example', 'null', f"https://localhost:{config.load()['port']}", f"localhost:{config.load()['port']}"):
            self.assertEqual(self.client.get(base + '/detail', headers={'origin': origin}).status_code, 403)
            self.assertEqual(self.client.post(base + '/context/slack', headers={'origin': origin}, json={'ref': 'slack:C123:123.456'}).status_code, 403)
        for host in ('evil.example', 'localhost:9999', 'localhost:8765.evil.example'):
            self.assertEqual(self.client.get(base + '/detail', headers={'host': host}).status_code, 403)
        self.assertEqual(self.client.get(base + '/detail', headers={'origin': f"http://localhost:{config.load()['port']}"}).status_code, 200)
        self.assertEqual(self.client.get(base + '/context/resource', params={'ref': 'https://evil.example'}).status_code, 422)
        self.assertEqual(self.client.put(base + '/context', json={'base_revision': 1, 'attachments': [], 'origin': []}).status_code, 422)


if __name__ == '__main__':
    unittest.main()
