"""Step-1 chat tests: disposable SQLite and mock models only, no app lifespan."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mn import chat, chat_agent as agent, chat_api, config, context_refs, db, richdoc, snow, workspace


class ChatTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 'test.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.key = chat.transaction(chat.default)['id']
        self.page = workspace.create_page('Saved page', 'other', richdoc.from_markdown('Alpha saved source.'))
        self.target = self.pin('page:' + self.page['id'])
        self.app = FastAPI()
        self.app.include_router(chat_api.router)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def pin(self, ref):
        with db.connect() as con:
            value = context_refs.resolve(con, ref)
        return {'ref': ref, 'revision': value['revision'], 'content_hash': value['content_hash'], 'editor_generation': 7}

    def submit(self, request='r1', message='What is Alpha?', target=None):
        return chat.transaction(chat.submit, self.key, request, message, target)

    def status(self, key):
        with db.connect() as con:
            return chat.turn(con, key)

    def history(self):
        with db.connect() as con:
            return chat.history(con, self.key)['messages']

    @staticmethod
    def answer(prompt, **kwargs):
        return json.dumps({'action': 'answer', 'text': 'Saved answer'})

    def test_home_chat_without_page_answers_from_workspace_overview(self):
        turn = self.submit(message='What am I working on?')
        prompts = []
        def model(prompt, **kwargs):
            prompts.append(prompt)
            # A model that first tries to read the (absent) page must not fail the turn.
            if len(prompts) == 1:
                return json.dumps({'action': 'read_active', 'offset': 0})
            return json.dumps({'action': 'answer', 'text': 'From your workstreams'})
        agent.run(turn['id'], model=model)
        self.assertEqual(self.status(turn['id'])['state'], 'completed')
        self.assertIn('"workspace"', prompts[0])
        self.assertIn('No page is open', prompts[1])

    def test_step2_target_endpoint_canonical_after_save_without_body(self):
        endpoint = '/api/chat/target?ref=page:' + self.page['id']
        before = self.client.get(endpoint)
        self.assertEqual(before.status_code, 200)
        self.assertEqual(before.json()['content_hash'], self.target['content_hash'])
        workspace.update_page(self.page['id'], 0, {'body': richdoc.from_markdown('New saved source')})
        after = self.client.get(endpoint).json()
        self.assertEqual(after['revision'], 1)
        self.assertNotEqual(after['content_hash'], before.json()['content_hash'])
        self.assertEqual(set(after), {'ref', 'revision', 'content_hash', 'title', 'href'})
        rejected = self.client.post('/api/chat/conversations/' + self.key + '/turns', json={
            'request_id': 'stale-step2', 'message': 'question', 'target': self.target})
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(self.history(), [])

    def test_step2_target_endpoint_restricts_readers(self):
        for ref in ('resource:private', 'workstream:other', 'invalid', 'page:missing'):
            self.assertEqual(self.client.get('/api/chat/target', params={'ref': ref}).status_code, 422)

    def test_step2_latest_turn_restores_cancel_and_session_retry_without_retarget(self):
        endpoint = '/api/chat/conversations/' + self.key + '/latest-turn'
        self.assertIsNone(self.client.get(endpoint).json())
        turn = self.submit(target=self.target)
        def missing(prompt, **kwargs):
            raise snow.SessionRequired('synthetic')
        agent.run(turn['id'], model=missing)
        latest = self.client.get(endpoint).json()
        self.assertEqual(latest['state'], 'session_required')
        other = workspace.create_page('B', 'other', richdoc.EMPTY)
        chat.transaction(chat.navigate, self.key, self.pin('page:' + other['id']))
        retried = self.client.post('/api/chat/turns/' + turn['id'] + '/retry-session').json()
        self.assertEqual(retried['target'], latest['target'])
        self.assertEqual(retried['state'], 'queued')
        self.client.post('/api/chat/turns/' + turn['id'] + '/cancel')
        self.assertEqual(self.client.get(endpoint).json()['state'], 'cancelled')

    def test_step2_mounted_router_same_origin_guard(self):
        from mn import server
        client = TestClient(server.app, base_url='http://localhost:' + str(config.load()['port']))
        try:
            self.assertEqual(client.get('/api/chat/default').status_code, 200)
            self.assertEqual(client.get('/api/chat/default', headers={'Host': 'evil.example'}).status_code, 403)
            self.assertEqual(client.post('/api/chat/turns/missing/cancel', headers={'Origin': 'https://evil.example'}).status_code, 403)
        finally:
            client.close()

    def test_model_reply_with_prose_or_fence_yields_only_its_single_object(self):
        # Shape observed from real Cortex output: a prose preamble before the action.
        real = 'I\'ll read the document to find the answer.\n\n{"action":"read_active","offset":0}'
        self.assertEqual(agent.validate_output(real), {'action': 'read_active', 'offset': 0})
        fenced = 'Here you go:\n```json\n{"action":"answer","text":"Close went from {9} to 6 days."}\n```\nDone.'
        self.assertEqual(agent.validate_output(fenced)['text'], 'Close went from {9} to 6 days.')
        for bad in ('No JSON at all.',
                    # Prose cannot append or replace an action.
                    '{"action":"answer","text":"a"} {"action":"read_active","offset":0}',
                    # A truncated outer object never falls through to a nested object.
                    '{"action":"edit","operations":[{"action":"answer","text":"x"}',
                    '{"action":"answer","text":"a","text":"b"}'):
            with self.assertRaises(ValueError):
                agent.validate_output(bad)
        self.assertEqual(chat.model_object('Findings: {"questions":[],"contradictions":[],"missing":[]}'),
                         {'questions': [], 'contradictions': [], 'missing': []})

    def test_step2_lifespan_recovers_before_start_and_reports_failed_join(self):
        import asyncio
        from types import SimpleNamespace
        from mn import server, knowledge, task_plans, task_runs
        calls = []
        class FakeWorker:
            def start(self):
                calls.append('start')
            def stop(self, timeout=2):
                calls.append('stop')
                return False
        app = SimpleNamespace(state=SimpleNamespace())
        async def lifecycle():
            async with server.lifespan(app):
                self.assertEqual(calls[:2], ['recover', 'start'])
            self.assertFalse(app.state.chat_shutdown_complete)
            with self.assertRaisesRegex(RuntimeError, 'refusing replacement'):
                async with server.lifespan(app):
                    pass
        import threading
        from unittest.mock import MagicMock
        # Replace only server's module reference: patching threading.Thread globally
        # would also stop asyncio.to_thread from creating executor threads.
        fake_threading = SimpleNamespace(Thread=MagicMock(), Event=threading.Event)
        with patch.object(server.chat, 'transaction', side_effect=lambda call: calls.append('recover')), \
             patch.object(server.chat_agent, 'Worker', FakeWorker), \
             patch.object(server, 'threading', fake_threading), \
             patch.object(task_plans, 'recover'), patch.object(task_runs, 'recover'), \
             patch.object(knowledge, 'start_worker'), patch.object(knowledge, 'stop_worker'), \
             patch.object(server.log, 'error') as log:
            asyncio.run(lifecycle())
            log.assert_called_once()
        self.assertEqual(calls.count('start'), 1)

    def test_migration_idempotence_preserves_existing_and_immutable_records(self):
        first = self.submit(target=self.target)
        with db.connect() as con:
            before = dict(con.execute('select * from note_pages where id=?', (self.page['id'],)).fetchone())
            chat.migrate(con)
            chat.migrate(con)
            self.assertEqual(before, dict(con.execute('select * from note_pages where id=?', (self.page['id'],)).fetchone()))
        for statement in ("update chat_messages set text='changed'", 'delete from chat_messages',
                          "update chat_turns set target_json='null'", 'delete from chat_sources'):
            with self.assertRaises(sqlite3.IntegrityError), db.connect() as con:
                con.execute(statement)
        self.assertEqual(self.status(first['id'])['target']['ref'], self.target['ref'])

    def test_persistence_request_retry_before_changed_source(self):
        first = self.submit(target=self.target)
        workspace.update_page(self.page['id'], 0, {'body': richdoc.from_markdown('Changed human body')})
        duplicate = self.submit(target=self.target)
        self.assertEqual(first['id'], duplicate['id'])
        with self.assertRaises(chat.Conflict):
            self.submit(message='Different', target=self.target)
        agent.run(first['id'], model=self.answer)
        self.assertEqual(self.status(first['id'])['state'], 'completed')
        with db.connect() as con:
            source = chat.source(con, first['source_id'])
            self.assertEqual(source['text'], 'Alpha saved source.')
            self.assertEqual(chat.default(con)['id'], self.key)
        self.assertEqual(len(self.history()), 2)

    def test_active_target_pinned_despite_navigation_and_deleted_page(self):
        first = self.submit(target=self.target)
        other = workspace.create_page('Other', 'other', richdoc.EMPTY)
        chat.transaction(chat.navigate, self.key, self.pin('page:' + other['id']))
        with db.connect() as con:
            con.execute('delete from note_pages where id=?', (self.page['id'],))
        agent.run(first['id'], model=self.answer)
        self.assertTrue(all(item['target']['ref'] == self.target['ref'] for item in self.history()))
        self.assertEqual(self.status(first['id'])['target']['editor_generation'], 7)

    def test_bad_and_unsaved_targets_fail_without_partial_records(self):
        for target in ({**self.target, 'revision': 99}, {**self.target, 'selection': 'unsaved'},
                       {**self.target, 'editor_generation': True}, {**self.target, 'ref': 'resource:private'},
                       {'ref': self.target['ref']}, {**self.target, 'unknown': True}):
            with self.assertRaises(ValueError):
                self.submit(target=target)
        self.assertEqual(self.history(), [])
        with db.connect() as con:
            self.assertEqual(con.execute('select count(*) from chat_sources').fetchone()[0], 0)

    def test_concurrent_same_request_and_distinct_requests(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            turns = list(pool.map(lambda _: self.submit(target=self.target), range(4)))
        self.assertEqual(len({item['id'] for item in turns}), 1)
        self.assertEqual(len(self.history()), 1)
        with self.assertRaises(chat.Conflict):
            self.submit('second')
        chat.transaction(chat.cancel, turns[0]['id'])
        def create(request):
            try:
                return self.submit(request)['id']
            except chat.Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(create, ('a', 'b')))
        self.assertEqual(sum(item is not None for item in values), 1)

    def test_cancel_before_run_never_calls_model(self):
        turn = self.submit()
        chat.transaction(chat.cancel, turn['id'])
        with patch.object(snow, 'complete_existing') as model:
            agent.run(turn['id'])
            model.assert_not_called()
        self.assertEqual(self.status(turn['id'])['state'], 'cancelled')
        self.assertEqual(len(self.history()), 1)

    def test_cancel_during_inference_no_lock_or_late_response(self):
        turn = self.submit(target=self.target)
        entered, release = threading.Event(), threading.Event()
        def model(prompt, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return self.answer(prompt)
        thread = threading.Thread(target=agent.run, args=(turn['id'],), kwargs={'model': model})
        thread.start()
        try:
            self.assertTrue(entered.wait(3))
            # This write would block if inference retained its transaction.
            workspace.update_page(self.page['id'], 0, {'title': 'Human rename'})
            chat.transaction(chat.cancel, turn['id'])
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.status(turn['id'])['state'], 'cancelled')
        self.assertEqual(len(self.history()), 1)

    def test_restart_interrupts_queued_running_not_waiting_and_no_replay(self):
        turn = self.submit(target=self.target)
        chat.transaction(chat.transition, turn['id'], 'running', expected=('queued',))
        chat.transaction(chat.recover)
        self.assertEqual(self.status(turn['id'])['state'], 'interrupted')
        self.assertEqual(self.submit(target=self.target)['id'], turn['id'])
        with patch.object(snow, 'complete_existing') as model:
            agent.run(turn['id'])
            model.assert_not_called()
        second = self.submit('second')
        chat.transaction(chat.recover)
        self.assertEqual(self.status(second['id'])['state'], 'interrupted')
        third = self.submit('third')
        agent.run(third['id'], model=lambda *a, **kw: json.dumps({'action': 'ask_user', 'text': 'Audience?'}))
        chat.transaction(chat.recover)
        self.assertEqual(self.status(third['id'])['state'], 'awaiting_user')
        fourth = self.submit('fourth', 'Leadership')
        self.assertEqual(self.status(third['id'])['state'], 'completed')
        self.assertEqual(fourth['state'], 'queued')

    def test_explicit_session_retry_no_autologin(self):
        turn = self.submit()
        with patch.object(snow, 'complete_existing', side_effect=snow.SessionRequired('private diagnostic')) as model, patch.object(snow, 'start_signin') as login:
            agent.run(turn['id'])
            self.assertEqual(model.call_count, 1)
            login.assert_not_called()
        self.assertEqual(self.status(turn['id'])['state'], 'session_required')
        chat.transaction(chat.recover)
        self.assertEqual(self.status(turn['id'])['state'], 'session_required')
        self.assertNotIn('private diagnostic', self.status(turn['id'])['error'])
        chat.transaction(agent.resume, turn['id'])
        agent.run(turn['id'], model=self.answer)
        self.assertEqual(self.status(turn['id'])['state'], 'completed')
        with self.assertRaises(chat.Conflict):
            chat.transaction(agent.resume, turn['id'])

    def test_snapshot_read_loop_bounded_and_event_logs_exclude_source(self):
        turn = self.submit(target=self.target)
        prompts = []
        def model(prompt, **kwargs):
            prompts.append(prompt)
            self.assertLessEqual(len(prompt.encode()), agent.Budget().input_bytes)
            self.assertLessEqual(kwargs['timeout'], 60)
            return json.dumps({'action': 'read_active', 'offset': 0}) if len(prompts) == 1 else self.answer(prompt)
        agent.run(turn['id'], model=model)
        self.assertEqual(self.status(turn['id'])['state'], 'completed')
        self.assertIn('Alpha saved source.', prompts[1])
        with db.connect() as con:
            events = chat.events(con, turn['id'])
            self.assertNotIn('Alpha saved source.', chat.encode(events))
            self.assertEqual(con.execute('select count(*) from chat_sources').fetchone()[0], 1)
        second = self.submit('second', target=self.target)
        self.assertEqual(second['source_id'], turn['source_id'])

    def test_structured_validation_denies_writes_unknown_keys_duplicate_keys(self):
        for raw in ('{"action":"publish","text":"yes"}', '{"action":"answer","text":"yes","permissions":true}',
                    '{"action":"answer","action":"answer","text":"yes"}', '{"action":"read_active","offset":true}',
                    'prose', '[]', '{"action":"answer","text":""}'):
            with self.assertRaises(ValueError):
                agent.validate_output(raw)
        turn = self.submit()
        agent.run(turn['id'], model=lambda *a, **kw: '{"action":"publish"}')
        self.assertEqual(self.status(turn['id'])['state'], 'failed')
        self.assertEqual(len(self.history()), 1)

    def test_repeated_read_and_step_limits_fail_without_extra_actions(self):
        turn = self.submit(target=self.target)
        calls = []
        def model(*a, **kw):
            calls.append(1)
            return '{"action":"read_active","offset":0}'
        agent.run(turn['id'], model=model, budget=agent.Budget(steps=2))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.status(turn['id'])['state'], 'failed')
        second = self.submit('second', target=self.target)
        agent.run(second['id'], model=model, budget=agent.Budget(steps=1))
        self.assertEqual(self.status(second['id'])['state'], 'failed')

    def test_history_and_events_pagination_lossless(self):
        ids = []
        for index in range(5):
            turn = self.submit(str(index), 'Original ' + str(index))
            agent.run(turn['id'], model=self.answer)
            ids.append(turn['id'])
        with db.connect() as con:
            page = chat.history(con, self.key, limit=3)
            all_messages = list(page['messages'])
            while page['has_more']:
                page = chat.history(con, self.key, before=page['next_before'], limit=3)
                all_messages = page['messages'] + all_messages
            self.assertEqual(len(all_messages), 10)
            self.assertEqual(len({item['sequence'] for item in all_messages}), 10)
            page = chat.events(con, ids[0], limit=1)
            self.assertTrue(page['has_more'])
            next_page = chat.events(con, ids[0], after=page['next_after'], limit=100)
            self.assertEqual(next_page['events'][0]['sequence'], 2)
            for cursor, limit in ((-1, 1), (0, 101), (True, 2)):
                with self.assertRaises(ValueError):
                    chat.events(con, ids[0], cursor, limit)

    def seed_history(self, count=12, length=1200):
        start = len(self.history())
        for index in range(count):
            turn = self.submit('seed-' + str(start + index), 'Alpha decision ' + str(index) + ' ' + 'x' * length, self.target)
            agent.run(turn['id'], model=self.answer, budget=agent.Budget(context_tokens=128000))

    def ticket(self):
        with db.connect() as con:
            return chat.compaction_input(con, self.key, 10000000)

    def test_semantic_checkpoint_range_hash_cas_and_originals(self):
        self.seed_history(3)
        ticket = self.ticket()
        value = {field: [] for field in chat.CHECKPOINT_FIELDS}
        value['decisions'] = ['Keep Alpha']
        saved = chat.transaction(chat.save_checkpoint, ticket, value, 'semantic')
        self.assertEqual(saved['version'], 1)
        self.assertEqual(saved['schema_version'], 1)
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.save_checkpoint, ticket, value, 'semantic')
        with db.connect() as con:
            self.assertEqual(len(chat.history(con, self.key)['messages']), 6)
        turn = self.submit('after', 'Alpha next?')
        with db.connect() as con:
            assembled = agent.context(con, turn['id'], agent.Budget(recent_count=2))
        self.assertEqual(assembled['checkpoint']['decisions'], ['Keep Alpha'])
        self.assertTrue(assembled['relevant_older'])
        self.assertFalse(assembled['permissions']['writes'])

    def test_compaction_hash_tamper_and_schema_rejected(self):
        self.seed_history(2)
        ticket = self.ticket()
        bad = {**ticket, 'source_hash': 'bad'}
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.save_checkpoint, bad, agent.fallback(ticket), 'fallback')
        with self.assertRaises(ValueError):
            chat.transaction(chat.save_checkpoint, ticket, {'permissions': ['publish approved']}, 'semantic')
        with db.connect() as con:
            self.assertIsNone(chat.checkpoint(con, self.key))

    def test_runtime_compaction_failure_durable_disclosure_and_bounded_prompt(self):
        self.seed_history(12, 1500)
        turn = self.submit('compact', 'What were Alpha decisions?', self.target)
        calls = []
        def model(prompt, **kwargs):
            calls.append(prompt)
            if prompt.startswith('Return only JSON'):
                raise RuntimeError('sensitive model diagnostic')
            return self.answer(prompt)
        agent.run(turn['id'], model=model, budget=agent.Budget(context_tokens=22000, recent_count=4))
        self.assertEqual(self.status(turn['id'])['state'], 'completed')
        with db.connect() as con:
            saved = chat.checkpoint(con, self.key)
            self.assertEqual(saved['mode'], 'fallback')
            self.assertIn('originals', saved['checkpoint']['questions'][0])
            self.assertEqual(len(chat.history(con, self.key)['messages']), 26)
            log = chat.events(con, turn['id'])
        self.assertIn('fallback', chat.encode(log))
        self.assertNotIn('sensitive model diagnostic', chat.encode(log))
        self.assertLessEqual(len(calls[-1].encode()), agent.Budget(context_tokens=22000).input_bytes)

    def test_successful_semantic_compaction_and_cancelled_compaction_not_saved(self):
        self.seed_history(12, 1500)
        turn = self.submit('compact', target=self.target)
        checkpoint = {field: [] for field in chat.CHECKPOINT_FIELDS}
        checkpoint['decisions'] = ['Alpha retained']
        def model(prompt, **kwargs):
            return json.dumps(checkpoint) if prompt.startswith('Return only JSON') else self.answer(prompt)
        agent.run(turn['id'], model=model, budget=agent.Budget(context_tokens=32000, recent_count=2, compact_ratio=.5))
        with db.connect() as con:
            self.assertEqual(chat.checkpoint(con, self.key)['mode'], 'semantic')
        self.seed_history(12, 1500)
        second = self.submit('cancelcompact', target=self.target)
        def cancelling(prompt, **kwargs):
            chat.transaction(chat.cancel, second['id'])
            return json.dumps(checkpoint)
        with db.connect() as con:
            before = chat.checkpoint(con, self.key)['version']
        agent.run(second['id'], model=cancelling, budget=agent.Budget(context_tokens=32000, recent_count=2, compact_ratio=.5))
        with db.connect() as con:
            self.assertEqual(chat.checkpoint(con, self.key)['version'], before)
        self.assertEqual(self.status(second['id'])['state'], 'cancelled')

    def test_explicit_new_confirmation_retains_history_and_idempotence(self):
        turn = self.submit()
        with self.assertRaises(ValueError):
            chat.transaction(chat.new_conversation, 'new')
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.new_conversation, 'new', confirmed=True)
        chat.transaction(chat.cancel, turn['id'])
        new = chat.transaction(chat.new_conversation, 'new', confirmed=True)
        self.assertEqual(new['id'], chat.transaction(chat.new_conversation, 'new', confirmed=True)['id'])
        self.assertEqual(len(self.history()), 1)
        with self.assertRaises(chat.Conflict):
            self.submit('archived')

    def test_authoring_cas_authority_separate_and_proposal_only(self):
        value = chat.transaction(chat.set_authoring, self.target['ref'], 0, {'goal': 'draft'}, {'sources': []})
        self.assertEqual(value['version'], 1)
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.set_authoring, self.target['ref'], 0, {}, {})
        turn = self.submit(target=self.target)
        chat.transaction(chat.transition, turn['id'], 'running', expected=('queued',))
        key = chat.transaction(chat.retain_proposal, turn['id'], 'mutation1', 'a' * 64, {'draft': 'proposal'})
        self.assertEqual(key, chat.transaction(chat.retain_proposal, turn['id'], 'mutation1', 'a' * 64, {'draft': 'proposal'}))
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.retain_proposal, turn['id'], 'mutation1', 'a' * 64, {'draft': 'changed'})
        self.assertEqual(workspace.read_page(self.page['id'])['revision'], 0)
        self.assertEqual(chat.transaction(chat.authoring, self.target['ref'])['authority'], {'sources': []})

    def test_meeting_document_transcript_targets_are_distinct_saved_readers(self):
        mid = db.create_meeting('Meeting')
        from mn import meeting_document
        meeting_document.read(mid)
        with db.connect() as con:
            con.execute('insert into segments(meeting_id,source,idx,start_s,end_s,speaker,text) values(?,?,?,?,?,?,?)',
                        (mid, 'local', 0, 12, 16, 'Speaker', 'Timed Alpha evidence'))
        for index, ref in enumerate(('meeting:' + mid, 'document:' + mid, 'transcript:' + mid + ':local')):
            turn = self.submit('meeting' + str(index), target=self.pin(ref))
            with db.connect() as con:
                source = chat.source(con, turn['source_id'])
                self.assertEqual(source['resource']['ref'], ref)
                if ref.startswith('transcript:'):
                    self.assertIn('12', source['text'])
                    self.assertIn('Timed Alpha evidence', source['text'])
            agent.run(turn['id'], model=self.answer)

    def test_api_isolated_validation_pagination_and_status(self):
        self.assertEqual(self.client.get('/api/chat/default').json()['id'], self.key)
        request = {'request_id': 'api', 'message': 'Hello', 'target': self.target}
        first = self.client.post('/api/chat/conversations/' + self.key + '/turns', json=request)
        self.assertEqual(first.status_code, 202)
        turn = first.json()['id']
        self.assertEqual(self.client.post('/api/chat/conversations/' + self.key + '/turns', json=request).json()['id'], turn)
        self.assertEqual(self.client.post('/api/chat/conversations/' + self.key + '/turns', json={**request, 'message': 'Changed'}).status_code, 409)
        self.assertEqual(self.client.post('/api/chat/conversations/' + self.key + '/turns', json={**request, 'publish': True}).status_code, 422)
        self.assertEqual(self.client.get('/api/chat/turns/' + turn + '/events?limit=101').status_code, 422)
        self.assertEqual(self.client.post('/api/chat/turns/' + turn + '/cancel').json()['state'], 'cancelled')
        self.assertEqual(self.client.get('/api/chat/turns/missing').status_code, 404)
        self.assertEqual(self.client.post('/api/chat/conversations', json={'request_id': 'new', 'confirmed': False}).status_code, 422)
        self.assertEqual(self.client.post('/api/chat/conversations/' + self.key + '/context', json={'target': self.target}).status_code, 200)
        self.assertEqual(len(self.client.get('/api/chat/conversations/' + self.key + '/context').json()['events']), 1)

    def test_worker_single_thread_explicit_lifecycle_and_shutdown(self):
        turn = self.submit()
        entered, release = threading.Event(), threading.Event()
        def model(prompt, **kwargs):
            entered.set()
            release.wait(3)
            return self.answer(prompt)
        worker = agent.Worker(model=model, budget=agent.Budget())
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            with self.assertRaises(RuntimeError):
                worker.start()
            self.assertFalse(worker.stop(timeout=.01))
            self.assertEqual(self.status(turn['id'])['state'], 'interrupted')
        finally:
            release.set()
            self.assertTrue(worker.stop(timeout=3))
        self.assertEqual(len(self.history()), 1)

    def test_operation_journal_unknown_never_redispatched(self):
        contract = {'asset_hashes': [], 'revision': 0}
        first = chat.transaction(chat.reserve_operation, 'op1', 'publication', self.target, contract)
        self.assertEqual(first['state'], 'reserved')
        dispatched = chat.transaction(chat.operation_status, 'op1', 'reserved', 'dispatched', {})
        self.assertEqual(dispatched['state'], 'dispatched')
        chat.transaction(chat.recover)
        self.assertEqual(chat.transaction(chat.reserve_operation, 'op1', 'publication', self.target, contract)['state'], 'unknown')
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.operation_status, 'op1', 'unknown', 'dispatched', {})
        with self.assertRaises(chat.Conflict):
            chat.transaction(chat.reserve_operation, 'op1', 'publication', self.target, {'revision': 1})
        with self.assertRaises(sqlite3.IntegrityError), db.connect() as con:
            con.execute("update chat_operation_receipts set fingerprint='tampered'")
        self.assertEqual(workspace.read_page(self.page['id'])['revision'], 0)

    def test_model_output_past_deadline_is_not_committed(self):
        turn = self.submit()
        def slow(prompt, **kwargs):
            time.sleep(1.05)
            return self.answer(prompt)
        agent.run(turn['id'], model=slow, budget=agent.Budget(seconds=1))
        self.assertEqual(self.status(turn['id'])['state'], 'failed')
        self.assertEqual(len(self.history()), 1)

    def test_context_budget_disclosure_and_tool_headroom(self):
        self.seed_history(10, 2200)
        turn = self.submit('large', 'Alpha ' + 'y' * 9000, self.target)
        budget = agent.Budget(context_tokens=26000, recent_count=8)
        with db.connect() as con:
            value = agent.context(con, turn['id'], budget)
        self.assertTrue(value['omissions'])
        self.assertEqual(value['recent'][-1]['text'], 'Alpha ' + 'y' * 9000)
        self.assertLessEqual(len((agent.POLICY + '\n' + chat.encode({'context': value, 'tool_results': []})).encode()) + budget.tool_bytes, budget.input_bytes)
        self.assertEqual(len(self.history()), 21)

    def test_concurrent_checkpoint_cas_one_winner(self):
        self.seed_history(2)
        ticket = self.ticket()
        def save(_):
            try:
                return chat.transaction(chat.save_checkpoint, ticket, agent.fallback(ticket), 'fallback')['version']
            except chat.Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            versions = list(pool.map(save, range(2)))
        self.assertEqual(versions.count(1), 1)
        self.assertEqual(versions.count(None), 1)

    def test_fallback_multibyte_previous_checkpoint_is_bounded(self):
        self.seed_history(2)
        ticket = self.ticket()
        ticket['previous'] = {field: ['\u4e2d' * 190] * 3 for field in chat.CHECKPOINT_FIELDS}
        ticket['messages'][-1]['text'] = '\u4e2d' * 1000
        result = agent.fallback(ticket)
        chat.validate_checkpoint(result)
        self.assertLessEqual(len(chat.encode(result)), 14000)

    def test_budget_validation(self):
        for values in ({'steps': 99}, {'seconds': 0}, {'tool_bytes': 999999}, {'context_tokens': 12000, 'output_tokens': 8192}):
            with self.assertRaises(ValueError):
                agent.Budget(**values)
        with patch.object(config, 'load', return_value={'chat': {'seconds': 12}}):
            self.assertEqual(agent.Budget.configured().seconds, 12)


if __name__ == '__main__':
    unittest.main()
