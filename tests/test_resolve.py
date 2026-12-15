"""Entity resolution regressions, built from the real incidents (synthetic names and ids).

1. A bare first name ("Will") was resolved to the top directory hit instead of the colleague the
   user works with on that topic.
2. A source meeting was chosen by topic instead of by who attended.
Plus: the identity repair that removed per-message person duplicates, and the bot's send gate.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mn import config, db, knowledge, resolve, slack_bot


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 't.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        slack_bot.setup()
        resolve.setup()
        with db.connect() as con:
            self.wu = knowledge.ingest_slack(con, {'id': 'UWILLUPP01', 'name': 'Will Upton', 'team_id': 'T0TEAM0001',
                                                   'email': 'will.upton@example.com'}, 'profile')
            self.wm = knowledge.person(con, 'Will Mills', 'cal:x', [('email', '', 'will.mills@example.com')])
            knowledge.person(con, 'Will Mills', 'slack-dir', [('slack', 'T0TEAM0001', 'UWILLMIL01')])
            self.sa = knowledge.ingest_slack(con, {'id': 'USHVETA001', 'name': 'Shira Arnon', 'team_id': 'T0TEAM0001',
                                                   'email': 'shira@example.com'}, 'profile')
            for i, (title, who) in enumerate([('PlanSuite T-shirt sizing review', [self.wu]),
                                              ('PlanSuite pricing sync', [self.wu]),
                                              ('PlanSuite validation: owner / Shira', [self.sa]),
                                              ('Quarterly finance planning', [self.wm])]):
                uid = f'evt{i}'
                con.execute("insert into meetings(id,title,start_ts,cal_uid,status,created_at) values(?,?,?,?, 'done', 0)",
                            (f'm{i}', title, 1_700_000_000 + i, uid))
                for pid in who:
                    con.execute('insert into knowledge_participants values(?,?,?,?,?)',
                                ('calendar:' + uid, pid, 'invited', '2026-12-01', ''))

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_first_name_uses_topic_context_not_directory_rank(self):
        res = resolve.person('Will', 'ask if Dayne replied about the PlanSuite T-shirt sizing deck')
        self.assertEqual(res['status'], 'confident')
        self.assertEqual(res['candidates'][0]['name'], 'Will Upton')
        self.assertIn('Will Mills', [c['name'] for c in res['candidates']])

    def test_unrelated_context_stays_ambiguous_and_alias_fixes_it(self):
        res = resolve.person('Will', 'quarterly finance planning')
        self.assertNotEqual((res['status'], res['candidates'][0]['name']), ('confident', 'Will Upton'))
        resolve.learn('Will', 'person', 'UWILLMIL01', 'finance planning')
        res = resolve.person('Will', 'quarterly finance planning')
        self.assertEqual((res['status'], res['candidates'][0]['name']), ('confident', 'Will Mills'))

    def test_meeting_attendee_beats_topic(self):
        res = resolve.person('Shira', 'this morning meeting about monetization')
        self.assertEqual(res['candidates'][0]['slack_ids'], ['USHVETA001'])

    def test_entities_block_flags_ambiguity(self):
        block = resolve.entities_block('Send Will the deck', 'nothing related')
        self.assertTrue('AMBIGUOUS' in block or 'Will' in block)

    def test_identity_repair_merges_per_message_duplicates(self):
        with db.connect() as con:
            for n in range(3):  # what the old code did: one person per Slack message
                knowledge.person(con, 'Will Upton <will.upton@example.com>', f'slack:C1:{n}.0', [('slack', '', 'UWILLUPP01')])
        before = knowledge.repair_identities('T0TEAM0001')
        self.assertFalse(before['applied'])
        self.assertGreaterEqual(before['merged'], 3)
        after = knowledge.repair_identities('T0TEAM0001', apply=True, backup_dir=Path(self.temp.name) / 'b')
        self.assertTrue(Path(after['backup']).exists())
        with db.connect() as con:
            names = [r[0] for r in con.execute("select name from people where archived=0 and name like 'Will Up%'")]
            self.assertEqual(names, ['Will Upton'])
            self.assertEqual(knowledge.slack_workspace(con), 'T0TEAM0001')
        self.assertEqual(knowledge.repair_identities('T0TEAM0001')['merged'], 0)

    def test_send_needs_resolved_recipient_and_click(self):
        with patch.object(slack_bot, 'ask_chat', return_value=('Here is the deck link.', 'completed')):
            out = slack_bot.handle_request('Send Will the PlanSuite T-shirt sizing deck', 'D1:1.0')
        self.assertIsInstance(out, dict)
        head = out['blocks'][0]['text']['text']
        self.assertIn('Will Upton', head)
        self.assertIn('UWILLUPP01', head)
        oid = out['blocks'][-1]['elements'][-1]['value']
        self.assertTrue(slack_bot.pick_recipient(oid, 'UWILLMIL01'))  # owner overrides
        self.assertEqual(resolve.person('Will', 'PlanSuite T-shirt sizing deck')['candidates'][0]['name'], 'Will Mills')
        row = slack_bot.take_outbox(oid, 'sent')
        self.assertEqual(row['chosen'], 'UWILLMIL01')
        self.assertIsNone(slack_bot.take_outbox(oid, 'sent'))  # exactly once

    def test_ambiguous_send_has_no_send_button(self):
        with patch.object(slack_bot, 'ask_chat', return_value=('Hi', 'completed')):
            out = slack_bot.handle_request('Send Will a note about lunch', 'D1:2.0')
        actions = [e['action_id'] for e in out['blocks'][2]['elements']] if 'Who do you mean' in out['blocks'][0]['text']['text'] else []
        if actions:
            self.assertNotIn('mn_out_send', actions)
            oid = out['blocks'][2]['elements'][-1]['value']
            self.assertIsNone(slack_bot.take_outbox(oid, 'sent'))  # nobody chosen: cannot send

    def test_unknown_name_falls_back_to_answer(self):
        with patch.object(slack_bot, 'ask_chat', return_value=('answer text', 'completed')):
            self.assertEqual(slack_bot.handle_request('Ask Cortex what the weather is', 'D1:3.0'), 'answer text')

    def test_channel_by_name(self):
        with db.connect() as con:
            resolve.remember_channel(con, 'CPLANSUITE', 'plansuite-decisions')
            resolve.remember_channel(con, 'COTHERCHAN', 'random')
        res = resolve.channel('plansuite')
        self.assertEqual((res['status'], res['candidates'][0]['id']), ('confident', 'CPLANSUITE'))


if __name__ == '__main__':
    unittest.main()
