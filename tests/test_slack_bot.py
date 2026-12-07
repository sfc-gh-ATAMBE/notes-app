"""Slack bot tests: disposable SQLite, the real chat worker with a stub model, no Slack network."""
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mn import backup, chat, chat_agent as agent, config, db, slack_bot, vault


class SlackBotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 't.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        slack_bot.setup()
        self.prompts = []

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def worker(self, reply):
        def model(prompt, **kwargs):
            self.prompts.append(prompt)
            return json.dumps(reply(prompt))
        w = agent.Worker(model=model, budget=agent.Budget())
        w.start()
        self.addCleanup(w.stop, 3)
        return w

    def test_classify(self):
        self.assertEqual(slack_bot.classify('draft a doc about Q3 pricing')[0], 'draft')
        self.assertEqual(slack_bot.classify('Write a memo on the Acme renewal')[0], 'draft')
        self.assertEqual(slack_bot.classify('todo: send Bob the deck'), ('todo', 'send Bob the deck'))
        self.assertEqual(slack_bot.classify('remind me to call Ana'), ('todo', 'call Ana'))
        self.assertEqual(slack_bot.classify('what did Acme say about pricing?')[0], 'answer')
        self.assertEqual(slack_bot.strip_mentions('<@U123> hi <@U9>'), 'hi')

    def test_event_dedup(self):
        self.assertTrue(slack_bot.claim_event('Ev1'))
        self.assertFalse(slack_bot.claim_event('Ev1'))
        self.assertTrue(slack_bot.claim_event(None))

    def test_answer_uses_chat_worker_and_thread_conversation_is_reused(self):
        self.worker(lambda p: {'action': 'answer', 'text': 'Acme wants annual billing.'})
        default = chat.transaction(chat.default)['id']
        reply = slack_bot.handle_request('what did Acme want?', 'C1:1.0', ['U2: context line'])
        self.assertEqual(reply, 'Acme wants annual billing.')
        self.assertIn('context line', self.prompts[0])
        self.assertEqual(slack_bot.handle_request('and then?', 'C1:1.0'), 'Acme wants annual billing.')
        with db.connect() as con:
            convs = {r[0] for r in con.execute('select conversation_id from slack_bot_threads')}
        self.assertEqual(len(convs), 1)
        self.assertNotIn(default, convs)  # app's own chat untouched

    def test_draft_creates_page_and_links_it(self):
        self.worker(lambda p: {'action': 'draft', 'summary': 'Drafted', 'sections': [
            {'heading': 'Overview', 'markdown': 'Pricing plan.'}]} if 'Draft this document' in p
            else {'action': 'answer', 'text': 'x'})
        with patch('mn.workspace.export_page'):
            reply = slack_bot.handle_request('draft a doc about pricing', 'C1:2.0')
        self.assertIn('Open the document: http://127.0.0.1:8765/#/ref/page:', reply)
        with db.connect() as con:
            self.assertEqual(con.execute('select count(*) from note_pages where deliverable=1').fetchone()[0], 1)

    def test_todo_appends_to_active_list(self):
        reply = slack_bot.handle_request('todo: send Bob the deck', 'C1:3.0')
        self.assertIn('Added TODO', reply)
        self.assertEqual([t['title'] for t in db.todo_snapshot()['items']], ['send Bob the deck'])

    def test_drafts_decide_once(self):
        did = slack_bot.save_draft('D1', None, '5.0', 'U2', 'hi?', 'hello')
        self.assertEqual(slack_bot.decide(did, 'sent', 'hello!')['draft'], 'hello!')
        self.assertIsNone(slack_bot.decide(did, 'sent'))
        self.assertEqual(slack_bot.sends_today(), 1)
        blocks = slack_bot.draft_blocks(did, 'U2', 'hi?', 'hello')
        self.assertEqual([e['action_id'] for e in blocks[-1]['elements']], ['mn_send', 'mn_edit', 'mn_skip'])

    def test_vault_env_and_file_before_keychain(self):
        with patch.dict('os.environ', {'MN_SECRET_SLACKBOT_BOT_TOKEN': 'xoxb-env'}):
            self.assertEqual(vault.get('slackbot-bot-token'), 'xoxb-env')
        (self.path / 'slackbot-app-token').write_text('xapp-file\n')
        with patch.dict('os.environ', {'MN_SECRETS_DIR': str(self.path)}):
            self.assertEqual(vault.get('slackbot-app-token'), 'xapp-file')

    def test_backup_archive_skips_audio(self):
        meeting = self.path / 'meetings' / 'm1'
        meeting.mkdir(parents=True)
        (meeting / 'notes.md').write_text('notes')
        (meeting / 'audio.wav').write_bytes(b'\0' * 10)
        with tempfile.TemporaryDirectory() as out:
            with tarfile.open(backup.build(out)) as tar:
                names = tar.getnames()
        self.assertIn('meetings.db', names)
        self.assertIn('meetings/m1/notes.md', names)
        self.assertNotIn('meetings/m1/audio.wav', names)


