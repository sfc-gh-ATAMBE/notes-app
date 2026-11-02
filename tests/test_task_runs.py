"""Step4 temporary-database and real subprocess protocol tests; no personal data."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, context_refs, db, richdoc, server, task_acp as acp, task_context, task_plans, task_runs as runs, workspace

FIXTURE = Path(__file__).with_name('acp_fixture.py')


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', root), patch.object(config, 'CONFIG_PATH', root / 'config.json'),
                        patch.object(db, 'DB_PATH', root / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        db.save_todos([{'id': 'task', 'title': 'Synthetic review', 'body': 'Read synthetic evidence', 'done': False}])
        self.page = workspace.create_page('Synthetic', 'other', richdoc.from_markdown('Synthetic evidence token=synthetic-secret'))
        self.ref = 'page:' + self.page['id']
        task_context.update('task', 0, [{'ref': self.ref}])
        with db.connect() as con:
            current = task_plans.read(con, 'task')
        source = next(item for item in current['context']['manifest']['resources'] if item['ref'] == self.ref)
        self.source_hash = source['content_hash']
        plan = {'goal': 'Synthetic review', 'steps': ['Read synthetic source'], 'proposed_reads': [self.ref],
                'proposed_changes': [], 'outputs': ['Synthetic findings'], 'dependencies': [], 'questions': [],
                'outward_actions': [], 'citations': [{'ref': self.ref, 'content_hash': self.source_hash}]}
        saved = task_plans.save('task', current['revision'], current['snapshot_hash'], plan)
        self.approved = task_plans.approve('task', saved['revision'], saved['snapshot_hash'], saved['plan']['revision'], saved['plan']['plan_hash'])
        self.client = TestClient(server.app, base_url='http://localhost:' + str(config.load()['port']))

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def get(self, run):
        with db.connect() as con:
            return runs.get(con, 'task', run['id'])

    def start(self, request='synthetic'):
        return runs.start('task', self.approved['approval_id'], request)

    def enabled(self):
        return patch.object(acp, 'availability', return_value={'available': True})

    def execute(self, mode='success', request='synthetic'):
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), mode]):
            run = self.start(request)
            runs.tick()
        return self.get(run)

    def test_production_gate_receipt_no_subprocess_or_data_send(self):
        self.assertFalse(acp.availability()['available'])
        with patch.object(acp.Client, 'launch') as launch:
            run = self.start()
            self.assertEqual(run['state'], 'blocked_policy')
            self.assertFalse(run['receipt']['runtime']['prompt_submitted'])
            self.assertEqual(self.start()['id'], run['id'])
            self.assertFalse(runs.tick())
            launch.assert_not_called()
        with db.connect() as con:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("update task_runs set contract_json='{}'")
        self.assertFalse(db.list_todos('active')[0]['done'])
        self.assertFalse((config.DATA_DIR / 'execution').exists())

    def test_same_transaction_gate_and_stale_claim(self):
        with self.enabled():
            original = task_plans.require_ready
            def checked(con, *args):
                self.assertTrue(con.in_transaction)
                return original(con, *args)
            with patch.object(task_plans, 'require_ready', side_effect=checked):
                run = self.start()
            with self.assertRaises(workspace.Conflict):
                self.start('second')
            with self.assertRaises(workspace.Conflict):
                runs.start('task', 'different', 'synthetic')
            workspace.update_page(self.page['id'], 0, {'title': 'Changed'})
            with patch.object(acp.Client, 'launch') as launch:
                self.assertFalse(runs.tick())
                launch.assert_not_called()
            self.assertEqual(self.get(run)['state'], 'stale')
            with self.assertRaises(workspace.Conflict):
                self.start('stale')

    def test_mock_actual_subprocess_streaming_success_and_redaction(self):
        run = self.execute()
        self.assertEqual(run['state'], 'succeeded')
        self.assertTrue(run['receipt']['runtime']['prompt_submitted'])
        with db.connect() as con:
            result = runs.events(con, 'task', run['id'])
        serialized = json.dumps(result)
        self.assertIn('Synthetic output', serialized)
        self.assertNotIn('synthetic-token', serialized)
        self.assertNotIn('synthetic-stderr-secret', serialized)
        self.assertNotIn('Never persist', serialized)
        sequences = [event['sequence'] for event in result['events']]
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))
        directory = config.DATA_DIR / 'execution' / run['id']
        self.assertTrue(directory.is_dir())
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(acp.environment().keys(), {'HOME', 'PATH', 'LANG', 'TERM'})
        self.assertNotIn('--bypass', acp.command(directory))
        self.assertNotIn('--shell', acp.command(directory))

    def test_subprocess_failures_never_false_success(self):
        for mode in ('malformed', 'oversized', 'error', 'exit', 'version', 'foreign', 'tools_bound', 'runtime_error', 'bypass', 'failed_tool', 'raw_permission'):
            with self.subTest(mode=mode):
                run = self.execute(mode, mode)
                self.assertNotEqual(run['state'], 'succeeded')
                self.assertNotIn('synthetic-secret', json.dumps(run))
        run = self.execute('native', 'native')
        with db.connect() as con:
            self.assertIn('native denied=True', json.dumps(runs.events(con, 'task', run['id'])))
        self.assertEqual(run['state'], 'failed')  # Denied callback cannot become task success.
        self.assertTrue(run['receipt']['prompt_completed'])
        self.assertEqual(run['receipt']['task_outcome'], 'unverified')

    def test_native_outward_permission_default_deny_no_always(self):
        run = self.execute('permission')
        self.assertEqual(run['permissions'][0]['state'], 'denied')
        with db.connect() as con:
            self.assertIn('decision=no', json.dumps(runs.events(con, 'task', run['id'])))
        permission = run['permissions'][0]
        with self.assertRaises(ValueError):
            runs.decide('task', run['id'], permission['id'], permission['operation_hash'], 'allow_always')
        with self.assertRaises(workspace.Conflict):
            runs.decide('task', run['id'], permission['id'], permission['operation_hash'], 'approve_once')

    def test_independent_client_tool_broker_approve_once_consumed(self):
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'client_tool']):
            run = self.start()
            worker = threading.Thread(target=runs.tick)
            worker.start()
            try:
                pending = self.wait_permission(run)
                row = pending['permissions'][0]
                self.assertEqual(pending['state'], 'awaiting_approval')
                with self.assertRaises(workspace.Conflict):
                    runs.decide('task', run['id'], row['id'], '0' * 64, 'approve_once')
                runs.decide('task', run['id'], row['id'], row['operation_hash'], 'approve_once')
                with self.assertRaises(workspace.Conflict):
                    runs.decide('task', run['id'], row['id'], row['operation_hash'], 'approve_once')
            finally:
                worker.join(5)
                self.assertFalse(worker.is_alive())
        result = self.get(run)
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(result['permissions'][0]['state'], 'consumed')
        self.assertIsNotNone(result['permissions'][0]['consumed_at'])

    def wait_permission(self, run):
        for _ in range(200):
            current = self.get(run)
            if current['permissions']:
                return current
            time.sleep(0.01)
        self.fail('No permission request')

    def test_permission_expiry_and_cancel_no_late_approval(self):
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'client_tool']), patch.object(runs, 'PERMISSION_TIMEOUT', 0.05):
            run = self.start()
            runs.tick()
        self.assertEqual(self.get(run)['permissions'][0]['state'], 'denied')
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'client_tool']):
            run = self.start('cancel')
            worker = threading.Thread(target=runs.tick)
            worker.start()
            pending = self.wait_permission(run)
            runs.cancel('task', run['id'])
            row = pending['permissions'][0]
            with self.assertRaises(workspace.Conflict):
                runs.decide('task', run['id'], row['id'], row['operation_hash'], 'approve_once')
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.get(run)['state'], 'cancelled')

    def test_timeout_cancellation_recovery_never_replay(self):
        with patch.object(acp, 'START_TIMEOUT', 0.1):
            self.assertEqual(self.execute('hang_start')['state'], 'timed_out')
        with patch.object(acp, 'RUN_TIMEOUT', 0.2):
            self.assertEqual(self.execute('hang_prompt', 'prompt-timeout')['state'], 'timed_out')
        with self.enabled():
            run = self.start('recovery')
            runs.recover()
            self.assertEqual(self.get(run)['state'], 'interrupted')
            self.assertFalse(runs.tick())
            self.assertEqual(self.start('recovery')['id'], run['id'])
            run = self.start('requested-cancel')
            self.assertEqual(runs.cancel('task', run['id'])['state'], 'cancelled')
            self.assertEqual(runs.cancel('task', run['id'])['state'], 'cancelled')

    def test_probe_preflight_blocks_interactive_auth_without_launch(self):
        root = Path(self.temp.name)
        snow = root / '.snowflake'
        snow.mkdir()
        (snow / 'connections.toml').write_text('[myorg-myaccount]\nauthenticator="externalbrowser"\n')
        with patch.object(acp.Path, 'home', return_value=root), patch.dict('os.environ', {}, clear=True), patch.object(acp.Client, 'launch') as launch:
            result = acp.probe(root)
        self.assertEqual(result['state'], 'setup_blocked')
        self.assertIn('no-browser', result['reason'])
        self.assertFalse(result['process_launched'])
        self.assertFalse(result['prompt_submitted'])
        launch.assert_not_called()

    def test_dispatch_boundary_precedes_write_and_cancel_sends_nothing(self):
        client = acp.Client(config.DATA_DIR, lambda *_: None, lambda _: None)
        calls = []
        try:
            def boundary():
                calls.append('boundary')
                raise acp.Cancelled()
            with patch.object(client, 'send') as send:
                with self.assertRaises(acp.Cancelled):
                    client.request('session/prompt', {}, boundary)
                send.assert_not_called()
            self.assertEqual(calls, ['boundary'])
            self.assertFalse(client.prompt_dispatch['boundary_committed'])
            client.cancelled = lambda: True
            with patch('mn.task_acp.os.write') as write:
                with self.assertRaises(acp.Cancelled):
                    client.send({'method': 'session/prompt'})
                write.assert_not_called()
        finally:
            client.close()

    def test_cancel_before_dispatch_and_failed_durable_boundary_send_no_prompt(self):
        original_mode = acp.Client.standard_mode
        sent_methods = []
        original_send = acp.Client.send
        def tracked(client, message, **kwargs):
            sent_methods.append(message.get('method'))
            return original_send(client, message, **kwargs)
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'success']):
            run = self.start()
            def cancel_in_setup(client):
                result = original_mode(client)
                runs.cancel('task', run['id'])
                return result
            with patch.object(acp.Client, 'standard_mode', cancel_in_setup), patch.object(acp.Client, 'send', tracked):
                runs.tick()
            self.assertNotIn('session/prompt', sent_methods)
            self.assertEqual(self.get(run)['state'], 'cancelled')
            self.assertFalse(self.get(run)['receipt']['runtime']['dispatch']['boundary_committed'])
            sent_methods.clear()
            run = self.start('failed-boundary')
            original_event = runs.event
            def failed_event(con, identifier, kind, payload):
                if kind == 'prompt_dispatch_boundary':
                    raise sqlite3.OperationalError('synthetic durable failure')
                return original_event(con, identifier, kind, payload)
            with patch.object(runs, 'event', failed_event), patch.object(acp.Client, 'send', tracked):
                runs.tick()
            self.assertNotIn('session/prompt', sent_methods)
            result = self.get(run)
            self.assertEqual(result['state'], 'failed')
            self.assertFalse(result['receipt']['runtime']['prompt_submitted'])
            self.assertFalse(result['receipt']['runtime']['dispatch']['boundary_committed'])

    def test_partial_write_cancel_records_ambiguity(self):
        client = acp.Client(config.DATA_DIR, lambda *_: None, lambda _: None)
        from types import SimpleNamespace
        client.process = SimpleNamespace(stdin=SimpleNamespace(fileno=lambda: 1))
        checks = iter([False, True])
        client.cancelled = lambda: next(checks)
        client.prompt_dispatch['boundary_committed'] = True
        try:
            with patch('mn.task_acp.os.write', return_value=3):
                with self.assertRaises(acp.Cancelled):
                    client.send({'method': 'session/prompt'}, prompt_dispatch=True)
            self.assertEqual(client.prompt_dispatch['bytes_written'], 3)
            self.assertFalse(client.prompt_dispatch['write_completed'])
        finally:
            client.process = None
            client.close()

    def test_close_failure_releases_worker_and_controller_and_receipts(self):
        original = acp.Client.close
        def broken(client):
            original(client)
            raise OSError('synthetic cleanup failure')
        with patch.object(acp.Client, 'close', broken):
            result = self.execute()
        self.assertEqual(result['state'], 'failed')
        self.assertTrue(result['receipt']['runtime']['cleanup_failed'])
        self.assertNotIn(result['id'], runs._controllers)
        self.assertFalse(runs._worker_lock.locked())
        self.assertEqual(self.execute(request='after-cleanup')['state'], 'succeeded')

    def test_required_read_denial_and_deadline_cancel_response_fail(self):
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'client_tool']), patch.object(runs, 'PERMISSION_TIMEOUT', 0.01):
            run = self.start()
            runs.tick()
        result = self.get(run)
        self.assertEqual(result['state'], 'failed')
        self.assertTrue(result['receipt']['prompt_completed'])
        self.assertFalse(result['receipt']['task_completed'])
        original = acp.Client.prompt
        def late(client, *args):
            response = original(client, *args)
            time.sleep(0.15)
            return {**response, 'stopReason': 'cancelled'}
        with patch.object(acp, 'RUN_TIMEOUT', 0.1), patch.object(acp.Client, 'prompt', late):
            self.assertEqual(self.execute(request='late-cancel')['state'], 'timed_out')

    def test_permission_requires_explicit_identity_and_input(self):
        with self.enabled():
            run = self.start()
        with db.connect() as con:
            con.execute("update task_runs set state='running' where id=?", (run['id'],))
        options = [{'kind': 'allow_once', 'optionId': 'once'}, {'kind': 'reject_once', 'optionId': 'no'}]
        for index, call in enumerate(({'kind': 'other', 'title': 'mn_task_manifest'},
                                      {'kind': 'read', 'name': 'mn_task_manifest'},
                                      {'kind': 'read', 'name': 'mn_task_manifest', 'rawInput': {'path': '/etc/passwd'}})):
            result = runs.permission(run['id'], {'toolCall': {**call, 'toolCallId': str(index)}, 'options': options}, lambda: False)
            self.assertEqual(result['outcome']['optionId'], 'no')
        runs.cancel('task', run['id'])

    def test_context_pinned_full_chunk_filter_scope_and_staleness(self):
        with self.enabled():
            run = self.start()
        with db.connect() as con:
            row = con.execute('select * from task_runs where id=?', (run['id'],)).fetchone()
            response = runs.context_tool(con, row, 'mn_task_resource', {'ref': self.ref, 'expected_hash': self.source_hash})
            self.assertNotIn('synthetic-secret', response['chunk'])
            self.assertIn('[REDACTED]', response['chunk'])
            self.assertTrue(response['complete'])
            for args in ({'ref': 'page:outside', 'expected_hash': self.source_hash},
                         {'ref': self.ref, 'expected_hash': 'bad'},
                         {'ref': self.ref, 'expected_hash': self.source_hash, 'offset': True},
                         {'ref': self.ref, 'expected_hash': self.source_hash, 'task_id': 'other'}):
                with self.assertRaises(ValueError):
                    runs.context_tool(con, row, 'mn_task_resource', args)
        workspace.update_page(self.page['id'], 0, {'title': 'Changed'})
        with db.connect() as con:
            with self.assertRaises(ValueError):
                runs.context_tool(con, row, 'mn_task_resource', {'ref': self.ref, 'expected_hash': self.source_hash})

    def test_http_strict_bodies_host_origin_and_pagination(self):
        base = '/api/todos/task/runs'
        payload = {'approval_id': self.approved['approval_id'], 'request_id': 'http'}
        self.assertFalse(self.client.get('/api/task-execution/availability').json()['available'])
        self.assertEqual(self.client.post(base, json={**payload, 'flags': ['--bypass']}).status_code, 422)
        self.assertEqual(self.client.post(base, json=payload, headers={'origin': 'https://evil.example'}).status_code, 403)
        response = self.client.post(base, json=payload)
        self.assertEqual(response.status_code, 202)
        run_id = response.json()['id']
        path = base + '/' + run_id
        self.assertEqual(self.client.get(path, headers={'host': 'evil.example'}).status_code, 403)
        self.assertEqual(self.client.get('/api/todos/other/runs/' + run_id).status_code, 404)
        self.assertEqual(self.client.get(path + '/events?after=-1').status_code, 422)
        first = self.client.get(path + '/events?limit=1').json()
        self.assertTrue(first['has_more'])
        second = self.client.get(path + '/events', params={'after': first['next_after']}).json()
        self.assertGreater(second['events'][0]['sequence'], first['next_after'])
        self.assertEqual(self.client.post(path + '/cancel').json()['state'], 'blocked_policy')
        self.assertEqual(self.client.post(path + '/permissions/missing', json={'decision': 'allow_always', 'operation_hash': '0' * 64}).status_code, 422)

    def test_migration_atomic_capacity_concurrent_dedup_and_delete(self):
        with db.connect() as con:
            con.execute('begin immediate')
            runs.migrate(con); runs.migrate(con)
            self.assertTrue(con.in_transaction)
            con.rollback()
        results, errors = [], []
        with self.enabled():
            def start():
                try:
                    results.append(self.start()['id'])
                except Exception as exc:
                    errors.append(exc)
            workers = [threading.Thread(target=start) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertFalse(errors)
        self.assertEqual(len(set(results)), 1)
        db.save_todos([])
        with db.connect() as con:
            run = runs.get(con, 'task', results[0])
            self.assertEqual(run['state'], 'interrupted')
        with patch.object(acp.Client, 'launch') as launch:
            self.assertFalse(runs.tick())
            launch.assert_not_called()

    def test_full_filtered_pagination_capacity_and_orphan_expiry(self):
        body = richdoc.from_markdown('Synthetic long evidence ' * 2200)
        workspace.update_page(self.page['id'], 0, {'body': body})
        with db.connect() as con:
            current = task_plans.read(con, 'task')
        plan = current['plan']['plan']
        source = next(item for item in current['context']['manifest']['resources'] if item['ref'] == self.ref)
        plan['citations'] = [{'ref': self.ref, 'content_hash': source['content_hash']}]
        saved = task_plans.save('task', current['revision'], current['snapshot_hash'], plan)
        self.approved = task_plans.approve('task', saved['revision'], saved['snapshot_hash'], saved['plan']['revision'], saved['plan']['plan_hash'])
        with self.enabled():
            run = self.start()
            with patch.object(runs, 'MAX_RUNS', 1):
                # Capacity is checked inside the same claim transaction.
                with self.assertRaises(workspace.Conflict):
                    self.start('capacity')
        with db.connect() as con:
            row = con.execute('select * from task_runs where id=?', (run['id'],)).fetchone()
            parts, offset = [], 0
            while True:
                chunk = runs.context_tool(con, row, 'mn_task_resource', {'ref': self.ref, 'expected_hash': source['content_hash'], 'offset': offset})
                parts.append(chunk['chunk'])
                if chunk['next_offset'] is None:
                    break
                offset = chunk['next_offset']
            self.assertGreater(len(parts), 1)
            self.assertEqual(context_refs.fingerprint(''.join(parts)), chunk['serialization_hash'])
            self.assertIn('Synthetic long evidence', json.loads(''.join(parts))['text'])
            con.execute('drop trigger task_run_claim_immutable')
            con.execute('update task_runs set created_at=? where id=?', (0, run['id']))
        runs.expire()
        self.assertEqual(self.get(run)['state'], 'timed_out')
        self.assertFalse(runs.tick())

    def test_event_budget_receipt_and_symlink_rejection(self):
        with self.enabled():
            run = self.start()
        with db.connect() as con:
            with self.assertRaises(acp.ProtocolError):
                runs.event(con, run['id'], 'oversized', {'text': 'x' * 20000})
            con.execute('update task_runs set log_bytes=? where id=?', (runs.MAX_LOG_BYTES, run['id']))
            runs.finish(con, run['id'], 'failed', 'Output exceeded budget')
        self.assertEqual(self.get(run)['receipt']['state'], 'failed')
        outside = config.DATA_DIR / 'outside'
        outside.mkdir()
        (config.DATA_DIR / 'execution').symlink_to(outside)
        with self.assertRaises(ValueError):
            runs.execution_dir('a' * 32)


if __name__ == '__main__':
    unittest.main()
