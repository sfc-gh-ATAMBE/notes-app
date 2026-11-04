"""Synthetic read-only discovery contract; never opens live data or calls a model."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, db, knowledge, local_graph, resources, server, workspace


class RelationshipsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', root),
                        patch.object(config, 'CONFIG_PATH', root / 'config.json'),
                        patch.object(db, 'DB_PATH', root / 'test.db'),
                        patch.object(knowledge.snow, 'has_session', return_value=False)]
        for item in self.patches:
            item.start()
        db.init()
        self.client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        for key in ('hub', 'neighbor'):
            resources.mutate(resources.create, 'concept', {'title': key, 'attribution': 'fixture'}, key)
        self.link('incoming', 'concept:neighbor', 'concept:hub')
        self.link('outgoing', 'concept:hub', 'concept:neighbor')

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def link(self, key, source, target):
        return resources.mutate(resources.create, 'edge', {'source_ref': source, 'target_ref': target,
            'relation': 'related_to', 'attribution': 'synthetic', 'description': '<script>untrusted</script>'}, key)

    def read(self, **kwargs):
        with db.connect() as con:
            con.execute('begin')
            return local_graph.relationships(con, focus='concept:hub', **kwargs)

    def test_direction_evidence_parity_and_read_only(self):
        with db.connect() as con:
            before = con.total_changes
            result = local_graph.relationships(con, focus='concept:hub', audience='ui')
            self.assertEqual(con.total_changes, before)
        self.assertEqual(result['edges'], self.read(audience='agent')['edges'])
        self.assertEqual(result['nodes'], self.read(audience='agent')['nodes'])
        incoming = self.read(direction='incoming')['edges']
        self.assertEqual(incoming[0]['source_ref'], 'concept:neighbor')
        self.assertEqual(incoming[0]['target_ref'], 'concept:hub')
        self.assertEqual(incoming[0]['direction'], 'incoming')
        self.assertEqual(incoming[0]['review_state'], 'asserted')
        self.assertFalse(incoming[0]['independently_verified'])
        self.assertIn('evidence', incoming[0])
        self.assertEqual(self.read(direction='outgoing')['edges'][0]['id'], 'outgoing')
        with db.connect() as con:
            forward, _ = local_graph.forward(con, 'concept:hub')
        self.assertEqual([edge['id'] for edge in forward], ['outgoing'])

    def test_high_degree_cycle_pages_and_stale_cursor(self):
        for index in range(103):
            key = f'n{index}'
            resources.mutate(resources.create, 'concept', {'title': key, 'attribution': 'fixture'}, key)
            self.link(f'edge{index:03}', 'concept:' + key, 'concept:hub')
        # Incoming/outgoing pair is a cycle; manual self-edges remain disallowed.
        first = self.read(limit=7)
        cursor, ids = first['next_cursor'], [edge['id'] for edge in first['edges']]
        while cursor:
            page = self.read(limit=7, cursor=cursor)
            ids.extend(edge['id'] for edge in page['edges'])
            cursor = page['next_cursor']
        self.assertEqual(len(ids), 105)
        self.assertEqual(len(set(ids)), 105)
        self.assertEqual(ids, sorted(ids))
        resources.mutate(resources.update, 'concept', 'neighbor', 0, {'title': 'Changed'})
        with self.assertRaises(workspace.Conflict):
            self.read(cursor=first['next_cursor'])
        response = self.client.get('/api/knowledge/relationships', params={'focus': 'concept:hub', 'cursor': first['next_cursor']})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json()['document']['restart_required'])

    def test_inference_trust_filters_and_stable_derived_ids(self):
        with db.connect() as con:
            base = local_graph.compose(con)
        claims = [{'id': key, 'entity_id': 'concept:hub', 'person_id': 'synthetic',
                   'workstream_id': None, 'relation': 'responsible', 'decision': decision,
                   'outdated': outdated, 'confidence': .7, 'source_id': 'concept:neighbor',
                   'description': 'Unconfirmed', 'quote': 'Synthetic quote', 'revision': 2, 'kind': 'inferred'}
                  for key, decision, outdated in [('pending', 'pending', False), ('accepted', 'accepted', False),
                                                  ('old', 'accepted', True), ('rejected', 'rejected', False)]]
        # Same composition consumed by UI and agent; fixtures don't need persisted model claims.
        with db.connect() as con:
            graph = local_graph.compose(con, claims)
        graph.update(coverage=base['coverage'])
        with patch.object(knowledge, 'snapshot_from', return_value=graph):
            self.assertEqual({e['id'] for e in self.read()['edges']}, {'incoming', 'outgoing', 'claim:accepted'})
            ui = self.read(audience='ui')
            self.assertEqual({e['review_state'] for e in ui['edges']}, {'asserted', 'accepted', 'pending', 'outdated'})
            self.assertNotIn('claim:rejected', {e['id'] for e in ui['edges']})
            all_edges = self.read(include_pending=True, include_outdated=True, include_rejected=True)['edges']
            claim = next(e for e in all_edges if e['id'] == 'claim:pending')
            self.assertEqual(claim['evidence']['quote'], 'Synthetic quote')
            self.assertEqual(claim['revision'], 2)
            self.assertEqual(len(all_edges), 6)
        mid = db.create_meeting('Synthetic')
        with db.connect() as con:
            con.execute('update meetings set workstream_id=? where id=?', ('other', mid))
            one = local_graph.compose(con)
            con.execute('update meetings set workstream_manual=1 where id=?', (mid,))
            two = local_graph.compose(con)
        # Label changes don't change identity for the same canonical source/relation.
        with db.connect() as con:
            con.execute('insert into context_links values(?,?,?,?)', ('concept:hub', '', 'concept:neighbor', 'First label'))
            old = next(e for e in local_graph.compose(con)['edges'] if e['provenance'] == 'authored')
            con.execute('update context_links set label=?', ('New label',))
            new = next(e for e in local_graph.compose(con)['edges'] if e['provenance'] == 'authored')
        self.assertEqual(old['id'], new['id'])
        self.assertNotEqual(old['label'], new['label'])
        self.assertTrue(one['edges'] and two['edges'])

    def test_legacy_alias_discovers_canonical_block_without_reversing_edge(self):
        mid = db.create_meeting('Alias fixture')
        db.add_note(mid, 'Preserved note', 1)
        with db.connect() as con:
            alias = con.execute('select id,block_ids from meeting_note_aliases where meeting_id=?', (mid,)).fetchone()
            block = json.loads(alias['block_ids'])[0]
            original_ref = f"note:{mid}:{alias['id']}"
            canonical = f'document:{mid}:{block}'
            con.execute('insert into context_links values(?,?,?,?)', ('concept:hub', '', original_ref, 'Legacy alias'))
            result = local_graph.relationships(con, focus=canonical, direction='incoming')
        authored = next(edge for edge in result['edges'] if edge['provenance'] == 'authored')
        self.assertEqual(authored['source_ref'], 'concept:hub')
        self.assertEqual(authored['target_ref'], original_ref)
        self.assertEqual(authored['canonical_target_ref'], canonical)
        self.assertEqual(authored['direction'], 'incoming')
        self.assertEqual(result['focus']['ref'], canonical)

    def test_validated_api_filters_archive_and_invalid_cursors(self):
        self.assertEqual(self.read(query='neighbor', provenance='manual', node_type='concept')['total'], 2)
        self.assertEqual(self.read(query='absent')['total'], 0)
        resources.mutate(resources.update, 'concept', 'neighbor', 0, {'archived': True})
        self.assertEqual(self.read()['total'], 0)
        self.assertEqual(self.read(include_archived=True)['total'], 2)
        for params in ({'limit': 101}, {'direction': 'reverse'}, {'focus': 'bogus'}, {'cursor': '%%%bad'},
                       {'audience': 'executor'}, {'review': 'fact'}, {'query': 'a' * 201}):
            self.assertEqual(self.client.get('/api/knowledge/relationships', params=params).status_code, 422)
        self.assertEqual(self.client.get('/api/knowledge/relationships?focus=concept:unknown').status_code, 404)


if __name__ == '__main__':
    unittest.main()
