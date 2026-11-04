"""Disposable canonical graph tests; no model, network, live database or Keychain."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, context_refs as refs, db, knowledge, local_graph, resources, resource_secrets, richdoc, server, task_context, workspace


class ResourcesTest(unittest.TestCase):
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

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def create(self, kind='resource', key='doc', **fields):
        defaults = {'title': 'Reference', 'attribution': 'user supplied'}
        if kind == 'resource':
            defaults.update(kind='document', url='https://docs.google.com/document/d/example/edit?tab=t.1#heading=h.2')
        return resources.mutate(resources.create, kind, {**defaults, **fields}, key)

    def link(self, source, target, relation='about', key=None):
        return resources.mutate(resources.create, 'edge', {'source_ref': source, 'target_ref': target,
            'relation': relation, 'attribution': 'PM declaration', 'description': 'Topic association, not verified identity'}, key)

    def test_idempotent_migrations_preserve_existing_authorities_and_backup(self):
        mid = db.create_meeting('Preserve')
        db.add_note(mid, 'Original', 17.25)
        before = db.get_meeting_document(mid)
        self.create()
        with db.connect() as con:
            con.execute('drop table local_resources')
        db.init(); db.init()
        self.assertEqual(db.get_meeting_document(mid), before)
        backup = self.path / 'meetings.pre-resources-v1.db'
        self.assertTrue(backup.exists())
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with db.connect() as con:
            resources.migrate(con); resources.migrate(con)
            self.assertEqual(con.execute('select count(*) from workstreams').fetchone()[0], 5)

    def test_duplicate_object_locators_revision_and_archive(self):
        original = self.create()['record']
        duplicate = self.create(key='second', title='Never overwrite', url='https://docs.google.com/document/d/example/edit?tab=t.2#heading=h.3')
        self.assertFalse(duplicate['created'])
        self.assertEqual(duplicate['record'], original)
        locators = original['locators'] + [{'url': 'https://docs.google.com/document/d/example/edit?tab=t.2#heading=h.3', 'label': 'Other section'}]
        changed = resources.mutate(resources.update, 'resource', 'doc', 0, {'locators': locators})
        self.assertEqual(len(changed['locators']), 2)
        with self.assertRaises(workspace.Conflict):
            resources.mutate(resources.update, 'resource', 'doc', 0, {'title': 'Stale'})
        with self.assertRaises(workspace.Conflict):
            self.create(url='https://example.com/another')
        with self.assertRaises(ValueError):
            resources.mutate(resources.update, 'resource', 'doc', 1, {'url': 'https://example.com/another'})
        changed = resources.mutate(resources.update, 'resource', 'doc', 1, {'archived': True})
        with db.connect() as con:
            self.assertTrue(refs.resolve(con, 'resource:doc')['archived'])
            self.assertEqual(resources.list_records(con, 'resource')['items'], [])
            self.assertEqual(resources.list_records(con, 'resource', include_archived=True)['items'][0], changed)

    def test_safe_urls_and_no_secret_metadata(self):
        for url in ['https://docs.google.com/spreadsheets/d/s/edit?gid=0#gid=0',
                    'https://docs.google.com/presentation/d/p/edit#slide=id.p1']:
            self.assertEqual(resources.safe_url(url)[0], url)
        url = 'https://demo.example/path?password=SECRET&unfamiliar=TOKEN&tab=t.1#password=HIDDEN'
        self.create(kind='resource', key='demo', url=url)
        with db.connect() as con:
            public = resources.read(con, 'resource', 'demo')
            self.assertEqual(public['url'], 'https://demo.example/path?tab=t.1')
            self.assertNotIn('SECRET', json.dumps(public))
        safe, _, private = resources.safe_url('https://a.zoom.us/rec/share/CAPABILITY?pwd=PASSWORD')
        self.assertEqual(safe, 'https://a.zoom.us/rec/share')
        self.assertTrue(private)
        for url in ['file:///etc/passwd', 'javascript:alert(1)', '//evil.com', 'https://a:b@example.com/path',
                    'https://example.com/a/../b', 'https://example.com/%2e%2e/b', 'https://example.com/a%2fb',
                    'https://example.com/%252e', 'https://example.com/a\\b', 'https://example.com:bad/a',
                    'https://example.com/a\n']:
            with self.assertRaises(ValueError, msg=url):
                resources.safe_url(url)
        for fields in [{'password': 'not allowed'}, {'description': 'See https://demo.example/?pwd=SECRET'},
                       {'kind': []}, {'locators': [{'url': 'https://example.com/unrelated'}]}, {'unresolved_names': [1]}]:
            with self.assertRaises(ValueError):
                self.create(key='bad', **fields)

    def test_recording_public_redacted_url_roundtrips_metadata_editor(self):
        original = resources.mutate(resources.create, 'resource', {'title': 'Recording', 'attribution': 'PM',
            'url': 'https://a.zoom.us/rec/share/SYNTHETIC-CAPABILITY?pwd=SYNTHETIC', 'kind': 'recording'}, 'recording')['record']
        response = self.http.put('/api/local-graph/resources/recording', json={
            'base_revision': original['revision'], 'fields': {'title': 'Corrected recording',
                'kind': original['kind'], 'url': original['url'], 'description': 'Manual description', 'attribution': 'PM'}})
        self.assertEqual(response.status_code, 200)
        changed = response.json()
        self.assertEqual(changed['identity'], original['identity'])
        self.assertEqual(changed['url'], 'https://a.zoom.us/rec/share')
        self.assertTrue(changed['private_access_required'])
        self.assertNotIn('SYNTHETIC', response.text)
        with self.assertRaises(ValueError):
            resources.mutate(resources.update, 'resource', 'recording', 1,
                             {'url': 'https://a.zoom.us/rec/share/DIFFERENT'})

    def test_durable_manual_edges_missing_archived_and_no_responsibility_invention(self):
        self.create()
        self.create('client', 'client', title='Contoso')
        self.create('concept', 'abc', title='Activity-Based Costing')
        manual = self.link('resource:doc', 'workstream:atlas')['record']
        page = workspace.create_page('Author', 'other', richdoc.from_markdown('[Doc](#/ref/resource:doc)'))
        with db.connect() as con:
            self.assertEqual(len(refs.graph(con, 'resource:doc')['backlinks']), 1)
            self.assertEqual(refs.graph(con, 'resource:doc')['links'][0]['provenance'], 'manual')
        workspace.update_page(page['id'], 0, {'body': richdoc.EMPTY})
        with db.connect() as con:
            self.assertEqual(resources.manual_edges(con)[0], manual)
        duplicate = self.link('resource:doc', 'workstream:atlas')
        self.assertFalse(duplicate['created'])
        for target in ['person:missing', 'page:missing']:
            with self.assertRaises(ValueError):
                self.link('resource:doc', target)
        with self.assertRaises(ValueError):
            self.link('resource:doc', 'client:client', 'owns')
        with self.assertRaises(ValueError):
            self.link('resource:doc', 'resource:doc')
        resources.mutate(resources.update, 'client', 'client', 0, {'archived': True})
        with self.assertRaises(ValueError):
            self.link('resource:doc', 'client:client')
        with db.connect() as con:
            con.execute("delete from workstreams where id='atlas'")
            edge = refs.graph(con, 'resource:doc')['links'][0]
            self.assertEqual(edge['target']['availability'], 'missing')
        archived = resources.mutate(resources.update, 'edge', manual['id'], 0, {'archived': True})
        self.assertFalse(archived['independently_verified'])
        with db.connect() as con:
            self.assertEqual(resources.manual_edges(con), [])
            self.assertEqual(resources.manual_edges(con, include_archived=True)[0]['id'], manual['id'])

    def test_search_resolve_person_unresolved_names_and_no_read_writes(self):
        self.create(unresolved_names=['Priya Raman', 'Mark Dupont'])
        self.create('client', 'client', title='Client')
        self.create('concept', 'concept', title='Concept')
        with db.connect() as con:
            person = knowledge.person(con, 'Known person', 'test', [], verified=False)
            before = con.total_changes
            for ref in ['resource:doc', 'client:client', 'concept:concept', 'person:' + person, 'workstream:atlas']:
                self.assertEqual(refs.parse(ref), ref)
                self.assertEqual(refs.resolve(con, ref)['availability'], 'metadata_only')
                richdoc.validate(richdoc.from_markdown('[Link](' + refs.href(ref) + ')'))
            found = refs.search(con, 'Reference')
            self.assertEqual(found[0]['ref'], 'resource:doc')
            self.assertEqual(con.total_changes, before)
            self.assertEqual(con.execute('select count(*) from people').fetchone()[0], 1)
            self.assertEqual(refs.resolve(con, 'resource:doc')['metadata']['unresolved_names'], ['Priya Raman', 'Mark Dupont'])

    def test_task_full_chunks_metadata_honesty_bounded_forward_no_incoming_crawl(self):
        self.create()
        db.save_todos([{'id': 'task1234', 'title': 'Task', 'body': 'Text', 'done': False}])
        task_context.update('task1234', 0, [{'ref': 'resource:doc', 'label': 'Document'}])
        self.link('resource:doc', 'workstream:atlas')
        self.link('workstream:forecast-review', 'resource:doc')
        child = workspace.create_stream('Child', 'atlas')
        for index in range(6):
            workspace.create_page('Not automatically traversed ' + str(index), 'atlas', richdoc.EMPTY)
        with patch('urllib.request.urlopen', side_effect=AssertionError('No network')), patch.object(resource_secrets, 'keychain', side_effect=AssertionError('No secrets')):
            with db.connect() as con:
                manifest = task_context.manifest(con, 'task1234', 3, 50)
                identities = {item['ref'] for item in manifest['resources']}
                self.assertIn('workstream:atlas', identities)
                self.assertIn('workstream:' + child['id'], identities)
                self.assertNotIn('workstream:forecast-review', identities)
                self.assertFalse(any(ref.startswith('page:') for ref in identities))
                chunk = task_context.chunk(con, 'task1234', 'resource:doc')
                self.assertIn('external content not retrieved', chunk['resource']['coverage'].lower())
                self.assertEqual(chunk['resource']['availability'], 'metadata_only')
                self.assertFalse(json.loads(chunk['chunk'])['content']['independently_verified'])
                bounded = task_context.manifest(con, 'task1234', 0, 1)
                self.assertFalse(bounded['complete'])
        resources.mutate(resources.update, 'resource', 'doc', 0, {'description': 'x' * 4000, 'locators': [
            {'url': 'https://docs.google.com/document/d/example/edit?tab=t.' + str(index), 'label': 'y' * 500} for index in range(40)]})
        with db.connect() as con:
            first = task_context.chunk(con, 'task1234', 'resource:doc')
            self.assertIsNotNone(first['next_offset'])
        resources.mutate(resources.update, 'resource', 'doc', 1, {'archived': True})
        with db.connect() as con:
            with self.assertRaises(workspace.Conflict):
                task_context.chunk(con, 'task1234', 'resource:doc', first['next_offset'], first['resource']['content_hash'])

    def test_composite_graph_typed_edges_separates_manual_and_inference(self):
        self.create()
        self.link('resource:doc', 'workstream:atlas')
        with db.connect() as con:
            person = knowledge.person(con, 'Known', 'test')
            con.execute('insert into resource_secret_refs values(?,?,?,?)', ('doc', 'opaque-secret-reference', 1, 1))
            composite = local_graph.compose(con, [{'id': 'claim', 'entity_id': 'resource:doc', 'person_id': person,
                'workstream_id': 'atlas', 'relation': 'owns', 'manual': False, 'decision': 'pending',
                'outdated': False, 'confidence': 0.5, 'source_id': 'resource:doc', 'description': 'Proposed', 'kind': 'responsibility'}])
        self.assertEqual({edge['provenance'] for edge in composite['edges']}, {'manual', 'inference'})
        self.assertTrue(all('node_type' in node for node in composite['nodes']))
        self.assertNotIn('opaque-secret-reference', json.dumps(composite))
        snap = knowledge.snapshot()
        self.assertIn('resource:doc', {node['id'] for node in snap['nodes']})
        self.assertNotIn('opaque-secret-reference', json.dumps(snap))

    def test_api_validation_conflicts_security_pagination_archive(self):
        url = '/api/local-graph/resources'
        body = {'id': 'api', 'fields': {'title': 'API', 'kind': 'web', 'url': 'https://example.com/?password=HIDDEN', 'attribution': 'PM'}}
        result = self.http.post(url, json=body)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('HIDDEN', result.text)
        for invalid in [{**body, 'password': 'SECRET'}, {**body, 'fields': {**body['fields'], 'password': 'SECRET'}}, {**body, 'id': '../bad'}, {**body, 'fields': {**body['fields'], 'kind': {}}}]:
            self.assertEqual(self.http.post(url, json=invalid).status_code, 422)
        self.assertEqual(self.http.put(url + '/api', json={'base_revision': True, 'fields': {'title': 'Bad'}}).status_code, 422)
        self.assertEqual(self.http.put(url + '/api', json={'base_revision': 1, 'fields': {'title': 'Stale'}}).status_code, 409)
        self.assertEqual(self.http.get(url + '/missing').status_code, 404)
        self.assertEqual(self.http.get(url, params={'limit': 1000}).status_code, 422)
        self.assertEqual(self.http.get('/api/local-graph/bad').status_code, 422)
        self.assertEqual(self.http.post(url, json=body, headers={'origin': 'https://evil.example'}).status_code, 403)
        self.assertEqual(self.http.get(url, headers={'host': 'evil.example'}).status_code, 403)
        self.assertEqual(self.http.put(url + '/api', json={'base_revision': 0, 'fields': {'archived': True}}).status_code, 200)
        self.assertEqual(self.http.get(url).json()['items'], [])
        self.assertEqual(len(self.http.get(url, params={'include_archived': True}).json()['items']), 1)
        self.assertEqual(self.http.delete(url + '/api').status_code, 405)

    def test_explicit_secret_store_import_conflicts_and_exclusion(self):
        self.create(key='demo', url='https://demo.example/path?password=SECRET')
        secret_file = self.path / 'secret.json'
        secret_file.write_text(json.dumps({'password': 'SECRET', 'access_url': 'https://demo.example/path?password=SECRET'}))
        secret_file.chmod(0o600)
        vault = {}
        def keychain(operation, key, value=None):
            if operation == 'set':
                vault[key] = value
            else:
                return vault[key]
        with patch.object(resource_secrets, 'keychain', side_effect=keychain):
            with self.assertRaises(ValueError):
                resource_secrets.import_file('demo', 0, secret_file)
            stored = resource_secrets.import_file('demo', 0, secret_file, authorized=True)
            self.assertEqual(stored, {'stored': True, 'revision': 1})
            with self.assertRaises(workspace.Conflict):
                resource_secrets.store('demo', 0, {'password': 'OTHER'}, authorized=True)
            with self.assertRaises(ValueError):
                resource_secrets.reveal('demo')
            self.assertEqual(resource_secrets.reveal('demo', authorized=True)['password'], 'SECRET')
            with self.assertRaises(ValueError):
                resource_secrets.store('demo', 1, {'access_url': 'https://other.example/'}, authorized=True)
            secret_file.chmod(0o644)
            with self.assertRaises(ValueError):
                resource_secrets.import_file('demo', 1, secret_file, authorized=True)
            symlink = self.path / 'link'
            symlink.symlink_to(secret_file)
            with self.assertRaises(ValueError):
                resource_secrets.import_file('demo', 1, symlink, authorized=True)
        self.assertNotIn('SECRET', json.dumps(knowledge.snapshot()))
        self.assertNotIn('SECRET', self.http.get('/api/local-graph/resources/demo').text)
        self.assertNotIn(b'SECRET', db.DB_PATH.read_bytes())

    def test_manual_records_survive_inference_apply_and_edge_changes_stale_chunks(self):
        self.create()
        manual = self.link('resource:doc', 'workstream:atlas')['record']
        db.save_todos([{'id': 'task1234', 'title': 'Task', 'body': '', 'done': False}])
        task_context.update('task1234', 0, [{'ref': 'resource:doc'}])
        with db.connect() as con:
            before = resources.read(con, 'resource', 'doc')
            knowledge.apply(con, {'entity_id': 'todo:task1234', 'manual': True, 'workstream_id': 'other'},
                            {'claims': [], 'assignment': None})
            self.assertEqual(resources.read(con, 'resource', 'doc'), before)
            self.assertEqual(resources.manual_edges(con)[0], manual)
            first = task_context.chunk(con, 'task1234', 'resource:doc')
        resources.mutate(resources.update, 'edge', manual['id'], 0, {'description': 'Corrected assertion'})
        with db.connect() as con:
            with self.assertRaises(workspace.Conflict):
                task_context.chunk(con, 'task1234', 'resource:doc', 0, first['resource']['content_hash'])

    def test_seed_contract_atomic_replay_and_seventeen_resources(self):
        def seed(con):
            records = [resources.create(con, 'resource', {'title': 'Supplied ' + str(index),
                'kind': 'web', 'url': 'https://example.com/reference/' + str(index),
                'attribution': 'PM supplied'}, 'seed-' + str(index)) for index in range(17)]
            client = resources.create(con, 'client', {'title': 'Client', 'attribution': 'PM supplied'}, 'seed-client')
            concept = resources.create(con, 'concept', {'title': 'Concept', 'attribution': 'PM supplied'}, 'seed-concept')
            for item in records:
                resources.create(con, 'edge', {'source_ref': item['record']['ref'], 'target_ref': 'workstream:atlas',
                    'relation': 'about', 'attribution': 'PM supplied'}, 'edge-' + item['record']['id'])
            return records, client, concept
        first = resources.mutate(seed)
        second = resources.mutate(seed)
        self.assertTrue(all(item['created'] for item in first[0]))
        self.assertFalse(any(item['created'] for item in second[0]))
        resources.mutate(resources.update, 'client', 'seed-client', 0, {'title': 'Human corrected title'})
        self.assertEqual(resources.mutate(seed)[1]['record']['title'], 'Human corrected title')
        with db.connect() as con:
            self.assertEqual(con.execute('select count(*) from local_resources').fetchone()[0], 17)
            page = resources.list_records(con, 'resource', limit=10)
            remaining = resources.list_records(con, 'resource', page['next_cursor'], 10)
            self.assertEqual(len(page['items']) + len(remaining['items']), 17)
        def failed_seed(con):
            resources.create(con, 'concept', {'title': 'Rolled back', 'attribution': 'PM'}, 'rollback')
            resources.create(con, 'edge', {'source_ref': 'concept:rollback', 'target_ref': 'person:absent',
                'relation': 'related_to', 'attribution': 'PM'})
        with self.assertRaises(ValueError):
            resources.mutate(failed_seed)
        with db.connect() as con:
            with self.assertRaises(KeyError):
                resources.read(con, 'concept', 'rollback')

    def test_forward_edge_cap_reports_omission_and_cycles(self):
        self.create()
        db.save_todos([{'id': 'task1234', 'title': 'Task', 'body': '', 'done': False}])
        task_context.update('task1234', 0, [{'ref': 'resource:doc'}])
        self.link('resource:doc', 'workstream:atlas')
        self.link('workstream:atlas', 'resource:doc', 'related_to')
        with db.connect() as con:
            for index in range(105):
                con.execute('insert into workstreams(id,name,parent_id,created_at,updated_at) values(?,?,?,?,?)',
                            ('child-' + str(index), 'Child', 'atlas', 1, 1))
            result = task_context.manifest(con, 'task1234', 5, 100)
            self.assertFalse(result['complete'])
            self.assertIn('forward_edge_limit', {item['reason'] for item in result['omissions']})
            self.assertLessEqual(len(result['resources']), 100)
            self.assertEqual(len({item['ref'] for item in result['resources']}), len(result['resources']))
            metadata = task_context.resource(con, 'resource:absent')['resource']
            self.assertEqual(metadata['coverage'], 'unavailable')

    def test_foreground_private_access_post_only_no_echo_or_model_payload(self):
        self.create(key='demo', url='https://demo.example/path', kind='resource')
        private = {'password': 'SYNTHETIC-PRIVATE', 'access_url': 'https://demo.example/path?password=SYNTHETIC-PRIVATE'}
        with patch.object(resource_secrets, 'keychain', return_value=json.dumps(private)) as helper:
            self.assertEqual(self.http.get('/api/local-graph/resources/demo/access').status_code, 405)
            absent = self.http.post('/api/local-graph/resources/demo/access', json={'action': 'reveal', 'authorized': True})
            self.assertEqual(absent.status_code, 404)
            helper.assert_not_called()
            with db.connect() as con:
                con.execute('insert into resource_secret_refs values(?,?,?,?)', ('demo', 'a' * 32, 1, 1))
            status = self.http.post('/api/local-graph/resources/demo/access', json={'action': 'status', 'authorized': True})
            self.assertTrue(status.json()['registered']); helper.assert_not_called()
            for action, field in [('reveal', 'password'), ('copy', 'password'), ('access', 'access_url')]:
                response = self.http.post('/api/local-graph/resources/demo/access', json={'action': action, 'authorized': True})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()[field], private[field])
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertEqual(set(response.json()), {field})
            for body in [{'action': 'reveal', 'authorized': False}, {'action': 'reveal', 'authorized': 'yes', 'password': private['password']}, {'action': 'store', 'authorized': True}]:
                response = self.http.post('/api/local-graph/resources/demo/access', json=body)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(private['password'], response.text)
            blocked = self.http.post('/api/local-graph/resources/demo/access', json={'action': 'reveal', 'authorized': True}, headers={'Origin': 'https://evil.example'})
            self.assertEqual(blocked.status_code, 403)
            self.assertNotIn(private['password'], json.dumps(knowledge.snapshot()))
            self.assertNotIn(private['password'], self.http.get('/api/local-graph/resources/demo').text)
            resources.mutate(resources.update, 'resource', 'demo', 0, {'archived': True})
            self.assertEqual(self.http.post('/api/local-graph/resources/demo/access', json={'action': 'reveal', 'authorized': True}).status_code, 422)

    def test_private_access_sanitizes_helper_failures_and_bad_identity(self):
        self.create()
        with db.connect() as con:
            con.execute('insert into resource_secret_refs values(?,?,?,?)', ('doc', 'a' * 32, 1, 1))
        with patch.object(resource_secrets, 'keychain', side_effect=ValueError('SYNTHETIC-PRIVATE')):
            result = self.http.post('/api/local-graph/resources/doc/access', json={'action': 'reveal', 'authorized': True})
            self.assertEqual(result.status_code, 422); self.assertNotIn('SYNTHETIC-PRIVATE', result.text)
        with patch.object(resource_secrets, 'keychain', return_value=json.dumps({'access_url': 'https://other.example/'})):
            self.assertEqual(self.http.post('/api/local-graph/resources/doc/access', json={'action': 'access', 'authorized': True}).status_code, 422)

    def test_parallel_manual_relations_do_not_flatten_in_task_manifest(self):
        self.create()
        first = self.link('resource:doc', 'workstream:atlas', 'supports')['record']
        second = self.link('resource:doc', 'workstream:atlas', 'about')['record']
        db.save_todos([{'id': 'task1234', 'title': 'Synthetic', 'body': '', 'done': False}])
        task_context.update('task1234', 0, [{'ref': 'resource:doc'}])
        with db.connect() as con:
            manifest = task_context.manifest(con, 'task1234')
            relations = [item for item in manifest['edges'] if item['source_ref'] == 'resource:doc'
                         and item['target_ref'] == 'workstream:atlas']
        self.assertEqual({item['id'] for item in relations}, {first['id'], second['id']})
        self.assertEqual({item['relation'] for item in relations}, {'supports', 'about'})
        self.assertTrue(all(item['provenance'] == 'manual' and item['attribution'] == 'PM declaration' for item in relations))

    def test_summary_authored_relations_match_composite_and_backlinks(self):
        self.create()
        mid = db.create_meeting('Synthetic summary links')
        db.save_summary(mid, 'local', '[Reference](#/ref/resource:doc)', 'mock')
        with db.connect() as con:
            source = 'summary:' + mid + ':local'
            edges = local_graph.compose(con)['edges']
            self.assertEqual(len([item for item in edges if item['source_ref'] == source and item['target_ref'] == 'resource:doc']), 1)
            self.assertEqual(refs.graph(con, source)['links'][0]['provenance'], 'authored')
            self.assertEqual(task_context.resource(con, source)['forward_edges'][0]['provenance'], 'authored')
            self.assertEqual(refs.graph(con, 'resource:doc')['backlinks'][0]['source']['ref'], source)

    def test_block_forward_filter_precedes_limit_and_retains_edge_metadata(self):
        self.create()
        block = 'ffffffff-ffff-ffff-ffff-ffffffffffff'
        with db.connect() as con:
            for index in range(105):
                con.execute('insert into context_links values(?,?,?,?)',
                            ('document:synthetic', '00000000-0000-0000-0000-' + str(index).zfill(12), 'resource:doc', 'Other block'))
            con.execute('insert into context_links values(?,?,?,?)', ('document:synthetic', block, 'resource:doc', 'Selected block'))
            edges, truncated = local_graph.forward(con, 'document:synthetic:' + block)
        self.assertFalse(truncated)
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]['label'], 'Selected block')
        self.assertEqual(edges[0]['provenance'], 'authored')

    def test_secret_helper_stdin_not_argv_and_sanitized_failure(self):
        helper = self.path / 'resource-secrets-helper'
        helper.write_text('fixture')
        helper.chmod(0o700)
        with patch.object(resource_secrets.subprocess, 'run') as run:
            run.return_value.returncode = 0
            resource_secrets.keychain('set', 'a' * 32, 'SECRET')
            args, kwargs = run.call_args
            self.assertNotIn('SECRET', json.dumps(args))
            self.assertIn('SECRET', kwargs['input'])
            run.return_value.returncode = 3
            run.return_value.stderr = 'SECRET diagnostic'
            with self.assertRaisesRegex(ValueError, '^Keychain operation unavailable$'):
                resource_secrets.keychain('get', 'a' * 32)


if __name__ == '__main__':
    unittest.main()
