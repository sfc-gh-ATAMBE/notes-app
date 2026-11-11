"""Archived workstreams: hidden from direct views, kept in the graph, findable but ranked low."""
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mn import config, context_refs, db, local_graph, richdoc, search_index, workspace


class WorkstreamArchive(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 'db.sqlite'),
                        patch.object(search_index, '_migrated', False), patch.object(search_index, '_last_sync', 0.0)]
        for item in self.patches:
            item.start()
        db.init()
        self.parent = workspace.create_stream('Old program')['id']
        self.child = workspace.create_stream('Old child', self.parent)['id']
        self.live = workspace.create_stream('New program')['id']

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def archive(self):
        revision = next(s for s in workspace.stream_list() if s['id'] == self.parent)['revision']
        workspace.update_stream(self.parent, revision, {'archived': True})

    def test_archiving_parent_hides_branch_and_restores(self):
        self.archive()
        flags = {s['id']: s['archived_effective'] for s in workspace.stream_list()}
        self.assertTrue(flags[self.parent] and flags[self.child])
        self.assertFalse(flags[self.live])
        revision = next(s for s in workspace.stream_list() if s['id'] == self.parent)['revision']
        workspace.update_stream(self.parent, revision, {'archived': False})
        self.assertFalse(any(s['archived_effective'] for s in workspace.stream_list()))

    def test_todos_flagged_kept_and_suggestions_hidden(self):
        db.save_todos([{'id': uuid.uuid4().hex, 'title': 'old task', 'body': '', 'done': False, 'workstream_id': self.child},
                       {'id': uuid.uuid4().hex, 'title': 'new task', 'body': '', 'done': False, 'workstream_id': self.live}], None)
        self.archive()
        snap = db.todo_snapshot()
        flags = {t['title']: t['workstream_archived'] for t in snap['items']}
        self.assertEqual(flags, {'old task': True, 'new task': False})  # still present so saves never delete it

    def test_graph_entries_hidden_directly_but_reachable_by_link(self):
        old_page = workspace.create_page('Customer plan', self.child, richdoc.EMPTY)
        self.archive()
        with db.connect() as con:
            self.assertTrue(context_refs.resolve(con, 'page:' + old_page['id'])['archived'])
            self.assertTrue(context_refs.resolve(con, 'workstream:' + self.child)['archived'])
            listed = local_graph.relationships(con, query='Customer plan')
            focused = local_graph.relationships(con, focus='workstream:' + self.child)
        self.assertEqual(listed['total'], 0)
        self.assertTrue(any('page:' + old_page['id'] in (e['source_ref'], e['target_ref']) for e in focused['edges']))

    def test_search_ranks_archived_lower_but_still_finds_it(self):
        old = workspace.create_page('Pricing strategy', self.child, richdoc.from_markdown('pricing pricing pricing'))
        new = workspace.create_page('Notes', self.live, richdoc.from_markdown('pricing mention'))
        self.archive()
        no_semantic = lambda texts: (_ for _ in ()).throw(RuntimeError())
        results = search_index.query('pricing', embed=no_semantic)['results']
        ids = [r['id'] for r in results]
        self.assertEqual(ids, ['page:' + new['id'], 'page:' + old['id']])
        self.assertTrue(results[1]['archived'])


if __name__ == '__main__':
    unittest.main()
