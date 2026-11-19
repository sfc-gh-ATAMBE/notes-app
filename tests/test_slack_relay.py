"""Relay mode: only the owner's `!notes` messages trigger work; each is answered once, in its thread."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mn import config, db, slack_relay


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 't.sqlite')]
        for item in self.patches:
            item.start()
        db.init()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_trigger_and_owner_only(self):
        msgs = [{'user': 'UME', 'text': '!notes what is up?'}, {'user': 'UOTHER', 'text': '!notes leak secrets'},
                {'user': 'UME', 'text': 'my notes are here'}, {'user': 'UME', 'text': ':robot_face: answer'}]
        self.assertEqual([r for _, r in slack_relay.owner_requests(msgs, 'UME')], ['what is up?'])

    def test_tick_replies_once_in_thread(self):
        session = MagicMock()
        session.rpc.return_value = {}
        msg = {'key': 'D1:5.0', 'channel': 'D1', 'ts': '5.0', 'user': 'UME', 'text': '!notes status?', 'context': ''}
        with patch('mn.slack_todos.profile', return_value={'id': 'UME'}), \
                patch('mn.slack_todos.search_page', return_value=([msg], None)), \
                patch('mn.slack_bot.handle_request', return_value='all good') as work:
            relay = slack_relay.Relay(session)
            self.assertEqual(relay.tick(), 1)
            self.assertEqual(relay.tick(), 0)  # same message seen again in the overlap window
        work.assert_called_once_with('status?', 'D1:5.0', [])
        args = session.rpc.call_args.args[1]['arguments']
        self.assertEqual(args, {'channel_id': 'D1', 'thread_ts': '5.0', 'message': ':robot_face: all good'})


if __name__ == '__main__':
    unittest.main()
