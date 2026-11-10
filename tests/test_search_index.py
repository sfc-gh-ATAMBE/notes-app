"""Unified search ranker on a temp DB; embeddings and Drive are faked, never called for real."""
import json
import uuid
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from mn import config, db, search_index


def doc(*paragraphs):
    return {'type': 'doc', 'content': [{'type': 'paragraph', 'attrs': {'blockId': str(uuid.uuid4())},
                                        'content': [{'type': 'text', 'text': p}]} for i, p in enumerate(paragraphs)]}


class Ranker(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 'db.sqlite'),
                        patch.object(search_index, '_migrated', False), patch.object(search_index, '_last_sync', 0.0)]
        for item in self.patches:
            item.start()
        search_index._vectors['key'] = None
        search_index._query_vecs.clear()
        db.init()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def meeting(self, title, segments=(), notes=None):
        mid = db.create_meeting(title=title, start_ts=1000.0)
        db.replace_segments(mid, 'local', [{'start': i * 5.0, 'end': i * 5.0 + 4, 'speaker': 'Others', 'text': t}
                                           for i, t in enumerate(segments)])
        if notes:
            with db.connect() as con:
                con.execute('insert or replace into meeting_documents(meeting_id,body_json,created_at,updated_at) values(?,?,1,1)',
                            (mid, json.dumps(doc(*notes))))
        return mid

    def ids(self, q, **kw):
        return [r['id'] for r in search_index.query(q, **kw)['results']]

    def no_semantic(self, texts):
        raise RuntimeError('no session')

    def test_title_phrase_ranks_first(self):
        a = self.meeting('Weekly sync', ['we talked about pricing model changes and pricing model risk'])
        b = self.meeting('Pricing model review', ['short chat'])
        self.assertEqual(self.ids('pricing model', embed=self.no_semantic)[0], 'meeting:' + b)
        self.assertIn('meeting:' + a, self.ids('pricing model', embed=self.no_semantic))

    def test_frequency_ranks_higher(self):
        few = self.meeting('Alpha', ['the airline data model came up once'])
        many = self.meeting('Beta', ['airline data model', 'airline data model again', 'more on the airline data model'])
        self.assertEqual(self.ids('airline data model', embed=self.no_semantic)[:2], ['meeting:' + many, 'meeting:' + few])

    def test_notes_and_transcript_deep_links(self):
        mid = self.meeting('Gamma', ['nothing here', 'we discussed the quokka launch'], notes=['Intro', 'Quokka decision recorded'])
        results = search_index.query('quokka', embed=self.no_semantic)['results']
        self.assertEqual(results[0]['id'], 'meeting:' + mid)
        self.assertTrue(results[0]['url'].startswith('#/m/' + mid + '?'))
        self.assertIn('[quokka', results[0]['snippet'].lower())

    def test_pages_and_linked_docs_searchable(self):
        from mn import workspace
        workspace.create_page('Roadmap draft', 'other', doc('The zephyr initiative timeline'))
        with search_index._connect() as con:
            con.execute("insert into linked_docs(identity,url,title,text,hash,status,fetched_at) values('drive:x','https://docs.google.com/document/d/x','Spec','zephyr spec body','h','ok',1)")
            con.commit()
        scopes = {r['scope'] for r in search_index.query('zephyr', embed=self.no_semantic)['results']}
        self.assertEqual(scopes, {'page', 'linked'})

    def test_semantic_only_match_surfaces_and_queue_drains(self):
        mid = self.meeting('Delta', ['the customer wants lower cost per seat'])
        search_index.sync(force=True)
        self.assertGreater(search_index.pending_count(), 0)
        vec = np.ones(4, np.float32) / 2
        self.assertGreater(search_index.embed_pending(embed=lambda texts: [vec] * len(texts)), 0)
        self.assertEqual(search_index.pending_count(), 0)
        found = search_index.query('budget pricing', embed=lambda texts: [vec])
        self.assertEqual(found['semantic'], 'on')
        self.assertIn('meeting:' + mid, [r['id'] for r in found['results']])

    def test_without_session_keyword_still_complete(self):
        mid = self.meeting('Epsilon', ['zebra crossing'])
        found = search_index.query('zebra', embed=self.no_semantic)
        self.assertEqual(found['semantic'], 'off')
        self.assertEqual([r['id'] for r in found['results']], ['meeting:' + mid])

    def test_reindex_on_change_and_delete(self):
        mid = self.meeting('Zeta', ['first words'])
        self.assertTrue(self.ids('first', embed=self.no_semantic))
        db.replace_segments(mid, 'local', [{'start': 0, 'end': 1, 'speaker': 'Others', 'text': 'second words'}])
        search_index.sync(force=True)
        self.assertFalse(self.ids('first', embed=self.no_semantic))
        db.update_meeting(mid, status='deleted')
        search_index.sync(force=True)
        self.assertFalse(self.ids('second', embed=self.no_semantic))

    def test_linked_fetch_uses_read_only_reader(self):
        with db.connect() as con:
            con.execute('''insert into local_resources(id,title,kind,url,identity,locators_json,description,attribution,
                           unresolved_names_json,created_at,updated_at) values('r1','Design doc','document',
                           'https://docs.google.com/document/d/abcdefghijk12/edit?tab=t.0','i1','[]','','user','[]',1,1)''')
        calls = []
        class Reader:
            sessions = {}
        def sections(reader, source):
            calls.append(source['id'])
            return [{'id': 't', 'locator': {'tabId': 't'}}], None
        with patch('mn.task_sources.sections', sections), \
                patch('mn.task_sources.read_section', lambda r, s, sec: {'text': 'walrus architecture'}):
            self.assertEqual(search_index.refresh_linked(reader_factory=Reader), 1)
        self.assertEqual(calls, ['abcdefghijk12'])
        self.assertEqual([r['scope'] for r in search_index.query('walrus', embed=self.no_semantic)['results']], ['linked'])


if __name__ == '__main__':
    unittest.main()
