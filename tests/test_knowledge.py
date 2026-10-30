"""Graph inference is tested with synthetic local sources and a mocked model only."""
import copy
import json
import math
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from mn import config, db, knowledge, meeting_document, overview, richdoc, server, slack_todos, snow, workspace


class KnowledgeTest(unittest.TestCase):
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
        self.now = time.time() + 100

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def page(self, text='Mira will review the Atlas pilot.', stream='other'):
        page = workspace.create_page('Pilot review', stream, richdoc.from_markdown(text))
        overview.finish('page', page['id'], page['revision'])
        return page

    def context(self, entity):
        with db.connect() as con:
            return knowledge.context(con, entity)

    def result(self, data, confidence=.7, claims=True):
        source = data['sources'][0]
        return {'claims': [{'person_id': None, 'person_name': 'Mira', 'description': 'Review the pilot',
                            'workstream_id': 'atlas', 'relation': 'responsible', 'kind': 'explicit',
                            'confidence': .95, 'source_id': source['id'], 'date': source['date'],
                            'quote': source['text']}] if claims else [],
                'assignment': {'workstream_id': 'atlas', 'confidence': confidence, 'unambiguous': True,
                               'source_id': source['id'], 'date': source['date'], 'quote': source['text']}}

    def model(self, prompt, **kwargs):
        return json.dumps(self.result(json.loads(prompt.split('EVIDENCE JSON:\n')[1])))

    def run_job(self, confidence=.7, claims=True):
        def model(prompt, **kwargs):
            return json.dumps(self.result(json.loads(prompt.split('EVIDENCE JSON:\n')[1]), confidence, claims))
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=model) as call:
            result = knowledge.tick(self.now)
        return result, call.call_count

    def test_verified_email_join_only_and_scoped_slack(self):
        with db.connect() as con:
            first = knowledge.person(con, 'Mira', 'cal:1', [('email', '', 'mira@example.com')])
            second = knowledge.person(con, 'Mira Patel', 'cal:2', [('email', '', 'MIRA@example.com')])
            self.assertEqual(first, second)
            self.assertIn('Mira Patel', knowledge.people(con)[0]['aliases'])
            other = knowledge.person(con, 'Mira', 'cal:3', [('email', '', 'another@example.com')])
            self.assertNotEqual(first, other)
            slack = knowledge.ingest_slack(con, {'id': 'U123', 'name': 'Mira', 'team_id': 'T111', 'email': 'mira@example.com'}, 'profile')
            self.assertEqual(first, slack)
            wrong = knowledge.ingest_slack(con, {'id': 'U123', 'name': 'Mira', 'team_id': 'T222'}, 'profile2')
            self.assertNotEqual(first, wrong)
            unknown = knowledge.ingest_slack(con, {'id': 'U123', 'name': 'Mira'}, 'unknown1')
            unknown2 = knowledge.ingest_slack(con, {'id': 'U123', 'name': 'Mira'}, 'unknown2')
            self.assertNotEqual(unknown, unknown2)

    def test_manual_claim_never_upgraded_or_guessed(self):
        with db.connect() as con:
            manual = knowledge.person(con, 'Mira', 'manual-source', [('email', '', 'mira@example.com')], verified=False)
            actual = knowledge.person(con, 'Mira', 'calendar', [('email', '', 'mira@example.com')])
            self.assertNotEqual(manual, actual)
            identifier = con.execute("select * from person_identifiers where value=? and realm=''", ('mira@example.com',)).fetchone()
            self.assertTrue(identifier['verified'])
            self.assertEqual(identifier['person_id'], actual)
            manual_id = con.execute("select * from person_identifiers where realm like 'manual:%'").fetchone()
            self.assertFalse(manual_id['verified'])
            self.assertEqual(manual_id['person_id'], manual)
        result = knowledge.edit_person(manual, 0, 'Corrected name', ['Mira'], [{'kind': 'slack', 'realm': 'T333', 'value': 'U333'}])
        self.assertTrue(result['manual'])
        self.assertFalse(result['identifiers'][-1]['verified'])
        with self.assertRaises(workspace.Conflict):
            knowledge.edit_person(manual, 0, 'Stale', [], [])
        with self.assertRaises(ValueError):
            knowledge.edit_person(manual, 1, 'Name', [], [{'kind': 'slack', 'realm': '', 'value': 'U333'}])

    def test_calendar_invitation_is_not_ownership(self):
        event = {'uid': 'cal@1', 'start_ts': self.now, 'organizer_email': 'owner@example.com',
                 'people': [{'email': 'mira@example.com', 'name': 'Mira'}, {'email': 'room@example.com', 'resource': True}]}
        with db.connect() as con:
            knowledge.ingest_calendar(con, [event]); knowledge.ingest_calendar(con, [event])
            self.assertEqual(con.execute('select count(*) from knowledge_participants').fetchone()[0], 2)
            self.assertEqual(con.execute('select count(*) from knowledge_claims').fetchone()[0], 0)
        page = self.page('Mira attended the pilot.')
        data = self.context('page:' + page['id'])
        with self.assertRaises(ValueError):
            knowledge.validate(data, self.result(data))

    def test_invalid_evidence_finite_confidence_dates_ids(self):
        page = self.page(); data = self.context('page:' + page['id']); valid = self.result(data)
        for field, value in [('confidence', math.nan), ('confidence', True), ('confidence', 1.01),
                             ('quote', 'Invented quote'), ('date', '1900-01-01'), ('source_id', 'fake'),
                             ('person_id', 'fake'), ('workstream_id', 'fake')]:
            invalid = copy.deepcopy(valid); invalid['claims'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                knowledge.validate(data, invalid)
        invalid = copy.deepcopy(valid); invalid['assignment']['workstream_id'] = 'fake'
        with self.assertRaises(ValueError):
            knowledge.validate(data, invalid)

    def test_worker_reviews_coalescing_no_task_ownership(self):
        page = self.page(); self.assertEqual(self.run_job(), (True, 1))
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing') as model:
            self.assertFalse(knowledge.tick(self.now + 100)); model.assert_not_called()
        data = knowledge.snapshot(); self.assertEqual(len(data['claims']), 1)
        claim = data['claims'][0]; self.assertFalse(claim['outdated']); self.assertEqual(claim['decision'], 'pending')
        result = self.client.post(f"/api/knowledge/claims/{claim['id']}/review", json={'base_revision': 0, 'decision': 'accepted', 'fields': {'description': 'Human action'}})
        self.assertEqual(result.status_code, 200)
        with db.connect() as con:
            con.execute("update knowledge_jobs set state='pending',due_at=0")
        self.assertTrue(self.run_job()[0])
        preserved = knowledge.snapshot()['claims'][0]
        self.assertEqual(preserved['description'], 'Human action'); self.assertEqual(preserved['decision'], 'accepted')
        self.assertEqual(db.todo_snapshot()['items'], [])
        self.assertEqual(workspace.read_page(page['id'])['workstream_id'], 'other')

    def test_category_auto_assignment_revision_overviews_and_versions(self):
        page = self.page(); initial = page['revision']
        self.assertEqual(self.run_job(.9), (True, 1))
        saved = workspace.read_page(page['id']); self.assertEqual(saved['workstream_id'], 'atlas')
        self.assertEqual(saved['revision'], initial + 1); self.assertEqual(saved['workstream_manual'], 0)
        data = knowledge.snapshot(); self.assertEqual(data['assignments'][0]['decision'], 'automatic')
        self.assertFalse(data['claims'][0]['outdated'])
        with db.connect() as con:
            self.assertEqual(con.execute('select revision from overview_sources where id=?', ('page:' + page['id'],)).fetchone()[0], saved['revision'])
            self.assertTrue(con.execute("select 1 from overview_jobs where workstream_id='other'").fetchone())
            self.assertTrue(con.execute("select 1 from overview_jobs where workstream_id='atlas'").fetchone())
        with mock.patch.object(snow, 'complete_existing') as call:
            self.assertFalse(knowledge.tick(self.now + 100)); call.assert_not_called()

    def test_review_category_manual_authoritative_and_dismissal_durable(self):
        page = self.page(); self.run_job()
        assignment = knowledge.snapshot()['assignments'][0]
        knowledge.review('knowledge_assignments', assignment['id'], 0, 'rejected')
        with db.connect() as con:
            con.execute("update knowledge_jobs set state='pending',due_at=0")
        self.run_job(.99)
        self.assertEqual(workspace.read_page(page['id'])['workstream_id'], 'other')
        self.assertEqual(knowledge.snapshot()['assignments'][0]['decision'], 'rejected')
        page2 = self.page(); self.run_job()
        assignment = next(row for row in knowledge.snapshot()['assignments'] if row['entity_id'] == 'page:' + page2['id'])
        knowledge.review('knowledge_assignments', assignment['id'], assignment['revision'], 'accepted')
        self.assertEqual(workspace.read_page(page2['id'])['workstream_manual'], 1)

    def test_source_edit_marks_accepted_history_outdated_and_refuses_stale_pending(self):
        page = self.page(); self.run_job(); data = knowledge.snapshot()
        claim = data['claims'][0]; assignment = data['assignments'][0]
        knowledge.review('knowledge_claims', claim['id'], 0, 'accepted')
        workspace.update_page(page['id'], 0, {'body': richdoc.from_markdown('Mira will send a report.')})
        self.assertTrue(knowledge.snapshot()['claims'][0]['outdated'])
        with self.assertRaises(ValueError):
            knowledge.review('knowledge_assignments', assignment['id'], 0, 'accepted')
        self.assertEqual(knowledge.snapshot()['claims'][0]['decision'], 'accepted')

    def test_racing_edit_result_not_applied(self):
        page = self.page()
        def racing(prompt, **kwargs):
            data = json.loads(prompt.split('EVIDENCE JSON:\n')[1])
            workspace.update_page(page['id'], 0, {'body': richdoc.from_markdown('Changed after inference began')})
            return json.dumps(self.result(data, .99))
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=racing):
            self.assertFalse(knowledge.tick(self.now))
        self.assertEqual(knowledge.snapshot()['claims'], [])
        self.assertEqual(workspace.read_page(page['id'])['workstream_id'], 'other')

    def test_no_session_durable_waiting_no_login(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=False), mock.patch.object(snow, 'complete_existing') as complete, mock.patch.object(snow, '_conn') as login:
            self.assertFalse(knowledge.tick(self.now)); db.init()
            self.assertEqual(knowledge.snapshot()['jobs'][0]['state'], 'waiting_signin')
            self.assertFalse(knowledge.tick(self.now + 20)); complete.assert_not_called(); login.assert_not_called()
        self.now += 100
        self.assertTrue(self.run_job()[0])

    def test_finished_document_not_legacy_or_transcript_bounded(self):
        mid = db.create_meeting('Pilot'); db.update_meeting(mid, status='done')
        db.add_note(mid, 'Mira will review the pilot.', 0)
        document = db.get_meeting_document(mid); overview.finish('document', mid, document['revision'])
        db.replace_segments(mid, 'local', [{'start': 0, 'end': 1, 'speaker': 'X', 'text': 'PRIVATE TRANSCRIPT'}])
        data = self.context('meeting:' + mid)
        self.assertEqual(len(data['sources']), 1)
        self.assertTrue(data['sources'][0]['id'].startswith('document:'))
        self.assertNotIn('PRIVATE TRANSCRIPT', json.dumps(data))
        self.assertNotIn('note:', data['sources'][0]['id'])
        document = meeting_document.update(mid, document['revision'], richdoc.from_markdown('New unfinished body'))
        self.assertIsNone(self.context('meeting:' + mid))

    def test_slack_actor_persists_without_email_guess_or_new_lookup(self):
        identity = slack_todos.profile({'user': {'id': 'U123', 'profile': {'real_name': 'Mira', 'email': 'mira@example.com'}, 'team_id': 'T123'}})
        self.assertEqual(identity['email'], 'mira@example.com')
        message = {'key': 'D123:1.2', 'ts': '1.2', 'user': 'U321', 'requester': 'Mira', 'url': '', 'team_id': 'T123'}
        db.suggest_slack(message, [{'title': 'Review pilot', 'body': 'Arjun will review the pilot.'}])
        with db.connect() as con:
            people = knowledge.people(con)
            self.assertEqual(people[0]['identifiers'][0]['value'], 'U321')
            self.assertEqual(people[0]['identifiers'][0]['realm'], 'T123')
            self.assertFalse(any(item['kind'] == 'email' for item in people[0]['identifiers']))
            self.assertEqual(con.execute('select count(*) from knowledge_claims').fetchone()[0], 0)

    def test_manual_assignment_and_title_matching_preserved(self):
        page = self.page(stream='finance-suite'); self.run_job(.99)
        self.assertEqual(workspace.read_page(page['id'])['workstream_id'], 'finance-suite')
        self.assertEqual(knowledge.snapshot()['assignments'], [])
        self.assertEqual(workspace.classify('North Wind review'), 'forecast-review')
        mid = db.create_meeting('Atlas review'); self.assertEqual(db.get_meeting(mid)['workstream_id'], 'atlas')

    def test_identical_name_ambiguous_no_binding(self):
        page = self.page(); data = self.context('page:' + page['id'])
        data['people'] = [{'id': 'p1', 'name': 'Mira', 'aliases': []}, {'id': 'p2', 'name': 'Mira', 'aliases': []}]
        result = self.result(data); result['claims'][0]['person_id'] = 'p1'
        with self.assertRaises(ValueError):
            knowledge.validate(data, result)

    def test_child_stream_actual_id_and_inference_error(self):
        child = workspace.create_stream('Pilot child', 'atlas')
        page = self.page(); data = self.context('page:' + page['id'])
        self.assertTrue(any(row['id'] == child['id'] and row['parent_id'] == 'atlas' for row in data['workstreams']))
        result = self.result(data, claims=False); result['assignment']['workstream_id'] = child['id']
        knowledge.validate(data, result)
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', return_value='{"claims":[],"assignment":null,"unsafe":true}'):
            self.assertFalse(knowledge.tick(self.now))
        self.assertEqual(knowledge.snapshot()['jobs'][0]['state'], 'error')

    def test_migration_idempotent_preserves_backup_text_hierarchy(self):
        page = self.page(); child = workspace.create_stream('Human child', 'atlas')
        mid = db.create_meeting('Kept')
        with db.connect() as con:
            con.execute('insert into notes(meeting_id,offset_s,text,created_at) values(?,?,?,?)', (mid, 2, 'Original legacy', time.time()))
        with db.connect() as con:
            backup = sqlite3.connect(Path(self.temp.name) / 'backup.db'); con.backup(backup); backup.close()
        db.init(); db.init()
        self.assertEqual(db.get_legacy_notes(mid)[0]['text'], 'Original legacy')
        self.assertEqual(workspace.read_page(page['id'])['title'], 'Pilot review')
        self.assertEqual(workspace.contents(child['id'])['workstream']['parent_id'], 'atlas')

    def test_pre_graph_database_backup_before_migration(self):
        page = self.page()
        with db.connect() as con:
            con.execute('drop table knowledge_jobs')
        db.init()
        backup_path = db.DB_PATH.with_name('meetings.pre-knowledge-v1.db')
        self.assertTrue(backup_path.exists())
        with sqlite3.connect(backup_path) as con:
            self.assertEqual(con.execute('select title from note_pages where id=?', (page['id'],)).fetchone()[0], page['title'])
            self.assertIsNone(con.execute("select 1 from sqlite_master where name='knowledge_jobs'").fetchone())
        stamp = backup_path.stat().st_mtime_ns
        db.init(); self.assertEqual(stamp, backup_path.stat().st_mtime_ns)

    def test_auto_reassignment_only_after_source_revision_changes(self):
        page = self.page(); self.run_job(.95, claims=False)
        saved = workspace.read_page(page['id'])
        saved = workspace.update_page(page['id'], saved['revision'], {'body': richdoc.from_markdown('Finance Suite pilot approved.')})
        overview.finish('page', saved['id'], saved['revision'])
        def model(prompt, **kwargs):
            data = json.loads(prompt.split('EVIDENCE JSON:\n')[1])
            result = self.result(data, .95, claims=False); result['assignment']['workstream_id'] = 'finance-suite'
            return json.dumps(result)
        self.now += 100
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=model):
            self.assertTrue(knowledge.tick(self.now))
        self.assertEqual(workspace.read_page(page['id'])['workstream_id'], 'finance-suite')
        self.assertFalse(workspace.read_page(page['id'])['workstream_manual'])

    def test_scan_is_bounded_and_prompt_is_source_bounded(self):
        for index in range(30):
            self.page('Mira will review pilot ' + str(index) + '.' + 'x' * 3000)
        with db.connect() as con:
            con.execute('delete from knowledge_jobs')
            con.execute('delete from knowledge_state')
            knowledge.schedule(con, self.now)
            self.assertEqual(con.execute('select count(*) from knowledge_jobs').fetchone()[0], 24)
            knowledge.schedule(con, self.now)
            self.assertEqual(con.execute('select count(*) from knowledge_jobs').fetchone()[0], 30)
            entity = con.execute('select entity_id from knowledge_jobs limit 1').fetchone()[0]
            data = knowledge.context(con, entity)
            self.assertLessEqual(len(data['sources']), 24)
            self.assertLessEqual(len(data['sources'][0]['text']), 2400)
            self.assertLessEqual(len(json.dumps(data, ensure_ascii=True)), 60000)

    def test_rejected_responsibility_survives_regeneration(self):
        self.page(); self.run_job()
        claim = knowledge.snapshot()['claims'][0]
        knowledge.review('knowledge_claims', claim['id'], 0, 'rejected')
        with db.connect() as con:
            con.execute("update knowledge_jobs set state='pending',due_at=0")
        self.run_job()
        self.assertEqual(len(knowledge.snapshot()['claims']), 1)
        self.assertEqual(knowledge.snapshot()['claims'][0]['decision'], 'rejected')

    def test_safe_links_and_api_validation(self):
        for url in ('javascript:alert(1)', 'data:text/html,secret', 'https://user:secret@example.com', '#/m/a" onclick="x'):
            self.assertEqual(knowledge.safe_url(url), '')
        self.assertEqual(knowledge.safe_url('#/m/abc?block=b-1'), '#/m/abc?block=b-1')
        self.assertEqual(self.client.post('/api/knowledge/claims/fake/review', json={'base_revision': 0, 'decision': 'accepted'}).status_code, 404)
        self.assertEqual(self.client.post('/api/knowledge/claims/fake/review', json={'base_revision': 0, 'decision': 'accepted', 'secret': True}).status_code, 422)

    def test_todo_autocategory_bumps_global_version_and_preserves_body(self):
        db.save_todos([{'id': 'todo-1234', 'title': 'Mira will review the pilot.', 'body': 'Kept', 'done': False}])
        version = db.todo_version(); body = db.todo_snapshot()['items'][0]['body']
        self.assertTrue(self.run_job(.95)[0])
        saved = db.todo_snapshot()['items'][0]
        self.assertEqual(saved['workstream_id'], 'atlas'); self.assertGreater(db.todo_version(), version)
        self.assertEqual(saved['body'], body); self.assertFalse(saved['workstream_manual'])

    def test_existing_config_self_is_manual_not_default_and_source_bound(self):
        cfg = {'my_email': 'arjun.tambe@example.com', 'my_names': ['Arjun', 'Arjun Tambe']}
        (config.DATA_DIR / 'config.json').write_text(json.dumps(cfg)); db.init()
        page = self.page('Arjun will review the pilot.'); data = self.context('page:' + page['id'])
        owner = data['people'][0]; result = self.result(data); result['claims'][0].update(person_id=owner['id'], person_name='Arjun')
        knowledge.validate(data, result)
        with db.connect() as con:
            self.assertEqual(con.execute('select verified from person_identifiers').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
