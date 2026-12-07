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
        root = Path(self.temp.name).resolve()
        self.patches = [patch.object(config, 'DATA_DIR', root), patch.object(config, 'CONFIG_PATH', root / 'config.json'),
                        patch.object(db, 'DB_PATH', root / 'db.sqlite')]
        for item in self.patches:
            item.start()
        # These tests cover the Cortex Code ACP runtime; tests/test_task_agent.py covers the native loop.
        (root / 'config.json').write_text(json.dumps({**config.DEFAULTS, 'task_backend': 'cortex_acp'}))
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
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(acp, 'availability', return_value={'available': True}))
        stack.enter_context(patch.object(acp, 'probe_preflight', return_value={'safe_to_launch': True}))
        def verified(client):
            client.runtime_verified = True
            return {'policy_verified': True, 'fixture_only': True}
        stack.enter_context(patch.object(acp.Client, 'verify_runtime', verified))
        stack.enter_context(patch.object(acp.Client, 'policy_evidence', return_value={'fixture_only': True}))
        return stack

    def execute(self, mode='success', request='synthetic'):
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), mode]):
            run = self.start(request)
            runs.tick()
        return self.get(run)

    def test_new_tools_actual_subprocess_callbacks_and_neighbor_denial(self):
        from mn import task_gather
        with db.connect() as con:
            manifest = task_context.manifest(con, 'task')
        task_gather.compile_context('task', manifest['manifest_hash'], 0)
        with db.connect() as con:
            current = task_plans.read(con, 'task')
        plan = current['plan']['plan']
        source = next(item for item in current['context']['manifest']['resources'] if item['requested_ref'] == self.ref)
        plan['citations'] = [{'ref': self.ref, 'content_hash': source['content_hash']}]
        saved = task_plans.save('task', current['revision'], current['snapshot_hash'], plan)
        self.approved = task_plans.approve('task', saved['revision'], saved['snapshot_hash'], saved['plan']['revision'], saved['plan']['plan_hash'])
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'gather_tools']):
            run = self.start('gather')
            stop = threading.Event()
            def approve():
                while not stop.wait(0.01):
                    value = self.get(run)
                    for item in value['permissions']:
                        if item['state'] == 'pending':
                            try:
                                runs.decide('task', run['id'], item['id'], item['operation_hash'], 'approve_once')
                            except workspace.Conflict:
                                pass
            broker = threading.Thread(target=approve)
            broker.start()
            try:
                runs.tick()
            finally:
                stop.set(); broker.join(2)
        value = self.get(run)
        self.assertEqual(value['state'], 'failed', 'denied neighbor callback prevents success')
        with db.connect() as con:
            evidence = runs.events(con, 'task', run['id'], limit=100)
        output = json.dumps(evidence)
        for name in ('mn_knowledge_search', 'mn_relationships', 'mn_source_read', 'mn_context_compile'):
            self.assertIn(name + ':ok=True', output)
        self.assertIn('neighbor_denied=True', output)
        self.assertFalse(db.list_todos('active')[0]['done'])

    def test_runtime_policy_proof_required_and_expires(self):
        identity = {'binary_hash': 'synthetic', 'connection': acp.CONNECTION, 'settings_hash': 'synthetic'}
        proof = {'verified_at': time.time(), 'identity': identity, 'policy_verified': True}
        with patch.object(acp, '_proof', proof), patch.object(acp, 'runtime_identity', return_value=identity):
            self.assertTrue(acp.availability()['available'])
            with patch.object(acp, 'runtime_identity', return_value={**identity, 'settings_hash': 'changed'}):
                self.assertFalse(acp.availability()['available'])
            proof['verified_at'] = time.time() - acp.PROOF_TTL - 1
            self.assertFalse(acp.availability()['available'])
        client = acp.Client(config.DATA_DIR, lambda *_: None, lambda _: None)
        try:
            with patch.object(acp, 'availability', return_value={'available': True}), patch.object(client, 'request') as request:
                with self.assertRaises(acp.RuntimeBlocked):
                    client.prompt('private synthetic task', lambda: None)
                request.assert_not_called()
        finally:
            client.close()

    def test_runtime_config_and_explicit_verify_http_boundary(self):
        directory = config.DATA_DIR / 'synthetic-runtime'
        directory.mkdir()
        acp.prepare_directory(directory)
        settings = json.loads((directory / '.cortex/settings.json').read_text())
        self.assertEqual(settings['cortexAgentConnectionName'], acp.CONNECTION)
        self.assertEqual(set(settings['permissions']['onlyAllow']), acp.TOOL_NAMES)
        self.assertFalse(settings['permissions']['dangerouslyAllowAll'])
        self.assertTrue(settings['disableAllHooks'])
        self.assertEqual(acp.environment(directory)['CORTEX_DISABLE_BUNDLED_SKILLS'], '__all__')
        path = '/api/task-execution/verify'
        with patch.object(acp, 'probe') as probe:
            self.assertEqual(self.client.post(path, json={'allow_login': True, 'flags': ['--bypass']}).status_code, 422)
            self.assertEqual(self.client.post(path, json={'allow_login': True}, headers={'origin': 'https://evil.example'}).status_code, 403)
            self.assertEqual(self.client.post(path, json={'allow_login': 'true'}).status_code, 422)
            probe.assert_not_called()

    def test_same_process_functional_probe_requires_both_callbacks_and_marker(self):
        directory = config.DATA_DIR / 'functional'
        directory.mkdir()
        acp.prepare_directory(directory)
        client = acp.Client(directory, lambda *_: None, lambda _: None)
        client.session_id = 'synthetic-session'
        checks = {'hooks_disabled': True, 'no_skills': True, 'requested_inference_connection': True,
                  'registered_declaration_count_matches': True, 'zero_tool_resources': True, 'client_tools_registered': True}
        def complete(method, params):
            client.on_request('mn_task_manifest', {})
            client.on_request('mn_task_resource', {'ref': 'page:synthetic', 'expected_hash': '0' * 64})
            client.on_request('mn_knowledge_search', {'query': 'synthetic', 'limit': 1})
            client.on_request('mn_relationships', {'focus': 'page:synthetic', 'limit': 1})
            client.on_request('mn_source_read', {'ref': 'page:synthetic', 'expected_hash': '0' * 64})
            client.on_request('mn_context_compile', {})
            client.on_request('mn_task_draft', {'filename': 'synthetic.txt', 'content': 'MN_SYNTHETIC_RUNTIME_42', 'operation': 'create', 'expected_hash': None})
            client.on_update({'sessionUpdate': 'agent_message_chunk', 'content': {'text': 'MN_SYNTHETIC_RUNTIME_42'}})
            return {'stopReason': 'end_turn'}
        try:
            with patch.object(client, 'request', side_effect=complete), patch.object(client, 'policy_evidence', return_value=checks):
                self.assertTrue(client.verify_runtime()['policy_verified'])
            self.assertTrue(client.runtime_verified)
            self.assertFalse(client.prompt_dispatch['write_completed'])
            with patch.object(client, 'request', return_value={'stopReason': 'end_turn'}), patch.object(client, 'policy_evidence', return_value=checks):
                with self.assertRaises(acp.RuntimeBlocked):
                    client.verify_runtime()
            self.assertFalse(client.runtime_verified)
            (directory / '.cortex/settings.json').write_text('{}')
            self.assertFalse(client.configuration_intact())
        finally:
            client.close()

    def test_policy_evidence_rejects_extra_tool_or_skill(self):
        from types import SimpleNamespace
        directory = config.DATA_DIR / 'evidence'
        directory.mkdir()
        logs = directory / 'runtime/logs'
        logs.mkdir(parents=True)
        messages = ['All hooks disabled via disableAllHooks', 'Discovered 0 skill(s): (none)',
                    'AgentService initialized with dedicated agent connection: ' + acp.CONNECTION,
                    *['Registering client tool: ' + name for name in acp.TOOL_NAMES],
                    f'Sending request with {len(acp.CLIENT_TOOLS)} tools, 0 tool resources']
        path = logs / 'coco.log'
        client = acp.Client(directory, lambda *_: None, lambda _: None)
        client.process = SimpleNamespace(pid=123)
        try:
            path.write_text('\n'.join(json.dumps({'pid': 123, 'msg': msg}) for msg in messages))
            self.assertTrue(all(client.policy_evidence().values()))
            for extra in (f'Sending request with {len(acp.CLIENT_TOOLS) + 1} tools, 0 tool resources', 'Discovered 1 skill(s): bad'):
                path.write_text('\n'.join(json.dumps({'pid': 123, 'msg': msg}) for msg in messages + [extra]))
                self.assertFalse(all(client.policy_evidence().values()))
        finally:
            client.process = None
            client.close()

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

    def test_run_login_consent_http_typed_immutable_and_initial_only(self):
        path = '/api/todos/task/runs'
        body = {'approval_id': self.approved['approval_id'], 'request_id': 'login'}
        def preflight(*, allow_login=False):
            return {'safe_to_launch': allow_login, 'reason': 'Explicit run login consent required'}
        with self.enabled(), patch.object(acp, 'probe_preflight', side_effect=preflight), patch.object(acp.Client, 'launch') as launch:
            for invalid in ('true', 1, None):
                self.assertEqual(self.client.post(path, json={**body, 'allow_login': invalid}).status_code, 422)
            blocked = self.client.post(path, json=body).json()
            self.assertEqual(blocked['state'], 'blocked_policy')
            self.assertFalse(blocked['allow_login'])
            self.assertFalse(runs.tick())
            launch.assert_not_called()
            self.assertEqual(self.client.post(path, json={**body, 'allow_login': True}).status_code, 409)
            allowed_body = {**body, 'request_id': 'allowed', 'allow_login': True}
            allowed = self.client.post(path, json=allowed_body).json()
            self.assertEqual(allowed['state'], 'requested')
            self.assertTrue(allowed['allow_login'])
            self.assertEqual(self.client.post(path, json=allowed_body).json()['id'], allowed['id'])
            self.assertEqual(self.client.post(path, json={**allowed_body, 'allow_login': False}).status_code, 409)
            with db.connect() as con:
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute('update task_runs set allow_login=0 where id=?', (allowed['id'],))
            runs.cancel('task', allowed['id'])
            self.assertFalse(runs.tick())
            launch.assert_not_called()
            restarted = runs.start('task', self.approved['approval_id'], 'restart', allow_login=True)
            runs.recover()
            self.assertEqual(self.get(restarted)['state'], 'interrupted')
            self.assertFalse(runs.tick())
            launch.assert_not_called()

    def test_explicit_consent_initial_worker_success_no_replay(self):
        def preflight(*, allow_login=False):
            return {'safe_to_launch': allow_login, 'reason': 'Explicit consent required'}
        with self.enabled(), patch.object(acp, 'probe_preflight', side_effect=preflight), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'success']):
            response = self.client.post('/api/todos/task/runs', json={'approval_id': self.approved['approval_id'], 'request_id': 'consented', 'allow_login': True})
            self.assertEqual(response.status_code, 202)
            run = response.json()
            self.assertTrue(runs.tick())
            self.assertEqual(self.get(run)['state'], 'succeeded')
            self.assertTrue(self.get(run)['allow_login'])
            with patch.object(acp.Client, 'launch') as launch:
                self.assertFalse(runs.tick())
                self.assertEqual(runs.start('task', self.approved['approval_id'], 'consented', allow_login=True)['id'], run['id'])
                self.assertFalse(runs.tick())
                launch.assert_not_called()

    def test_persisted_consent_cannot_authorize_another_process(self):
        with self.enabled():
            run = runs.start('task', self.approved['approval_id'], 'orphan', allow_login=True)
            with runs._controller_lock:
                runs._login_claims.discard(run['id'])
            with patch.object(acp.Client, 'launch') as launch:
                self.assertFalse(runs.tick())
                launch.assert_not_called()
            self.assertEqual(self.get(run)['state'], 'blocked_policy')

    def test_verified_externalbrowser_available_with_separate_auth_requirement(self):
        identity = {'binary_hash': 'synthetic', 'connection': acp.CONNECTION, 'settings_hash': 'synthetic'}
        proof = {'verified_at': time.time(), 'identity': identity, 'policy_verified': True}
        with patch.object(acp, '_proof', proof), patch.object(acp, 'runtime_identity', return_value=identity), patch.object(acp, 'probe_preflight', return_value={'safe_to_launch': False, 'reason': 'Browser consent required'}), patch.object(acp.Client, 'launch') as launch:
            status = acp.availability()
            self.assertTrue(status['available'])
            self.assertTrue(status['runtime_ready'])
            self.assertTrue(status['auth_requirements']['run_specific_consent_required'])
            launch.assert_not_called()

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

    def test_each_setup_phase_and_probe_timeout_and_cancellation(self):
        with patch.object(acp, 'START_TIMEOUT', 0.1):
            for mode in ('hang_session', 'hang_mode'):
                with self.subTest(mode=mode):
                    self.assertEqual(self.execute(mode, mode)['state'], 'timed_out')
        for method, phase in (('initialize', 'initialize'), ('new_session', 'session_new'), ('standard_mode', 'mode'), ('verify_runtime', 'policy_probe')):
            with self.subTest(cancel_phase=phase), self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'success']):
                run = self.start('cancel-' + phase)
                def cancelled(client):
                    client.phase = phase
                    runs.cancel('task', run['id'])
                    raise acp.Cancelled()
                with patch.object(acp.Client, method, cancelled):
                    runs.tick()
                result = self.get(run)
                self.assertEqual(result['state'], 'cancelled')
                self.assertFalse(result['receipt']['runtime']['prompt_submitted'])
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'success']), patch.object(acp.Client, 'verify_runtime', side_effect=TimeoutError):
            run = self.start('probe-timeout'); runs.tick()
            self.assertEqual(self.get(run)['state'], 'timed_out')

    def test_probe_preflight_blocks_interactive_auth_without_launch(self):
        root = Path(self.temp.name)
        snow = root / '.snowflake'
        snow.mkdir()
        (snow / 'connections.toml').write_text(f'[{acp.CONNECTION}]\nauthenticator="externalbrowser"\n')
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

    def test_source_change_during_cleanup_cannot_publish_success(self):
        original = acp.Client.close
        def stale(client):
            original(client)
            workspace.update_page(self.page['id'], 0, {'title': 'Changed during cleanup'})
        with patch.object(acp.Client, 'close', stale):
            result = self.execute()
        self.assertEqual(result['state'], 'stale')
        self.assertEqual(result['receipt']['state'], 'stale')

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
            con.execute("update task_runs set state='running' where id=?", (run['id'],))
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
            con.execute("update task_runs set state='running' where id=?", (run['id'],))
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

    def draft_run(self):
        with self.enabled():
            run = self.start()
        runs.execution_dir(run['id'])
        with db.connect() as con:
            con.execute("update task_runs set state='running' where id=?", (run['id'],))
        return run

    def draft_grant(self, run, args, decision='approve_once'):
        result = {}
        params = {'toolCall': {'toolCallId': 'draft-' + str(time.monotonic_ns()), 'name': 'mn_task_draft',
                  'kind': 'edit', 'rawInput': args}, 'options': [{'kind': 'allow_once', 'optionId': 'once'}, {'kind': 'reject_once', 'optionId': 'no'}]}
        worker = threading.Thread(target=lambda: result.update(runs.permission(run['id'], params, lambda: False, return_grant=True)))
        worker.start()
        for _ in range(200):
            pending = next((item for item in self.get(run)['permissions'] if item['state'] == 'pending'), None)
            if pending:
                break
            time.sleep(0.01)
        self.assertIsNotNone(pending)
        self.assertEqual(pending['operation']['rawInput'], args)
        runs.decide('task', run['id'], pending['id'], pending['operation_hash'], decision)
        worker.join(3); self.assertFalse(worker.is_alive())
        return result.get('_grant')

    def apply_draft(self, run, args, grant):
        with db.connect() as con:
            con.execute('begin immediate')
            row = con.execute('select * from task_runs where id=?', (run['id'],)).fetchone()
            return runs.draft_tool(con, row, args, grant)

    def test_draft_exact_content_cas_replay_update_and_safe_download(self):
        from mn import task_outputs
        run = self.draft_run()
        args = {'filename': 'review.md', 'content': '# Synthetic\n<script>bad</script>\ntoken=exact-preview', 'operation': 'create', 'expected_hash': None}
        grant = self.draft_grant(run, args)
        with self.assertRaises(ValueError):
            self.apply_draft(run, {**args, 'content': 'changed'}, grant)
        output = self.apply_draft(run, args, grant)
        with self.assertRaises(ValueError):
            self.apply_draft(run, args, grant)
        path = '/api/todos/task/runs/' + run['id'] + '/outputs/' + output['id']
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, args['content'].encode())
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertIn('attachment;', response.headers['content-disposition'])
        self.assertIn('text/markdown', response.headers['content-type'])
        self.assertEqual(self.client.get(path, headers={'origin': 'https://evil.example'}).status_code, 403)
        self.assertEqual(self.client.get(path.replace('/task/', '/other/')).status_code, 404)
        update = {**args, 'operation': 'update', 'expected_hash': output['content_hash'], 'content': 'Updated local draft'}
        next_output = self.apply_draft(run, update, self.draft_grant(run, update))
        self.assertEqual(next_output['revision'], 2)
        self.assertEqual(self.client.get(path).status_code, 404)
        with self.assertRaises(ValueError):
            self.apply_draft(run, update, self.draft_grant(run, update))
        self.assertEqual(self.get(run)['outputs'][0]['provenance']['plan_revision'], self.approved['plan']['revision'])
        self.assertFalse(db.list_todos('active')[0]['done'])
        for filename in ('../bad.md', '/bad.txt', 'bad.html', 'bad.svg', 'x/y.md', 'bad\\r\\n.txt'):
            with self.assertRaises(ValueError):
                task_outputs.validate({**args, 'filename': filename})
        with self.assertRaises(ValueError):
            task_outputs.validate({**args, 'content': 'a' * 8001})
        with self.assertRaises(ValueError):
            task_outputs.validate({**args, 'content': '\ud800'})

    def test_draft_denial_cancel_stale_symlink_tamper_and_failed_write_burn(self):
        from mn import task_outputs
        run = self.draft_run()
        args = {'filename': 'review.txt', 'content': 'Synthetic only', 'operation': 'create', 'expected_hash': None}
        self.assertIsNone(self.draft_grant(run, args, 'deny'))
        outputs = config.DATA_DIR / 'execution' / run['id'] / 'outputs'
        self.assertFalse(outputs.exists())
        grant = self.draft_grant(run, args)
        outside = config.DATA_DIR / 'outside'; outside.mkdir()
        outputs.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.apply_draft(run, args, grant)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.get(run)['permissions'][-1]['state'], 'applied', 'failed filesystem write burns approval')
        outputs.unlink()
        with self.assertRaises(ValueError):
            self.apply_draft(run, args, grant)
        output = self.apply_draft(run, args, self.draft_grant(run, args))
        stored = outputs / (output['id'] + '-' + args['filename'])
        stored.unlink(); stored.symlink_to(config.DATA_DIR / 'db.sqlite')
        with db.connect() as con:
            with self.assertRaises(ValueError):
                task_outputs.download(con, 'task', run['id'], output['id'])
        grant = self.draft_grant(run, {**args, 'filename': 'cancel.txt'})
        runs.cancel('task', run['id'])
        with self.assertRaises(ValueError):
            self.apply_draft(run, {**args, 'filename': 'cancel.txt'}, grant)
        self.assertEqual(len(self.get(run)['outputs']), 1)

    def test_draft_subprocess_denial_and_approved_receipt(self):
        with patch.object(runs, 'PERMISSION_TIMEOUT', 0.02):
            denied = self.execute('draft', 'denied-draft')
        self.assertEqual(denied['state'], 'failed'); self.assertEqual(denied['outputs'], [])
        self.assertFalse((config.DATA_DIR / 'execution' / denied['id'] / 'outputs').exists())
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'draft']):
            run = self.start('approved-draft')
            worker = threading.Thread(target=runs.tick); worker.start()
            pending = self.wait_permission(run)['permissions'][0]
            runs.decide('task', run['id'], pending['id'], pending['operation_hash'], 'approve_once')
            worker.join(5); self.assertFalse(worker.is_alive())
        result = self.get(run)
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(result['permissions'][0]['state'], 'applied')
        self.assertEqual(result['receipt']['outputs'][0]['filename'], 'synthetic.md')

    def test_async_verification_explicit_dedup_cancel_no_authority(self):
        release = threading.Event()
        seen = []
        def probe(directory, **kwargs):
            seen.append(kwargs['allow_login'])
            release.wait(2)
            return {'state': 'cancelled' if kwargs['cancelled']() else 'ready', 'runtime_success': False}
        with patch.object(acp, '_verification_job', None), patch.object(acp, '_verification_stop', None), patch.object(acp, '_proof', None), patch.object(acp, 'probe_preflight', return_value={'safe_to_launch': True}), patch.object(acp, 'probe', side_effect=probe):
            path = '/api/task-execution/verify'
            result = self.client.post(path, json={'allow_login': True})
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.json()['state'], 'running')
            identifier = result.json()['id']
            self.assertEqual(self.client.post(path, json={'allow_login': True}).json()['id'], identifier)
            self.assertFalse(acp.availability()['available'])
            self.assertEqual(self.client.get(path).json()['state'], 'running')
            self.assertEqual(self.client.post(path + '/' + identifier + '/cancel').status_code, 200)
            release.set()
            for _ in range(100):
                if acp.verification_status()['state'] != 'running':
                    break
                time.sleep(0.01)
            self.assertEqual(acp.verification_status()['state'], 'cancelled')
            self.assertEqual(seen, [True])
            self.assertFalse(acp.availability()['available'])

    def test_draft_stale_approval_and_atomic_collision_no_clobber(self):
        from mn import task_outputs
        run = self.draft_run()
        args = {'filename': 'atomic.txt', 'content': 'Synthetic bytes', 'operation': 'create', 'expected_hash': None}
        grant = self.draft_grant(run, args)
        outputs = config.DATA_DIR / 'execution' / run['id'] / 'outputs'; outputs.mkdir(mode=0o700)
        outside = config.DATA_DIR / 'outside.txt'; outside.write_text('Keep me')
        # Fixed synthetic ID permits a collision test without any permission spoof.
        with patch.object(task_outputs.uuid, 'uuid4') as identifier:
            identifier.return_value.hex = 'f' * 32
            collision = outputs / ('f' * 32 + '-atomic.txt'); collision.symlink_to(outside)
            with self.assertRaises(ValueError):
                self.apply_draft(run, args, grant)
        self.assertEqual(outside.read_text(), 'Keep me')
        self.assertEqual(self.get(run)['outputs'], [])
        self.assertFalse(any(name.name.startswith('.draft-') for name in outputs.iterdir()))
        stale_grant = self.draft_grant(run, {**args, 'filename': 'stale.txt'})
        workspace.update_page(self.page['id'], 0, {'title': 'Changed remotely'})
        with self.assertRaises(workspace.Conflict):
            self.apply_draft(run, {**args, 'filename': 'stale.txt'}, stale_grant)
        self.assertEqual(self.get(run)['outputs'], [])

    def test_draft_grant_concurrent_cas_single_effect(self):
        run = self.draft_run()
        args = {'filename': 'once.txt', 'content': 'One synthetic effect', 'operation': 'create', 'expected_hash': None}
        grant = self.draft_grant(run, args)
        results, errors = [], []
        def apply():
            try:
                results.append(self.apply_draft(run, args, grant))
            except ValueError as exc:
                errors.append(exc)
        workers = [threading.Thread(target=apply) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3); self.assertFalse(worker.is_alive())
        self.assertEqual(len(results), 1); self.assertEqual(len(errors), 1)
        self.assertEqual(len(self.get(run)['outputs']), 1)

    def test_cancel_before_launch_never_starts_auth_process(self):
        client = acp.Client(config.DATA_DIR, lambda *_: None, lambda _: None, lambda: True)
        try:
            with patch.object(acp.subprocess, 'Popen') as launch:
                with self.assertRaises(acp.Cancelled):
                    client.launch()
                launch.assert_not_called()
            self.assertFalse((config.DATA_DIR / 'runtime').exists())
        finally:
            client.close()

    def test_background_interactive_startup_blocked_before_process(self):
        with self.enabled(), patch.object(acp, 'probe_preflight', return_value={'safe_to_launch': False, 'reason': 'No noninteractive startup guard'}), patch.object(acp.Client, 'launch') as launch:
            run = self.start()
            runs.tick()
            launch.assert_not_called()
        result = self.get(run)
        self.assertEqual(result['state'], 'blocked_policy')
        self.assertFalse(result['receipt']['runtime']['prompt_submitted'])
        self.assertFalse((config.DATA_DIR / 'execution').exists())

    def test_draft_cancel_at_publication_removes_temporary_bytes(self):
        from mn import task_outputs
        run = self.draft_run()
        args = {'filename': 'cancel.txt', 'content': 'Synthetic cancellation', 'operation': 'create', 'expected_hash': None}
        grant = self.draft_grant(run, args)
        checks = []
        def stopped():
            checks.append(True)
            return len(checks) == 5
        with db.connect() as con:
            con.execute('begin immediate')
            row = con.execute('select * from task_runs where id=?', (run['id'],)).fetchone()
            with self.assertRaises(acp.Cancelled):
                runs.draft_tool(con, row, args, grant, stopped)
        outputs = config.DATA_DIR / 'execution' / run['id'] / 'outputs'
        self.assertEqual(list(outputs.iterdir()), [])
        self.assertEqual(self.get(run)['outputs'], [])
        self.assertEqual(self.get(run)['permissions'][-1]['state'], 'applied')

    def test_required_file_cannot_succeed_with_chat_only(self):
        with db.connect() as con:
            current = task_plans.read(con, 'task')
        plan = current['plan']['plan']; plan['outputs'] = ['Save a local draft']
        saved = task_plans.save('task', current['revision'], current['snapshot_hash'], plan)
        self.approved = task_plans.approve('task', saved['revision'], saved['snapshot_hash'], saved['plan']['revision'], saved['plan']['plan_hash'])
        result = self.execute()
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['receipt']['outputs'], [])
        self.assertIn('without the planned local draft', result['error'])

    def test_all_named_files_required_and_source_stale_at_completion(self):
        with db.connect() as con:
            current = task_plans.read(con, 'task')
        plan = current['plan']['plan']; plan['outputs'] = ['synthetic.md and second.txt']
        saved = task_plans.save('task', current['revision'], current['snapshot_hash'], plan)
        self.approved = task_plans.approve('task', saved['revision'], saved['snapshot_hash'], saved['plan']['revision'], saved['plan']['plan_hash'])
        with self.enabled(), patch.object(acp, 'command', return_value=[sys.executable, str(FIXTURE), 'draft']):
            run = self.start('partial-files')
            worker = threading.Thread(target=runs.tick); worker.start()
            pending = self.wait_permission(run)['permissions'][0]
            runs.decide('task', run['id'], pending['id'], pending['operation_hash'], 'approve_once')
            worker.join(5); self.assertFalse(worker.is_alive())
        result = self.get(run)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual([output['filename'] for output in result['outputs']], ['synthetic.md'])
        original = acp.Client.prompt
        def stale(client, *args):
            response = original(client, *args)
            workspace.update_page(self.page['id'], 0, {'title': 'Changed during prompt'})
            return response
        with patch.object(acp.Client, 'prompt', stale):
            self.assertEqual(self.execute(request='stale-finish')['state'], 'stale')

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