class SlackWiringTest(unittest.TestCase):
    """Gate checks through the Bolt listeners, with a fake Slack client."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 't.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        slack_bot.setup()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def app(self, cfg=None):
        client = MagicMock()
        client.auth_test.return_value = {'user_id': 'UBOT'}
        client.conversations_open.return_value = {'channel': {'id': 'DOWNER'}}
        with patch('slack_bolt.App') as App, patch('slack_sdk.WebClient') as WebClient:
            handlers = {}
            App.return_value.client = client
            App.return_value.event.side_effect = lambda name: lambda f: handlers.setdefault(name, f)
            App.return_value.action.side_effect = lambda name: lambda f: handlers.setdefault(name, f)
            App.return_value.view.side_effect = lambda name: lambda f: handlers.setdefault(name, f)
            slack_bot.build_app('xoxb', 'xapp', 'UOWNER', 'xoxp', cfg or {})
            self.user_client = WebClient.return_value
        return handlers, client

    def test_non_owner_mention_is_refused_without_work(self):
        h, client = self.app()
        with patch.object(slack_bot, 'handle_request') as work:
            h['app_mention']({'channel': 'C1', 'ts': '1.0', 'user': 'USTRANGER', 'text': '<@UBOT> secrets?'},
                             client, {'event_id': 'E1'})
        work.assert_not_called()
        self.assertIn('only take requests', client.chat_postMessage.call_args.kwargs['text'])

    def test_owner_mention_replies_in_thread(self):
        h, client = self.app()
        with patch.object(slack_bot, 'handle_request', return_value='answer') as work:
            h['app_mention']({'channel': 'C1', 'ts': '1.0', 'user': 'UOWNER', 'text': '<@UBOT> status?'},
                             client, {'event_id': 'E2'})
            h['app_mention']({'channel': 'C1', 'ts': '1.0', 'user': 'UOWNER', 'text': '<@UBOT> status?'},
                             client, {'event_id': 'E2'})  # redelivery
        work.assert_called_once()
        self.assertEqual(client.chat_postMessage.call_args.kwargs, {'channel': 'C1', 'thread_ts': '1.0', 'text': 'answer'})

    def test_poll_fallback_serves_owner_dm_once_and_skips_bot_messages(self):
        serve = MagicMock()
        app = SimpleNamespace(client=MagicMock(), mn=SimpleNamespace(
            serve=serve, owner_dm='DOWNER', bot_user='UBOT', owner_id='UOWNER'))
        app.client.conversations_history.return_value = {'messages': [
            {'ts': '2.0', 'user': 'UOWNER', 'text': 'later'}, {'ts': '1.0', 'user': 'UOWNER', 'text': 'first'},
            {'ts': '3.0', 'user': 'UBOT', 'bot_id': 'B1', 'text': 'my own reply'}]}
        since = slack_bot.poll_once(app, 0, search=lambda mn, since: [
            {'channel': 'C1', 'ts': '9.0', 'user': 'UOWNER', 'text': '<@UBOT> hi'}])
        self.assertGreater(since, 0)
        self.assertEqual([c.args[0]['text'] for c in serve.call_args_list], ['first', 'later', '<@UBOT> hi'])
        self.assertEqual(serve.call_args_list[0].args[0]['channel'], 'DOWNER')

    def test_on_behalf_off_by_default_and_send_needs_owner_click(self):
        h, client = self.app()
        with patch.object(slack_bot, 'ask_chat') as ask:
            h['message']({'channel': 'D9', 'channel_type': 'im', 'ts': '2.0', 'user': 'U2', 'text': 'hey'}, client,
                         {'event_id': 'E3', 'authorizations': [{'is_bot': False, 'user_id': 'UOWNER'}]})
        ask.assert_not_called()
        h, client = self.app({'slackbot_reply_on_behalf': True})
        with patch.object(slack_bot, 'ask_chat', return_value=('Sure, Friday works.', 'completed')):
            h['message']({'channel': 'D9', 'channel_type': 'im', 'ts': '2.0', 'user': 'U2', 'text': 'Friday?'}, client,
                         {'event_id': 'E4', 'authorizations': [{'is_bot': False, 'user_id': 'UOWNER'}]})
        self.user_client.chat_postMessage.assert_not_called()  # nothing sent as the owner yet
        blocks = client.chat_postMessage.call_args.kwargs['blocks']
        did = blocks[-1]['elements'][0]['value']
        click = lambda user: {'user': {'id': user}, 'actions': [{'value': did}], 'channel': {'id': 'DOWNER'},
                              'message': {'ts': '9.9'}}
        h['mn_send'](MagicMock(), click('USTRANGER'), client)
        self.user_client.chat_postMessage.assert_not_called()
        h['mn_send'](MagicMock(), click('UOWNER'), client)
        h['mn_send'](MagicMock(), click('UOWNER'), client)  # double click
        self.user_client.chat_postMessage.assert_called_once_with(channel='D9', thread_ts=None, text='Sure, Friday works.')


if __name__ == '__main__':
    unittest.main()
