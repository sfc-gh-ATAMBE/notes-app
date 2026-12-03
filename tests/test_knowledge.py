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

    def test_model_json_envelopes_preserve_strict_validation(self):
        page = self.page(); data = self.context('page:' + page['id'])
        payload = json.dumps(self.result(data))
        for raw in (payload, '\n' + payload + '\n', '```json\n' + payload + '\n```',
                    '```\n' + payload + '\n```', '<thinking>synthetic reasoning</thinking>\n```json\n' + payload + '\n```'):
            with self.subTest(shape=knowledge.response_shape(raw)), mock.patch.object(snow, 'complete_existing', return_value=raw):
                self.assertEqual(knowledge.generate(data), self.result(data))
        # This exact response shape was observed in a real synthetic AI_COMPLETE call.
        with mock.patch.object(snow, 'complete_existing', return_value='```json\n{"claims":[],"assignment":null}\n```'):
            self.assertEqual(knowledge.generate(data), {'claims': [], 'assignment': None})

    def test_model_envelopes_reject_ambiguous_or_invalid_json(self):
        payload = '{"claims":[],"assignment":null}'
        fixtures = [(payload + payload, 'json_decode'), ('prefix ' + payload, 'json_decode'),
                    ('```json\n' + payload + '\n``` suffix', 'json_envelope'),
                    ('```json\n' + payload + '\n```\n```json\n' + payload + '\n```', 'json_decode'),
                    ('<thinking>unclosed ' + payload, 'json_decode'),
                    ('{"claims":[],"claims":[],"assignment":null}', 'duplicate_key'),
                    ('{"claims":[],"assignment":NaN}', 'json_constant'),
                    ('{"claims":[],"assignment":Infinity}', 'json_constant'),
                    (None, 'response_type'), ('x' * 100001, 'response_size')]
        for raw, category in fixtures:
            with self.subTest(category=category), self.assertRaisesRegex(knowledge.ModelResponseError, '^' + category + '$'):
                knowledge.decode_response(raw)

    def test_model_rejection_logs_only_shape_length_category(self):
        page = self.page(); data = self.context('page:' + page['id'])
        invalid = self.result(data); invalid['claims'][0]['quote'] = 'PRIVATE SENTINEL password'
        raw = '```json\n' + json.dumps(invalid) + '\n```'
        with mock.patch.object(snow, 'complete_existing', return_value=raw), self.assertLogs('mn.knowledge', level='WARNING') as logs:
            with self.assertRaisesRegex(knowledge.ModelResponseError, '^citation_quote_mismatch$'):
                knowledge.generate(data)
        self.assertIn('shape=fenced', str(logs.output))
        self.assertIn('rejection=citation_quote_mismatch', str(logs.output))
        for private in ('PRIVATE', 'password', 'Mira', data['sources'][0]['id']):
            self.assertNotIn(private, str(logs.output))

    def test_fenced_model_response_completes_real_worker_path(self):
        self.page()
        def model(prompt, **kwargs):
            return '```json\n' + self.model(prompt, **kwargs) + '\n```'
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=model):
            self.assertTrue(knowledge.tick(self.now))
        self.assertEqual(knowledge.status()['jobs'][0]['state'], 'ready')
        self.assertEqual(len(knowledge.snapshot()['claims']), 1)
        self.assertEqual(db.todo_snapshot()['items'], [])

    def test_person_name_required_even_when_person_id_is_known(self):
        page = self.page(); data = self.context('page:' + page['id'])
        data['people'] = [{'id': 'known', 'name': 'Mira', 'aliases': [], 'unresolved': False}]
        result = self.result(data); result['claims'][0]['person_id'] = 'known'
        result['claims'][0]['person_name'] = None
        with self.assertRaisesRegex(knowledge.ModelResponseError, '^claim_person_name$'):
            knowledge.validate(data, result)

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
        self.assertEqual(workspace.classify('Forecast Review sync'), 'forecast-review')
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

    def test_poison_candidate_cursor_commits_and_healthy_drains(self):
        poison = self.page(); healthy = self.page()
        original = knowledge.context
        def context(con, key):
            if key == 'page:' + poison['id']:
                raise TypeError('PRIVATE BODY connector-secret')
            return original(con, key)
        with db.connect() as con:
            con.execute('delete from knowledge_jobs'); con.execute('delete from knowledge_state')
        with mock.patch.object(knowledge, 'context', side_effect=context), mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=self.model):
            with self.assertLogs('mn.knowledge', level='WARNING') as logs:
                knowledge.tick(self.now)
            self.assertNotIn('PRIVATE', str(logs.output)); self.assertNotIn('secret', str(logs.output))
            self.assertTrue(knowledge.tick(self.now + 31))
        status = knowledge.status(self.now)
        rows = {row['entity_id']: row for row in status['jobs']}
        self.assertEqual(rows['page:' + poison['id']]['failure_category'], 'invalid_source')
        self.assertEqual(rows['page:' + healthy['id']]['state'], 'ready')
        self.assertIsNotNone(status['scan_cursor'])

    def test_missing_oldest_and_ineligible_jobs_do_not_starve(self):
        page = self.page()
        with db.connect() as con:
            con.execute("insert into knowledge_jobs(entity_id,fingerprint,state,due_at) values('todo:deleted','','pending',0)")
        self.assertTrue(self.run_job()[0])
        rows = {row['entity_id']: row for row in knowledge.status()['jobs']}
        self.assertEqual(rows['todo:deleted']['failure_category'], 'source_missing')
        self.assertEqual(rows['todo:deleted']['state'], 'skipped')
        saved = workspace.update_page(page['id'], 0, {'body': richdoc.from_markdown('Mira will review the updated pilot.')})
        self.assertFalse(self.run_job()[0])
        self.assertEqual(knowledge.status()['counts']['skipped'], 2)
        overview.finish('page', saved['id'], saved['revision'])
        self.now += 100
        self.assertTrue(self.run_job()[0])
        self.assertEqual(knowledge.status()['counts']['ready'], 1)

    def test_waiting_auth_recovers_immediately_without_login(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=False), mock.patch.object(snow, '_conn') as login:
            self.assertFalse(knowledge.tick(self.now)); login.assert_not_called()
        # Authentication recovery does not have to wait for the auth poll delay.
        self.now += 1
        self.assertTrue(self.run_job()[0])
        row = knowledge.status()['jobs'][0]
        self.assertEqual(row['state'], 'ready'); self.assertIsNone(row['failure_category'])
        self.assertIsNotNone(row['last_started_at']); self.assertIsNotNone(row['last_finished_at'])
        self.assertEqual(row['stage'], 'complete'); self.assertGreater(row['source_count'], 0)

    def test_apply_failure_rolls_back_partial_claims_and_has_future_retry(self):
        self.page(); original = knowledge.apply
        def broken(con, data, result):
            original(con, data, result)
            raise RuntimeError('private connector diagnostic')
        with mock.patch.object(knowledge, 'apply', side_effect=broken):
            self.assertFalse(self.run_job()[0])
        self.assertEqual(knowledge.snapshot()['claims'], [])
        row = knowledge.status()['jobs'][0]
        self.assertEqual(row['stage'], 'apply'); self.assertEqual(row['failure_category'], 'apply_failed')
        self.assertEqual(row['attempts'], 1)
        self.assertGreater(row['next_retry_at'], time.time())
        self.assertGreater(row['epoch'], 0)

    def test_model_failure_backoff_cap_and_no_scan_reset(self):
        self.page()
        for attempt in range(1, knowledge.MAX_ATTEMPTS + 1):
            with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=TimeoutError('private')):
                self.assertFalse(knowledge.tick(self.now))
            row = knowledge.status()['jobs'][0]
            self.assertEqual(row['attempts'], attempt)
            self.assertEqual(row['failure_category'], 'timeout')
            self.now = row['due_at'] + 1
        self.assertEqual(row['state'], 'failed')
        with mock.patch.object(snow, 'complete_existing') as call:
            self.assertFalse(knowledge.tick(self.now + 10000)); call.assert_not_called()
        self.assertEqual(knowledge.status()['jobs'][0]['attempts'], knowledge.MAX_ATTEMPTS)

    def test_manual_assignment_during_model_wins(self):
        page = self.page()
        def racing(prompt, **kwargs):
            data = json.loads(prompt.split('EVIDENCE JSON:\n')[1])
            workspace.update_page(page['id'], 0, {'workstream_id': 'finance-suite'})
            return json.dumps(self.result(data, .99))
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=racing):
            self.assertFalse(knowledge.tick(self.now))
        self.assertEqual(workspace.read_page(page['id'])['workstream_id'], 'finance-suite')
        self.assertTrue(workspace.read_page(page['id'])['workstream_manual'])
        self.assertEqual(knowledge.snapshot()['claims'], [])

    def test_epoch_change_discards_result_even_same_fingerprint(self):
        self.page()
        def racing(prompt, **kwargs):
            data = json.loads(prompt.split('EVIDENCE JSON:\n')[1])
            with db.connect() as con:
                con.execute("update knowledge_jobs set epoch=epoch+1,state='pending'")
            return json.dumps(self.result(data))
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=racing):
            self.assertFalse(knowledge.tick(self.now))
        self.assertEqual(knowledge.snapshot()['claims'], [])
        self.assertEqual(knowledge.status()['jobs'][0]['state'], 'pending')

    def test_completed_summary_remains_eligible_with_unfinished_authored_edit(self):
        mid = db.create_meeting('Synthetic'); db.update_meeting(mid, status='done')
        db.save_summary(mid, 'local', 'Mira will review the pilot.', 'mock')
        document = db.get_meeting_document(mid)
        overview.finish('document', mid, document['revision'])
        meeting_document.update(mid, document['revision'], richdoc.from_markdown('Unfinished edit'))
        context = self.context('meeting:' + mid)
        self.assertEqual([source['text'] for source in context['sources']], ['Mira will review the pilot.'])
        self.assertNotIn('Unfinished edit', json.dumps(context))

    def test_metadata_status_health_retry_and_local_guards(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=False):
            knowledge.tick(self.now)
        response = self.client.get('/api/knowledge/status?limit=1')
        self.assertEqual(response.status_code, 200)
        result = response.json(); row = result['jobs'][0]
        self.assertNotIn('Mira', json.dumps(result)); self.assertNotIn('quote', json.dumps(result))
        self.assertEqual(result['blocked'], 1)
        self.assertNotIn('jobs', self.client.get('/api/knowledge/health').json())
        payload = {key: row[key] for key in ('entity_id', 'epoch', 'fingerprint')}
        with mock.patch.object(snow, 'complete_existing') as model, mock.patch.object(snow, '_conn') as login:
            self.assertEqual(self.client.post('/api/knowledge/retry', json=payload).status_code, 200)
            model.assert_not_called(); login.assert_not_called()
        self.assertEqual(self.client.post('/api/knowledge/retry', json=payload).status_code, 409)
        self.assertEqual(self.client.post('/api/knowledge/retry', json={**payload, 'secret': True}).status_code, 422)
        self.assertEqual(self.client.get('/api/knowledge/status?limit=101').status_code, 422)
        for url in ('/api/knowledge/status', '/api/knowledge/health'):
            self.assertEqual(self.client.get(url, headers={'Origin': 'https://evil.example'}).status_code, 403)
            self.assertEqual(self.client.get(url, headers={'Host': 'evil.example'}).status_code, 403)
        self.assertEqual(self.client.post('/api/knowledge/retry', json=payload, headers={'Origin': 'https://evil.example'}).status_code, 403)

    def test_retry_missing_and_context_failure_sanitized(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=False):
            knowledge.tick(self.now)
        row = knowledge.status()['jobs'][0]
        with mock.patch.object(knowledge, 'context', side_effect=TypeError('PRIVATE')):
            response = self.client.post('/api/knowledge/retry', json={key: row[key] for key in ('entity_id','epoch','fingerprint')})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('PRIVATE', response.text)
        self.assertEqual(response.json()['failure_category'], 'invalid_source')
        with db.connect() as con:
            con.execute('delete from note_pages')
        row = knowledge.status()['jobs'][0]
        response = self.client.post('/api/knowledge/retry', json={key: row[key] for key in ('entity_id','epoch','fingerprint')})
        self.assertEqual(response.json()['state'], 'skipped')

    def test_timeout_reaches_connector_and_close_failure_releases_slot(self):
        conn = mock.Mock(); cursor = conn.cursor.return_value
        cursor.fetchall.return_value = [('ok',)]
        self.assertEqual(snow._query_existing(conn, 'select ?', ('synthetic',), timeout=60), [('ok',)])
        cursor.execute.assert_called_once_with('select ?', ('synthetic',), timeout=60)
        cursor.close.side_effect = RuntimeError('close failed')
        with self.assertRaises(RuntimeError):
            snow._query_existing(conn, 'select 1', (), timeout=60)
        self.assertTrue(snow._query_lock.acquire(blocking=False)); snow._query_lock.release()
        with mock.patch.object(snow, '_query_lock') as lock:
            lock.acquire.return_value = False
            with self.assertRaises(snow.QueryBusy):
                snow._query_existing(conn, 'select 1', (), timeout=60)
            lock.acquire.assert_called_once_with(timeout=5)

    def test_background_query_yields_slot_to_waiting_chat(self):
        conn = mock.Mock(); conn.cursor.return_value.fetchall.return_value = [('ok',)]
        with mock.patch.object(snow, '_priority_waiters', 1):
            with self.assertRaises(snow.QueryBusy):
                snow._query_existing(conn, 'select 1', (), timeout=60)
        self.assertTrue(snow._query_lock.acquire(blocking=False)); snow._query_lock.release()
        self.assertEqual(snow._query_existing(conn, 'select 1', (), timeout=60, priority=True), [('ok',)])
        self.assertEqual(snow._priority_waiters, 0)

    def test_worker_lifecycle_single_slot_and_recovery(self):
        self.page()
        with db.connect() as con:
            con.execute("update knowledge_jobs set state='running',epoch=3")
        knowledge.recover()
        row = knowledge.status()['jobs'][0]
        self.assertEqual(row['epoch'], 4); self.assertEqual(row['failure_category'], 'interrupted')
        with mock.patch.object(knowledge, 'tick', return_value=False) as tick:
            first = knowledge.start_worker()
            self.assertIs(first, knowledge.start_worker())
            deadline = time.monotonic() + 2
            while not tick.called and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(tick.called)
            status = knowledge.stop_worker()
            self.assertFalse(status['alive']); self.assertEqual(status['state'], 'stopped')
            self.assertIsNotNone(status['last_finished_at'])

    def test_process_lock_busy_never_ticks_or_recovers(self):
        import fcntl
        import threading
        with db.DB_PATH.with_suffix('.graph.lock').open('a') as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(knowledge, 'tick') as tick, mock.patch.object(knowledge, 'recover') as recover:
                knowledge.watch(threading.Event())
                tick.assert_not_called(); recover.assert_not_called()
            self.assertEqual(knowledge.worker_status()['state'], 'lock_busy')

    def test_stop_timeout_does_not_spawn_replacement_model_thread(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        def stuck(**kwargs):
            entered.set(); release.wait(6)
        with mock.patch.object(knowledge, 'tick', side_effect=stuck):
            worker = knowledge.start_worker()
            try:
                self.assertTrue(entered.wait(2))
                status = knowledge.stop_worker()
                self.assertTrue(status['alive']); self.assertEqual(status['state'], 'stopping')
                self.assertIs(knowledge.start_worker(), worker)
            finally:
                release.set(); worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_source_deleted_during_model_retains_skipped_history(self):
        page = self.page()
        def model(prompt, **kwargs):
            data = json.loads(prompt.split('EVIDENCE JSON:\n')[1])
            with db.connect() as con:
                con.execute('delete from note_pages where id=?', (page['id'],))
            return json.dumps(self.result(data))
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=model):
            self.assertFalse(knowledge.tick(self.now))
        self.assertEqual(knowledge.snapshot()['claims'], [])
        row = knowledge.status()['jobs'][0]
        self.assertEqual(row['state'], 'skipped'); self.assertEqual(row['failure_category'], 'source_missing')
        self.assertIsNotNone(row['last_finished_at'])

    def test_additive_job_migration_preserves_history_and_is_idempotent(self):
        self.page(); self.run_job()
        with db.connect() as con:
            original = [tuple(row) for row in con.execute('select entity_id,fingerprint,state,due_at,attempts from knowledge_jobs')]
            con.execute('drop index knowledge_jobs_due')
            con.execute('alter table knowledge_jobs rename to old_jobs')
            con.execute('''create table knowledge_jobs(entity_id text primary key,fingerprint text not null,
                state text not null,due_at real not null,attempts integer not null default 0)''')
            con.execute('insert into knowledge_jobs select entity_id,fingerprint,state,due_at,attempts from old_jobs')
            con.execute('drop table old_jobs')
            knowledge.migrate(con); knowledge.migrate(con)
            self.assertEqual(original, [tuple(row) for row in con.execute('select entity_id,fingerprint,state,due_at,attempts from knowledge_jobs')])
            self.assertEqual(con.execute('select epoch from knowledge_jobs').fetchone()[0], 0)
        self.assertEqual(len(knowledge.snapshot()['claims']), 1)

    def test_status_pagination_no_duplicates(self):
        for _ in range(3):
            self.page()
        first = self.client.get('/api/knowledge/status?limit=2').json()
        second = self.client.get('/api/knowledge/status', params={'limit': 2, 'after': first['next_cursor']}).json()
        ids = [row['entity_id'] for row in first['jobs'] + second['jobs']]
        self.assertEqual(len(ids), 3); self.assertEqual(len(set(ids)), 3)
        self.assertIsNone(second['next_cursor'])

    def test_expired_session_records_auth_without_reconnect(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=snow.SessionRequired('private connector detail')), mock.patch.object(snow, '_conn') as login:
            self.assertFalse(knowledge.tick(self.now)); login.assert_not_called()
        row = knowledge.status()['jobs'][0]
        self.assertEqual(row['state'], 'waiting_signin')
        self.assertEqual(row['failure_category'], 'authentication_required')
        self.assertEqual(row['attempts'], 1)
        self.now += 1
        self.assertTrue(self.run_job()[0])
        self.assertEqual(knowledge.status()['jobs'][0]['attempts'], 2)

    def test_repeated_auth_failures_stop_at_attempt_cap(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(
                snow, 'complete_existing', side_effect=snow.SessionRequired('private')) as model:
            for attempt in range(1, knowledge.MAX_ATTEMPTS + 1):
                self.assertFalse(knowledge.tick(self.now))
                row = knowledge.status()['jobs'][0]
                self.assertEqual(row['attempts'], attempt)
                self.now = row['due_at'] + 1
            self.assertEqual(row['state'], 'failed')
            self.assertEqual(row['failure_category'], 'authentication_required')
            self.assertFalse(knowledge.tick(self.now + 10000))
            self.assertEqual(model.call_count, knowledge.MAX_ATTEMPTS)

    def test_four_missing_jobs_do_not_crash_or_starve_actual_plan(self):
        self.page()
        with db.connect() as con:
            for entity in ('meeting:deleted', 'page:deleted', 'todo:deleted', 'unknown:deleted'):
                con.execute("insert into knowledge_jobs(entity_id,fingerprint,state,due_at) values(?,'','pending',0)", (entity,))
        self.assertEqual(self.run_job(), (True, 1))
        with db.connect() as con:
            missing = list(con.execute("select state,failure_category from knowledge_jobs where entity_id like '%:deleted'"))
        self.assertEqual(len(missing), 4)
        self.assertTrue(all(tuple(row) == ('skipped', 'source_missing') for row in missing))

    def test_full_meeting_sources_count_and_fingerprint_before_prompt_cap(self):
        mid = db.create_meeting('Synthetic source coverage')
        db.update_meeting(mid, status='done')
        db.save_summary(mid, 'local', 'Mira will review the pilot.', 'mock')
        with db.connect() as con:
            for index in range(30):
                con.execute('''insert into todos(id,title,body,meeting_id,created_at,updated_at)
                    values(?,?,?,?,?,?)''', ('coverage-' + str(index), 'Synthetic', 'Original', mid, 1, index + 1))
        data = self.context('meeting:' + mid)
        self.assertEqual(data['coverage'], {'sources': knowledge.MAX_SOURCES, 'total': 31})
        with db.connect() as con:
            con.execute("update todos set body='Changed beyond old SQL cap' where id='coverage-0'")
        changed = self.context('meeting:' + mid)
        self.assertNotEqual(data['fingerprint'], changed['fingerprint'])
        self.assertEqual(data['coverage'], changed['coverage'])

    def test_retry_failure_advances_guard_epoch(self):
        self.page()
        with mock.patch.object(snow, 'has_session', return_value=False):
            knowledge.tick(self.now)
        row = knowledge.status()['jobs'][0]
        payload = {key: row[key] for key in ('entity_id','epoch','fingerprint')}
        with mock.patch.object(knowledge, 'context', side_effect=TypeError('private')):
            self.assertEqual(self.client.post('/api/knowledge/retry', json=payload).status_code, 200)
            self.assertEqual(self.client.post('/api/knowledge/retry', json=payload).status_code, 409)

    def test_lifespan_manages_graph_independently(self):
        import asyncio
        async def lifecycle():
            async with server.lifespan(server.app):
                pass
        from types import SimpleNamespace
        threads = SimpleNamespace(Event=__import__('threading').Event, Thread=mock.Mock())
        with mock.patch.object(knowledge, 'start_worker') as start, mock.patch.object(knowledge, 'stop_worker') as stop, mock.patch.object(server, 'threading', threads):
            asyncio.run(lifecycle())
        start.assert_called_once(); stop.assert_called_once()

    def test_shutdown_during_model_discards_result(self):
        import threading
        self.page(); stop = threading.Event()
        def model(prompt, **kwargs):
            stop.set()
            return self.model(prompt, **kwargs)
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=model) as call:
            self.assertFalse(knowledge.tick(self.now, stop=stop))
        self.assertEqual(call.call_args.kwargs['timeout'], knowledge.QUERY_TIMEOUT)
        self.assertEqual(knowledge.snapshot()['claims'], [])
        self.assertEqual(knowledge.status()['jobs'][0]['failure_category'], 'interrupted')

    def test_recovery_respects_attempt_cap(self):
        self.page()
        with db.connect() as con:
            con.execute("update knowledge_jobs set state='running',attempts=?", (knowledge.MAX_ATTEMPTS,))
        knowledge.recover()
        row = knowledge.status()['jobs'][0]
        self.assertEqual(row['state'], 'failed')
        self.assertEqual(row['failure_category'], 'interrupted')
        self.assertIsNotNone(row['heartbeat_at'])
        with mock.patch.object(snow, 'complete_existing') as model:
            self.assertFalse(knowledge.tick(self.now))
            model.assert_not_called()

    def test_skipped_retry_advances_epoch_and_refreshes_reason(self):
        page = self.page()
        with db.connect() as con:
            con.execute("update knowledge_jobs set state='skipped',failure_category='source_ineligible'")
            con.execute('delete from note_pages where id=?', (page['id'],))
        row = knowledge.status()['jobs'][0]
        payload = {key: row[key] for key in ('entity_id', 'epoch', 'fingerprint')}
        response = self.client.post('/api/knowledge/retry', json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['failure_category'], 'source_missing')
        self.assertEqual(response.json()['epoch'], row['epoch'] + 1)
        self.assertEqual(self.client.post('/api/knowledge/retry', json=payload).status_code, 409)

    def test_worker_retries_transient_startup_failure(self):
        import threading
        stop = threading.Event()
        def tick(**kwargs):
            stop.set()
            raise sqlite3.OperationalError('PRIVATE database detail')
        with mock.patch.object(knowledge, 'tick', side_effect=tick) as call:
            with self.assertLogs('mn.knowledge', level='WARNING') as logs:
                knowledge.watch(stop)
        call.assert_called_once()
        self.assertNotIn('PRIVATE', str(logs.output))
        self.assertEqual(knowledge.worker_status()['state'], 'stopped')
        self.assertEqual(knowledge.worker_status()['failure_category'], 'database_unavailable')

    def test_sqlite_contention_is_bounded_and_model_holds_no_transaction(self):
        self.page()
        with db.connect() as blocker:
            blocker.execute('begin immediate')
            began = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError), db.connect(timeout=.05) as contender:
                contender.execute('begin immediate')
            self.assertLess(time.monotonic() - began, 1)
        def model(prompt, **kwargs):
            with db.connect(timeout=.05) as writer:
                writer.execute('begin immediate')
                writer.execute("insert or replace into knowledge_state values('test_write','ok')")
            # Recursive/concurrent callers cannot recover or start another model.
            self.assertFalse(knowledge.tick(self.now))
            return self.model(prompt, **kwargs)
        with mock.patch.object(snow, 'has_session', return_value=True), mock.patch.object(snow, 'complete_existing', side_effect=model) as call:
            self.assertTrue(knowledge.tick(self.now))
            self.assertEqual(call.call_count, 1)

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
