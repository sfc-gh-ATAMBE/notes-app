"""CoCo desktop chats are indexed (text without reminders, tool-output links) and refresh on change."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mn import coco_chats, config, db, search_index


def write_chat(base, sid, title, turns, tool_url=None):
    (base / 'global').mkdir(parents=True, exist_ok=True)
    (base / 'global' / f'{sid}.json').write_text(json.dumps({
        'title': title, 'session_id': sid, 'lastMessageDate': str(int(time.time() * 1000)), 'isEmpty': 'False'}))
    lines = [json.dumps({'role': role, 'content': [{'type': 'text', 'text': text}]}) for role, text in turns]
    if tool_url:
        lines.append(json.dumps({'role': 'user', 'content': [{'type': 'tool_result', 'tool_result': {
            'name': 'bash', 'content': f'Deployed: {tool_url}\nlogin https://snowbiz.okta.com/x?SAMLRequest=abc'}}]}))
    (base / 'global' / f'{sid}.history.jsonl').write_text('\n'.join(lines) + '\n')


class CocoChatsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.conv = self.path / 'conversations'
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 't.sqlite'),
                        patch.object(coco_chats, 'root', lambda: self.conv),
                        patch.object(search_index, '_query_vector', lambda q, embed=None: None)]
        for item in self.patches:
            item.start()
        db.init()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_transcript_strips_reminders_and_keeps_tool_links(self):
        write_chat(self.conv, 's1', 'UHC demo', [
            ('user', '<system-reminder>secret rules</system-reminder>Build the UHC demo'),
            ('assistant', 'Done.')], tool_url='https://abc-spcs.example.snowflake.app')
        text, urls = coco_chats.transcript(self.conv / 'global' / 's1.history.jsonl')
        self.assertIn('User: Build the UHC demo', text)
        self.assertNotIn('secret rules', text)
        self.assertEqual(urls, ['https://abc-spcs.example.snowflake.app'])  # okta/SAML link dropped

    def test_indexed_searchable_and_refreshed_when_chat_grows(self):
        write_chat(self.conv, 's1', 'SDP Configurator Demo Setup', [('user', 'Build a demo for United Healthcare')],
                   tool_url='https://uhc-demo.example.snowflake.app')
        search_index.sync(force=True)
        hit = search_index.query('United Healthcare demo')['results'][0]
        self.assertEqual((hit['scope'], hit['title']), ('coco', 'SDP Configurator Demo Setup'))
        self.assertIn('https://uhc-demo.example.snowflake.app', search_index.evidence('United Healthcare demo'))
        self.assertEqual(search_index.sync(force=True), 0)  # unchanged chat: no rework
        time.sleep(0.01)
        write_chat(self.conv, 's1', 'SDP Configurator Demo Setup',
                   [('user', 'Build a demo for United Healthcare'), ('assistant', 'Shared the zebra link')])
        os.utime(self.conv / 'global' / 's1.history.jsonl')
        self.assertEqual(search_index.sync(force=True), 1)
        self.assertEqual(search_index.query('zebra')['results'][0]['title'], 'SDP Configurator Demo Setup')

    def test_empty_sessions_skipped(self):
        write_chat(self.conv, 's2', 'blank', [])
        meta = self.conv / 'global' / 's2.json'
        meta.write_text(json.dumps({**json.loads(meta.read_text()), 'isEmpty': 'True'}))
        self.assertEqual(list(coco_chats.sessions()), [])


if __name__ == '__main__':
    unittest.main()
