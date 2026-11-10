"""Finished meetings resume only with explicit intent; no recorder is started for real."""
import unittest
from unittest import mock

from fastapi import HTTPException

from mn import server


class ResumeGuard(unittest.TestCase):
    def call(self, status, opts):
        with mock.patch.object(server, "_must", return_value={"status": status, "audio_deleted_at": None}), \
                mock.patch.object(server, "_start", return_value=None) as start:
            try:
                return server.start("m1", opts), start
            except HTTPException as err:
                return err, start

    def test_finished_meeting_requires_resume(self):
        for status in ("done", "error"):
            err, start = self.call(status, server.StartOpts())
            self.assertIsInstance(err, HTTPException)
            self.assertEqual(err.status_code, 409)
            start.assert_not_called()

    def test_resume_starts_finished_meeting(self):
        result, start = self.call("done", server.StartOpts(resume=True))
        self.assertEqual(result, {"ok": True})
        start.assert_called_once_with("m1", False)

    def test_scheduled_meeting_starts_without_resume(self):
        result, start = self.call("scheduled", None)
        self.assertEqual(result, {"ok": True})
        start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
