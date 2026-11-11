"""Google Slides master-copy decks: read, guarded writes, journal; connector is faked."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mn import chat_agent, config, db, gslides, richdoc, workspace

DECK = 'A' * 30


def element(object_id, text, y):
    return {'objectId': object_id, 'type': 'shape', 'text': text, 'transform': {'translateY': y, 'translateX': 0}}


class FakeSession:
    def __init__(self):
        self.slides = [{'objectId': 'p1', 'elements': [element('p1t', 'Old title', 10), element('p1b', 'one\ntwo', 100)]}]
        self.writes, self.fail = [], None

    def tools(self):
        return {name: {'annotations': {'readOnlyHint': False}} for name in gslides.WRITE_TOOLS}

    def call(self, name, args):
        assert name == 'get_presentation'
        return json.dumps({'presentationId': DECK, 'title': 'Deck', 'slides': self.slides})

    def rpc(self, method, params, timeout=60):
        if self.fail:
            raise self.fail
        self.writes.append(params)
        if params['name'] == 'create_presentation':
            return {'content': [{'type': 'text', 'text': json.dumps({'presentationId': DECK})}]}
        for request in params['arguments']['requests']:
            if 'deleteObject' in request:
                self.slides = [s for s in self.slides if s['objectId'] != request['deleteObject']['objectId']]
            if 'createSlide' in request:
                self.slides.append({'objectId': request['createSlide']['objectId'], 'elements': []})
        return {'content': []}


class Slides(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.page = workspace.create_page('Q3 review', 'other', richdoc.from_markdown('## Pipeline\n- grew 20%'), presentation=True)
        self.fake = FakeSession()
        self.session = patch.object(gslides, '_session', lambda factory=None: self.fake)
        self.session.start()

    def tearDown(self):
        self.session.stop()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def ops(self):
        with db.connect() as con:
            return [dict(r) for r in con.execute('select kind,state from gslides_ops order by created_at')]

    def test_create_builds_branded_deck_and_links_it(self):
        deck = gslides.create(self.page['id'], [('Q3 review', []), ('Pipeline', ['grew 20%'])])
        self.assertEqual(workspace.read_page(self.page['id'])['slides_id'], DECK)
        requests = self.fake.writes[-1]['arguments']['requests']
        self.assertEqual(sum('createSlide' in r for r in requests), 2)
        self.assertIn({'deleteObject': {'objectId': 'p1'}}, requests)
        colors = json.dumps(requests)
        self.assertIn(json.dumps(gslides._rgb(gslides.BLUE)), colors)
        self.assertEqual([o['state'] for o in self.ops()], ['done', 'done'])
        self.assertEqual(len(deck['slides']), 2)

    def test_edits_in_google_slides_are_seen_and_stale_writes_refused(self):
        gslides.link(self.page['id'], f'https://docs.google.com/presentation/d/{DECK}/edit')
        before = gslides.read(DECK)
        self.assertEqual(before['slides'][0]['title'], 'Old title')
        self.fake.slides[0]['elements'][0]['text'] = 'Edited in Slides'
        self.assertEqual(gslides.read(DECK)['slides'][0]['title'], 'Edited in Slides')
        requests = gslides.operations(before, [{'op': 'set_text', 'slide': 'p1', 'title': 'Agent title'}])
        with self.assertRaises(gslides.Changed):
            gslides.apply_requests(self.page['id'], DECK, requests, before['fingerprint'])
        self.assertEqual(self.fake.writes, [])

    def test_set_text_targets_existing_boxes_and_interrupted_write_is_unknown(self):
        gslides.link(self.page['id'], f'https://docs.google.com/presentation/d/{DECK}/edit')
        deck = gslides.read(DECK)
        requests = gslides.operations(deck, [{'op': 'set_text', 'slide': 'p1', 'body': ['three']}])
        self.assertEqual([next(iter(r)) for r in requests], ['deleteText', 'insertText'])
        self.assertEqual(requests[0]['deleteText']['objectId'], 'p1b')
        self.fake.fail = TimeoutError()
        with self.assertRaises(gslides.Unavailable):
            gslides.apply_requests(self.page['id'], DECK, requests, deck['fingerprint'])
        self.assertEqual(self.ops()[-1]['state'], 'unknown')

    def test_only_allowlisted_requests_and_linked_decks(self):
        with self.assertRaises(ValueError):
            gslides.check_requests([{'createImage': {'url': 'https://evil.example/x.png'}}])
        with self.assertRaises(PermissionError):
            gslides.apply_requests(self.page['id'], 'B' * 30, [{'deleteObject': {'objectId': 'x'}}], 'f')

    def test_agent_reads_live_deck_and_applies_slide_action(self):
        gslides.link(self.page['id'], f'https://docs.google.com/presentation/d/{DECK}/edit')
        deck = gslides.read(DECK)
        assembled = {'deck': {'slides': []}, 'deck_writes': True}
        self.assertIn('Google Slides deck', chat_agent.policy(assembled))
        self.assertIn('do not return a slides action', chat_agent.policy({**assembled, 'deck_writes': False}))
        with patch.object(chat_agent.chat, 'transaction', lambda *a, **k: None):
            text = chat_agent.apply_slides({'action': 'slides', 'summary': 'Added risks',
                                            'operations': [{'op': 'add_slide', 'after': 'p1', 'title': 'Risks', 'body': ['churn']}]},
                                           assembled, deck, self.page['id'], 't')
        self.assertIn('Applied to Google Slides', text)
        self.assertEqual(len(self.fake.slides), 2)


if __name__ == '__main__':
    unittest.main()
