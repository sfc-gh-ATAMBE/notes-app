"""Workspace tests use only temporary SQLite files, never the running application."""
import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mn import config, db, richdoc, workspace


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.patches = [mock.patch.object(config, "DATA_DIR", self.directory),
                        mock.patch.object(db, "DB_PATH", self.directory / "meetings.db")]
        for patch in self.patches:
            patch.start()
        db.init()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def test_old_database_migration(self):
        # Rebuild a true pre-workspace schema with notes and task provenance.
        db.DB_PATH.unlink()
        con = sqlite3.connect(db.DB_PATH)
        con.executescript(db.SCHEMA)
        con.execute("insert into meetings(id,title,created_at) values('legacy','North Wind review',1)")
        con.execute("insert into notes(meeting_id,offset_s,text,created_at) values('legacy',12.5,'**bold** ++under++ [link](https://example.org)',2)")
        con.execute("insert into todos(id,title,meeting_id,created_at,updated_at) values('legacy-task','Unknown task','legacy',3,4)")
        con.commit(); con.close()
        db.init(); db.init()
        self.assertEqual({row['name'] for row in workspace.stream_list()}, {name for _, name in workspace.SEEDS})
        self.assertEqual(db.get_meeting('legacy')['workstream_id'], 'forecast-review')
        self.assertEqual(db.list_todos('active')[0]['workstream_id'], 'forecast-review')
        note = db.get_notes('legacy')[0]
        self.assertEqual(note['offset_s'], 12.5)
        self.assertEqual(note['text'], '**bold** ++under++ [link](https://example.org)')
        self.assertEqual(note['workstream_id'], None)
        self.assertEqual(note['effective_workstream_id'], 'forecast-review')
        marks = [mark['type'] for item in note['body']['content'][0]['content'] for mark in item.get('marks', [])]
        self.assertEqual(marks, ['bold', 'underline', 'link'])

    def test_title_classification(self):
        for title, expected in [('Atlas kickoff', 'atlas'), ('Finance Suite', 'finance-suite'),
                                ('Forecast Review Workshop', 'forecast-review'), ('Entity Resolution', 'entity-resolution'),
                                ('Northwind', 'forecast-review'), ('North Wind', 'forecast-review'),
                                ('Atlas Finance Suite', 'other'), ('Globex', 'other'), ('Workshop', 'other'),
                                ('Unknown', 'other'), ('Atlasser', 'other')]:
            self.assertEqual(workspace.classify(title), expected)

    def test_manual_preservation_and_seed_once(self):
        mid = db.create_meeting('Atlas')
        workspace.assign_meeting(mid, 0, 'finance-suite')
        workspace.update_stream('atlas', 0, {'name': 'Custom title'})
        db.init()
        self.assertEqual(db.get_meeting(mid)['workstream_id'], 'finance-suite')
        self.assertEqual(workspace.contents('atlas')['workstream']['name'], 'Custom title')

    def test_hierarchy_cycle_and_other(self):
        child = workspace.create_stream('Northwind', 'forecast-review')
        grandchild = workspace.create_stream('Child', child['id'])
        for parent in ['forecast-review', child['id'], grandchild['id']]:
            with self.assertRaises(ValueError):
                workspace.update_stream('forecast-review', 0, {'parent_id': parent})
        for fields in [{'name': 'Rename'}, {'parent_id': child['id']}, {'archived': True}]:
            with self.assertRaises(ValueError):
                workspace.update_stream('other', 0, fields)
        moved = workspace.update_stream(child['id'], 0, {'parent_id': 'atlas'})
        self.assertEqual(moved['parent_id'], 'atlas')

    def test_parent_content_archive_and_overview(self):
        child = workspace.create_stream('Northwind', 'forecast-review')
        mid = db.create_meeting('Unknown')
        workspace.assign_meeting(mid, 0, child['id'])
        page = workspace.create_page('Page', child['id'], richdoc.EMPTY)
        workspace.update_page(page['id'], 0, {'pinned': True, 'pin_order': 2})
        workspace.update_stream(child['id'], 0, {'archived': True, 'status': 'Blocked', 'explanation': 'Needs review', 'summary': 'Human summary'})
        parent = workspace.contents('forecast-review')
        self.assertEqual(parent['pages'][0]['workstream_name'], 'Northwind')
        self.assertEqual(parent['meetings'][0]['id'], mid)
        self.assertTrue(parent['pages'][0]['pinned'])
        self.assertEqual(workspace.contents(child['id'])['workstream']['summary'], 'Human summary')
        self.assertEqual(len(workspace.contents('other')['pages']), 0)
        with self.assertRaises(workspace.Conflict):
            workspace.update_stream(child['id'], 0, {'summary': 'Stale'})

    def test_note_inheritance_override_revision(self):
        mid = db.create_meeting('Atlas')
        nid = db.add_note(mid, 'Legacy', 15)
        body = richdoc.from_markdown('# Title\n++Underline++')
        saved = workspace.update_note(mid, nid, 0, body, 'entity-resolution')
        self.assertEqual(saved['offset_s'], 15)
        workspace.assign_meeting(mid, 0, 'finance-suite')
        self.assertEqual(workspace.read_note(mid, nid)['effective_workstream_id'], 'entity-resolution')
        with self.assertRaises(workspace.Conflict) as exc:
            workspace.update_note(mid, nid, 0, body, None)
        self.assertEqual(exc.exception.snapshot['revision'], 1)
        inherited = workspace.update_note(mid, nid, 1, body, None)
        self.assertEqual(inherited['effective_workstream_id'], 'finance-suite')
        self.assertEqual(workspace.contents('finance-suite')['notes'][0]['id'], nid)

    def test_todo_assignment_cross_bucket_provenance(self):
        mid = db.create_meeting('Atlas')
        db.suggest_todos(mid, [{'title': 'Source task', 'body': 'Details', 'due_date': '2026-11-01'}])
        task = db.list_todos('suggested')[0]
        db.set_todo_status(task['id'], 'active')
        items = db.todo_snapshot()['items']
        items.append({'id': 'outside-task', 'title': 'Other task', 'body': '', 'done': False, 'workstream_id': 'finance-suite'})
        version = db.save_todos(items, db.todo_version())
        items = db.todo_snapshot()['items']
        items[0]['workstream_id'] = 'forecast-review'
        db.save_todos(items, version)
        workspace.assign_meeting(mid, 0, 'entity-resolution')
        snapshot = db.todo_snapshot()
        self.assertEqual(len(snapshot['items']), 2)
        source = next(item for item in snapshot['items'] if item['id'] == task['id'])
        self.assertEqual(source['workstream_id'], 'forecast-review')
        self.assertEqual(source['meeting_id'], mid)
        self.assertEqual(source['due_date'], '2026-11-01')
        with self.assertRaises(db.TodoConflict):
            db.save_todos(items, version)
        with self.assertRaises(ValueError):
            db.save_todos([items[0], items[0]])

    def test_inherited_task_follows_meeting(self):
        mid = db.create_meeting('Atlas')
        db.suggest_todos(mid, [('Task', 'Detail')])
        task = db.list_todos('suggested')[0]
        db.set_todo_status(task['id'], 'active')
        before = db.todo_version()
        workspace.assign_meeting(mid, 0, 'finance-suite')
        self.assertEqual(db.todo_version(), before + 1)
        self.assertEqual(db.list_todos('active')[0]['workstream_id'], 'finance-suite')

    def test_page_revision_export_and_move(self):
        page = workspace.create_page('Title / ../', 'atlas', richdoc.from_markdown('## Heading\n- [x] Done\n> Quote\n```\ncode\n```'))
        path = workspace.export_page(page)
        self.assertEqual(path.parent, self.directory / 'note_pages')
        self.assertIn('- [x] Done', path.read_text())
        saved = workspace.update_page(page['id'], 0, {'workstream_id': 'finance-suite', 'title': 'Renamed'})
        with self.assertRaises(workspace.Conflict) as exc:
            workspace.update_page(page['id'], 0, {'title': 'Stale'})
        self.assertEqual(exc.exception.snapshot['title'], 'Renamed')
        self.assertEqual(len(workspace.contents('atlas')['pages']), 0)
        self.assertEqual(workspace.contents('finance-suite')['pages'][0]['id'], saved['id'])

    def test_document_is_deliverable_page_created_atomically(self):
        from fastapi.testclient import TestClient
        from mn import server
        document = workspace.create_page('Brief', 'atlas', richdoc.EMPTY, deliverable=True)
        # Same note_pages record and identity; pinning stays independent.
        self.assertEqual(workspace.read_page(document['id'])['deliverable'], 1)
        self.assertEqual(document['revision'], 0); self.assertFalse(document['pinned'])
        for invalid in (1, 'true', None):
            with self.assertRaises(ValueError):
                workspace.create_page('Bad', 'other', richdoc.EMPTY, deliverable=invalid)
        client = TestClient(server.app)
        headers = {'Host': f"127.0.0.1:{config.load()['port']}"}
        with mock.patch.object(workspace, 'export_page'):
            created = client.post('/api/note-pages', headers=headers, json={'title': 'Doc', 'workstream_id': 'other', 'deliverable': True})
            self.assertEqual(created.status_code, 200)
            self.assertEqual(created.json()['deliverable'], 1)
            self.assertEqual(client.post('/api/note-pages', headers=headers, json={'title': 'Note'}).json()['deliverable'], 0)
            # Strict boolean: string or integer values are rejected, and no page is created.
            before = len(workspace.contents('other')['pages'])
            for invalid in ('yes', 1):
                self.assertEqual(client.post('/api/note-pages', headers=headers, json={'title': 'X', 'deliverable': invalid}).status_code, 422)
            self.assertEqual(len(workspace.contents('other')['pages']), before)

    def test_deliverable_migration_revision_and_atomicity(self):
        from mn import context_refs
        page = workspace.create_page('Output', 'atlas', richdoc.EMPTY)
        self.assertEqual(page['deliverable'], 0)
        # Upgrade an existing workspace, including the already-set seed marker.
        with db.connect() as con:
            con.execute('alter table note_pages drop column deliverable')
        db.init(); db.init()
        self.assertEqual(workspace.read_page(page['id'])['deliverable'], 0)
        saved = workspace.update_page(page['id'], 0, {'deliverable': True})
        self.assertEqual(saved['revision'], 1)
        self.assertTrue(saved['deliverable']); self.assertFalse(saved['pinned'])
        with db.connect() as con:
            self.assertTrue(context_refs.search(con, 'Output')[0]['deliverable'])
        with self.assertRaises(workspace.Conflict) as conflict:
            workspace.update_page(page['id'], 0, {'deliverable': False})
        self.assertTrue(conflict.exception.snapshot['deliverable'])
        with self.assertRaises(ValueError):
            workspace.update_page(page['id'], 1, {'deliverable': 'true'})
        with mock.patch.object(context_refs, 'replace_index', side_effect=RuntimeError('index failure')):
            with self.assertRaises(RuntimeError):
                workspace.update_page(page['id'], 1, {'deliverable': False, 'pinned': True})
        self.assertEqual(workspace.read_page(page['id']), saved)
        updated = workspace.update_page(page['id'], 1, {'pinned': True})
        self.assertTrue(updated['deliverable']); self.assertTrue(updated['pinned'])
        workspace.update_page(page['id'], 2, {'deliverable': False})
        self.assertTrue(workspace.read_page(page['id'])['pinned'])

    def test_notes_list_content_dates_ignore_migration(self):
        from mn import meeting_document
        mid = db.create_meeting('Atlas', start_ts=100)
        with db.connect() as con:
            con.execute("insert into notes(meeting_id,offset_s,text,created_at,updated_at) values(?,10,'Legacy',120,130)", (mid,))
        db.init()
        def stamp():
            return next(meeting['notes_updated_at'] for meeting in workspace.contents('atlas')['meetings'] if meeting['id'] == mid)
        self.assertEqual(stamp(), 130)
        with db.connect() as con:
            con.execute('update meeting_documents set created_at=99999,updated_at=99999 where meeting_id=?', (mid,))
            con.execute("insert into summaries(meeting_id,source,markdown,created_at,updated_at) values(?,'local','Summary',150,160)", (mid,))
        self.assertEqual(stamp(), 160)
        with db.connect() as con:
            con.execute('update meeting_documents set revision=1,created_at=120,updated_at=170 where meeting_id=?', (mid,))
        self.assertEqual(stamp(), 170)
        with db.connect() as con:
            con.execute('update summaries set revision=1,updated_at=180 where meeting_id=?', (mid,))
        self.assertEqual(stamp(), 180)
        with mock.patch.object(db.time, 'time', return_value=190):
            db.save_summary(mid, 'local', 'Regenerated', 'offline-test')
        self.assertEqual(stamp(), 190, 'regeneration created_at can be newer than human updated_at')
        empty = db.create_meeting('Atlas empty', start_ts=90)
        meeting_document.read(empty)
        dates = {meeting['id']: meeting['notes_updated_at'] for meeting in workspace.contents('atlas')['meetings']}
        self.assertEqual(dates[empty], 90)

    def test_rich_validation(self):
        for url in ['javascript:alert(1)', 'data:text/html,bad', 'https://user@host/', 'https://host/\n', '/relative', 'file:///etc/passwd']:
            body = richdoc.from_markdown('Text')
            body['content'][0]['content'][0]['marks'] = [{'type': 'link', 'attrs': {'href': url}}]
            with self.assertRaises(ValueError):
                richdoc.validate(body)
        for url in ['https://example.org', 'http://localhost:8787', 'mailto:me@example.org']:
            self.assertTrue(richdoc.safe_url(url))
        for body in [{'type': 'doc', 'content': [{'type': 'html', 'text': '<script>'}]},
                     {'type': 'doc', 'attrs': {'onclick': 'bad'}, 'content': [{'type': 'paragraph'}]},
                     {'type': 'doc', 'content': [{'type': 'heading', 'attrs': {'level': 99}}]},
                     richdoc.from_markdown('x' * 200001)]:
            with self.assertRaises(ValueError):
                richdoc.validate(body)
        deep = {'type': 'paragraph'}
        for _ in range(35):
            deep = {'type': 'blockquote', 'content': [deep]}
        with self.assertRaises(ValueError):
            richdoc.validate({'type': 'doc', 'content': [deep]})
        text = richdoc.to_markdown(richdoc.from_markdown('[safe](https://example.org) ++under++'))
        self.assertIn('++under++', text)
        self.assertIn('[safe](https://example.org)', text)


if __name__ == '__main__':
    unittest.main()
