"""Presentation flag on Documents and the slide drafting policy."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mn import chat_agent, config, db, richdoc, workspace


class Presentation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_presentation_is_a_document_and_toggles(self):
        page = workspace.create_page('Q3 deck', 'other', richdoc.EMPTY, presentation=True)
        self.assertTrue(page['presentation'] and page['deliverable'])
        page = workspace.update_page(page['id'], page['revision'], {'presentation': False})
        self.assertFalse(page['presentation'])
        with self.assertRaises(ValueError):
            workspace.update_page(page['id'], page['revision'], {'presentation': 'yes'})

    def test_slide_policy_only_when_drafting_a_presentation(self):
        base = {'source_id': 's', 'editing': {'allowed': True}}
        self.assertIn('presentation', chat_agent.policy({**base, 'format': 'presentation'}))
        self.assertNotIn('landscape slide', chat_agent.policy(base))
        self.assertNotIn('landscape slide', chat_agent.policy({'source_id': 's', 'format': 'presentation'}))


if __name__ == '__main__':
    unittest.main()
