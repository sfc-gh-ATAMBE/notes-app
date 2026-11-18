"""Up/down notifier: message wording, heartbeat states and send routing (no network)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mn import config, notify


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.p = patch.object(config, 'DATA_DIR', Path(self.temp.name))
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.temp.cleanup()

    def test_text(self):
        self.assertIn('is up', notify.startup_text(None))
        self.assertIn('stopped cleanly', notify.startup_text({'ts': 0, 'clean': True}, now=600))
        crash = notify.startup_text({'ts': 0, 'clean': False}, now=7200)
        self.assertIn('unexpected stop', crash)
        self.assertIn('2h 0m', crash)

    def test_heartbeat_clean_flag(self):
        notify._write(False)
        self.assertFalse(notify._read()['clean'])
        with patch.object(notify, '_send_logged'):
            notify.shutdown()
        self.assertTrue(notify._read()['clean'])

    def test_routes_to_bot_token_else_nova(self):
        with patch('mn.vault.get', return_value=None), patch.object(notify, '_nova_send') as nova:
            notify.send('hi')
        nova.assert_called_once_with('hi')
        with patch('mn.vault.get', side_effect=lambda k: {'slackbot-bot-token': 'xoxb', 'slackbot-owner-id': 'U1'}[k]), \
                patch('slack_sdk.WebClient') as client:
            notify.send('hi')
        client.return_value.chat_postMessage.assert_called_once_with(channel='U1', text='hi')


if __name__ == '__main__':
    unittest.main()
