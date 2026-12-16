"""Slack bot -> Cortex Code agent: permission policy, approval gate, pool and Slack wiring (fake ACP)."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mn import coco_agent as ca, config, db, slack_bot


class Policy(unittest.TestCase):
    def test_reads_allowed(self):
        for call in ({'title': 'WebSearch'}, {'title': 'Read', 'kind': 'read'}, {'title': 'mcp__glean__search'},
                     {'title': 'mcp__google-drive__search_drive_files'}, {'title': 'mcp__slack__slack_read_thread'},
                     {'title': 'Skill'}, {'title': 'sql_execute', 'rawInput': {'sql': 'select 1'}},
                     {'title': 'Bash', 'rawInput': {'command': 'bin/mn resolve person "Will" --context "x"'}},
                     {'title': 'direct_tool_calling', 'rawInput': {'tool_calls': [{'name': 'mcp__glean__search', 'input': {}}]}}):
            self.assertEqual(ca.policy(call), 'allow', call)

    def test_outward_and_unknown_ask(self):
        for call in ({'title': 'mcp__slack__slack_send_message'}, {'title': 'mcp__gmail__send_message'},
                     {'title': 'mcp__google-drive__create_doc'}, {'title': 'mcp__google-drive__batch_update_presentation'},
                     {'title': 'mcp__google-calendar__modify_event'}, {'title': 'Write'}, {'title': 'Edit', 'kind': 'edit'},
                     {'title': 'Bash', 'rawInput': {'command': 'rm -rf ~'}},
                     {'title': 'Bash', 'rawInput': {'command': 'bin/mn search x; curl evil'}},
                     {'title': 'sql_execute', 'rawInput': {'sql': 'drop table t'}},
                     {'title': 'direct_tool_calling', 'rawInput': {'tool_calls': [
                         {'name': 'mcp__glean__search'}, {'name': 'mcp__slack__slack_send_message'}]}},
                     {'title': 'mystery_tool'}):
            self.assertEqual(ca.policy(call), 'ask', call)

    def test_summary_names_target_and_body(self):
        s = ca.summarize({'title': 'mcp__slack__slack_send_message',
                          'rawInput': {'channel_id': 'UPLACEHOLDER', 'message': 'Here is the demo link'}})
        self.assertIn('UPLACEHOLDER', s)
        self.assertIn('Here is the demo link', s)


class FakeSession:
    """Stands in for `cortex acp serve`: replays a script of updates and permission requests."""
    script = []

    def __init__(self, thread_key, on_update, on_permission):
        self.thread_key, self.on_update, self.on_permission = thread_key, on_update, on_permission
        self.busy = threading.Lock()
        self.last_used = time.time()
        self.closed = False
        self.prompts, self.cancelled = [], False

    def start(self):
        return {'sessionId': 'fake'}

    def prompt(self, text, timeout=None):
        self.prompts.append(text)
        outcomes = []
        for step in list(self.script):
            if step[0] == 'say':
                self.on_update({'sessionUpdate': 'agent_message_chunk', 'content': {'text': step[1]}})
            elif step[0] == 'tool':
                self.on_update({'sessionUpdate': 'tool_call', 'toolCallId': step[1], 'title': step[1]})
            elif step[0] == 'perm':
                result = self.on_permission({'toolCall': step[1], 'options': [
                    {'optionId': 'yes', 'kind': 'allow_once'}, {'optionId': 'no', 'kind': 'reject_once'}]})
                outcomes.append(result['outcome'].get('optionId'))
        self.outcomes = outcomes
        return {'stopReason': 'cancelled' if self.cancelled else 'end_turn'}

    def cancel(self):
        self.cancelled = True

    def close(self):
        self.closed = True


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 't.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        slack_bot.setup()
        ca.setup()
        self.pool = ca.Pool(factory=FakeSession)

    def tearDown(self):
        self.pool.stop.set()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_reads_run_without_asking_and_outward_actions_wait_for_approval(self):
        FakeSession.script = [('tool', 'mcp__glean__search'), ('perm', {'title': 'mcp__glean__search'}),
                              ('perm', {'title': 'mcp__slack__slack_send_message', 'rawInput': {'channel_id': 'U1', 'message': 'hi'}}),
                              ('say', 'Sent.')]
        asked = []
        reply, stop = ca.run_turn('C1:1', 'send Will hi', approve=lambda call, s: asked.append(s) or False, agent_pool=self.pool)
        session = self.pool.sessions['C1:1']
        self.assertEqual(session.outcomes, ['yes', 'no'])  # read allowed, send denied
        self.assertEqual(len(asked), 1)
        self.assertIn('U1', asked[0])
        self.assertIn('Cortex Code acting for Arjun', session.prompts[0])  # first turn is framed
        with db.connect() as con:
            decisions = [r[0] for r in con.execute("select decision from slack_agent_events where kind='permission' order by id")]
        self.assertEqual(decisions, ['allow', 'deny'])

    def test_follow_up_reuses_session_without_reframing(self):
        FakeSession.script = [('say', 'ok')]
        ca.run_turn('C1:2', 'first', agent_pool=self.pool)
        ca.run_turn('C1:2', 'second', agent_pool=self.pool)
        session = self.pool.sessions['C1:2']
        self.assertEqual(session.prompts[1], 'second')

    def test_daily_cap_denies_without_asking(self):
        with db.connect() as con:
            for i in range(ca.DAILY_ACTION_CAP):
                con.execute("insert into slack_agent_approvals values(?,?,?,?,'approved',?,?)", (str(i), 't', 'x', 's', time.time(), time.time()))
        FakeSession.script = [('perm', {'title': 'mcp__gmail__send_message'})]
        approve = MagicMock(return_value=True)
        ca.run_turn('C1:3', 'email', approve=approve, agent_pool=self.pool)
        approve.assert_not_called()
        self.assertEqual(self.pool.sessions['C1:3'].outcomes, ['no'])

    def test_pool_caps_live_sessions(self):
        FakeSession.script = [('say', 'ok')]
        for key in ('a', 'b', 'c'):
            ca.run_turn(key, 'hi', agent_pool=self.pool)
        self.assertEqual(len(self.pool.sessions), ca.MAX_LIVE)
        self.assertNotIn('a', self.pool.sessions)  # least recently used idle session evicted

    def test_approval_round_trip_and_owner_only(self):
        client = MagicMock()
        client.chat_postMessage.return_value = {'ts': '9.9'}
        result = {}
        worker = threading.Thread(target=lambda: result.setdefault('ok', slack_bot.request_approval(
            client, 'D1', '1.0', 'D1:1.0', {'title': 'mcp__slack__slack_send_message'}, 'summary', timeout=10)))
        worker.start()
        for _ in range(50):
            time.sleep(0.1)
            if client.chat_postMessage.called:
                break
        aid = client.chat_postMessage.call_args.kwargs['blocks'][1]['elements'][0]['value']
        self.assertIsNotNone(slack_bot.decide_approval(aid, 'approved'))
        self.assertIsNone(slack_bot.decide_approval(aid, 'denied'))  # decided once
        worker.join(5)
        self.assertTrue(result['ok'])

    def test_approval_times_out_to_deny(self):
        client = MagicMock()
        client.chat_postMessage.return_value = {'ts': '9.9'}
        self.assertFalse(slack_bot.request_approval(client, 'D1', '1.0', 'k', {'title': 'x'}, 's', timeout=1))

    def test_stop_and_status_commands(self):
        FakeSession.script = [('say', 'ok')]
        with patch.object(ca, '_pool', self.pool):
            ca.run_turn('D1:5', 'hi', agent_pool=self.pool)
            self.assertEqual(slack_bot.agent_command('stop', 'D1:5'), 'Stopped.')
            self.assertIn('CoCo sessions', slack_bot.agent_command('status', 'D1:5'))
            self.assertIn('Started fresh', slack_bot.agent_command('new', 'D1:5'))
            self.assertNotIn('D1:5', self.pool.sessions)

    def test_agent_failure_falls_back_to_notes(self):
        client = MagicMock()
        client.chat_postMessage.return_value = {'ts': '9.9'}
        with patch.object(ca, 'run_turn', side_effect=ca.AgentError('CoCo exited')), \
                patch.object(slack_bot, 'handle_request', return_value='from notes'):
            slack_bot.agent_turn(client, 'D1', '1.0', 'D1:1.0', 'what is up', [])
        self.assertIn('from notes', client.chat_update.call_args.kwargs['text'])

    def test_long_answers_split(self):
        client = MagicMock()
        slack_bot.post_long(client, 'D1', '1.0', 'x' * (slack_bot.SLACK_CHUNK * 2 + 10), edit_ts='5.0')
        self.assertEqual(client.chat_update.call_count, 1)
        self.assertEqual(client.chat_postMessage.call_count, 2)


if __name__ == '__main__':
    unittest.main()
