"""Summary edits and metadata cleanup use isolated local storage."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from mn import config, db, workspace
from mn.summary_clean import clean_summary


class SummaryEdits(unittest.TestCase):
    def test_budget_cleanup(self):
        for suffix in ('<budget:token_budget>123</budget:token_budget>', '<budget:token_budget>'):
            self.assertEqual(clean_summary('Meeting facts\n' + suffix), 'Meeting facts')
        self.assertEqual(clean_summary('Budget: $500'), 'Budget: $500')

    def test_revisioned_edit_preserves_notes(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, 'DATA_DIR', Path(directory)), patch.object(db, 'DB_PATH', Path(directory) / 'test.db'):
            db.init(); db.init()
            mid = db.create_meeting('Finished meeting')
            db.update_meeting(mid, status='done')
            db.add_note(mid, 'Original note', 15)
            db.save_summary(mid, 'local', 'Old\n<budget:token_budget>', 'model')
            self.assertEqual(db.get_summaries(mid)['local']['markdown'], 'Old')
            result = workspace.update_summary(mid, 'local', 0, '## Updated\nFacts')
            self.assertEqual(result['revision'], 1)
            with self.assertRaises(workspace.Conflict):
                workspace.update_summary(mid, 'local', 0, 'Stale overwrite')
            self.assertEqual(db.get_notes(mid)[0]['text'], 'Original note')
            db.save_summary(mid, 'local', 'Regenerated', 'model')
            self.assertEqual(db.get_summaries(mid)['local']['revision'], 2)


if __name__ == '__main__':
    unittest.main()
