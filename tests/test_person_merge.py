"""Person merge/archive through the knowledge API, with synthetic people only."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from mn import config, db, knowledge, server


class PersonMergeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        directory = Path(self.temp.name)
        self.patches = [mock.patch.object(config, 'DATA_DIR', directory),
                        mock.patch.object(config, 'CONFIG_PATH', directory / 'config.json'),
                        mock.patch.object(db, 'DB_PATH', directory / 'meetings.db')]
        for patch in self.patches:
            patch.start()
        db.init()
        self.client = TestClient(server.app, base_url='http://127.0.0.1:8765')
        with db.connect() as con:
            self.full = knowledge.person(con, 'Mark Dupont', 'calendar:a', [('email', '', 'mark.dupont@example.com')])
            self.bare = knowledge.person(con, 'Mark', 'unresolved:meeting:m1', verified=False)
            self.email = knowledge.person(con, 'mark.dupont@example.com', 'unresolved:todo:t1',
                                          [('email', '', 'mark.dupont@example.com')], verified=False)
            con.execute("insert into knowledge_participants values('calendar:a',?,'invited','2026-11-01','')", (self.full,))
            con.execute("insert into knowledge_participants values('calendar:a',?,'invited','2026-11-01','')", (self.bare,))
            con.execute("insert into knowledge_participants values('calendar:b',?,'invited','2026-11-02','')", (self.bare,))
            con.execute("""insert into manual_edges values('e1',?,'client:c1','about','d','','manual',0,0,?,?)""",
                        ('person:' + self.bare, time.time(), time.time()))

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def test_merge_moves_references_and_redirects_reingest(self):
        r = self.client.post(f'/api/knowledge/people/{self.full}/merge', json={'duplicates': [self.bare, self.email]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted(r.json()['merged']), sorted([self.bare, self.email]))
        self.assertIn('Mark', r.json()['aliases'])
        with db.connect() as con:
            self.assertEqual({row[0] for row in con.execute('select id from people')}, {self.full})
            self.assertEqual(con.execute('select count(*) from knowledge_participants where person_id=?', (self.full,)).fetchone()[0], 2)
            self.assertEqual(con.execute('select source_ref from manual_edges').fetchone()[0], 'person:' + self.full)
            # Same unresolved source again must land on the kept node, not recreate the duplicate.
            self.assertEqual(knowledge.person(con, 'Mark', 'unresolved:meeting:m1', verified=False), self.full)
            self.assertEqual(con.execute('select count(*) from people').fetchone()[0], 1)

    def test_merge_can_set_full_name_and_rejects_unknown(self):
        r = self.client.post(f'/api/knowledge/people/{self.bare}/merge', json={'duplicates': [self.full], 'name': 'Mark Dupont'})
        self.assertEqual(r.json()['name'], 'Mark Dupont')
        self.assertNotIn('Mark Dupont', r.json()['aliases'])
        self.assertEqual(self.client.post(f'/api/knowledge/people/{self.bare}/merge', json={'duplicates': ['person-nope']}).status_code, 404)

    def test_archive_hides_and_restores(self):
        self.assertEqual(self.client.post(f'/api/knowledge/people/{self.email}/archive', json={}).status_code, 200)
        self.assertNotIn(self.email, [p['id'] for p in self.client.get('/api/knowledge/people').json()])
        self.assertIn(self.email, [p['id'] for p in self.client.get('/api/knowledge/people?include_archived=true').json()])
        self.client.post(f'/api/knowledge/people/{self.email}/archive', json={'archived': False})
        self.assertIn(self.email, [p['id'] for p in self.client.get('/api/knowledge/people').json()])


if __name__ == '__main__':
    unittest.main()
