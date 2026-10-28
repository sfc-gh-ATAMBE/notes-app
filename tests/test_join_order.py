"""Offline launch sequencing: temporary SQLite, fake recorder, no browser or capture."""
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
from mn import calendar_watch, config, db, pipeline, server


class JoinOrder(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.events = []
        self.recorder = SimpleNamespace(active=None, lock=threading.RLock())
        self.recorder.start = mock.Mock(side_effect=self.record)
        self.patches = [
            mock.patch.object(config, "DATA_DIR", root),
            mock.patch.object(config, "CONFIG_PATH", root / "config.json"),
            mock.patch.object(db, "DB_PATH", root / "meetings.db"),
            mock.patch.object(pipeline, "recorder", self.recorder),
            mock.patch.object(calendar_watch, "recorder", self.recorder),
            mock.patch.object(calendar_watch, "_pending_joins", {}),
            mock.patch.object(calendar_watch, "open_join", side_effect=lambda url: self.events.append("join") or True),
        ]
        for patch in self.patches:
            patch.start()
        db.init()
        self.url = "https://meet.google.com/abc-defg-hij"
        self.ev = dict(title="Offline test", uid="event-1", start_ts=1000, end_ts=2000,
                       attendees="", location=self.url)

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def record(self, mid):
        self.events.append("record")
        self.recorder.active = mid

    def create(self):
        return server.new_meeting(server.NewMeeting(title="Test", location=self.url, join=True))

    def ready(self, result):
        return server.notes_ready(result["id"], server.NotesReady(join_token=result["join_token"]))

    def popup(self, choice="Join & take notes", opened=True, failure=None):
        def open_notes(url):
            self.events.append("notes-open")
            self.notes_url = url
            if failure:
                raise failure
            return opened
        with mock.patch.object(calendar_watch.subprocess, "run", return_value=SimpleNamespace(stdout=choice)), \
                mock.patch.object(calendar_watch.webbrowser, "open", side_effect=open_notes):
            calendar_watch._prompt(self.ev)

    def test_create_and_start_defer_join_until_ready(self):
        result = self.create()
        self.assertEqual(self.events, ["record"])
        self.assertTrue(self.ready(result)["joined"])
        self.assertEqual(self.events, ["record", "join"])
        result = {"id": result["id"], **server.start(result["id"], server.StartOpts(join=True))}
        self.assertEqual(self.events, ["record", "join", "record"])
        self.ready(result)
        self.assertEqual(self.events[-1], "join")

    def test_popup_opens_notes_then_waits_for_ready(self):
        self.popup()
        self.assertEqual(self.events, ["record", "notes-open"])
        mid, token = self.notes_url.split("/#/m/")[1].split("?join=")
        self.ready({"id": mid, "join_token": token})
        self.assertEqual(self.events, ["record", "notes-open", "join"])

    def test_take_notes_never_reserves_join(self):
        self.popup(choice="Take notes")
        self.assertNotIn("?join=", self.notes_url)
        self.assertEqual(calendar_watch._pending_joins, {})
        mid = db.create_meeting("Plain notes")
        self.assertEqual(server.start(mid), {"ok": True})
        self.assertEqual(server.new_meeting(server.NewMeeting(start_recording=False, join=True)).keys(), {"id"})

    def test_recording_failure_no_join_and_popup_still_opens_error_notes(self):
        self.recorder.start.side_effect = RuntimeError("capture unavailable")
        with self.assertRaises(HTTPException) as raised:
            self.create()
        self.assertEqual(raised.exception.status_code, 409)
        self.popup()
        self.assertEqual(self.events, ["notes-open"])
        self.assertNotIn("?join=", self.notes_url)
        mid = self.notes_url.rsplit("/", 1)[1]
        self.assertEqual(db.get_meeting(mid)["error"], "capture unavailable")
        self.assertFalse(calendar_watch._pending_joins)

    def test_notes_open_failures_cancel_join_without_stopping_recording(self):
        for opened, failure in ((False, None), (True, OSError("browser failed"))):
            with self.subTest(failure=failure), mock.patch.object(calendar_watch.log, "exception"):
                self.popup(opened=opened, failure=failure)
                self.assertFalse(calendar_watch._pending_joins)
                self.assertIsNotNone(self.recorder.active)
                self.assertNotIn("join", self.events)

    def test_wrong_meeting_does_not_consume_token_and_replay_rejected(self):
        result = self.create()
        other = db.create_meeting("Other")
        with self.assertRaises(HTTPException):
            server.notes_ready(other, server.NotesReady(join_token=result["join_token"]))
        self.ready(result)
        with self.assertRaises(HTTPException):
            self.ready(result)
        self.assertEqual(self.events.count("join"), 1)

    def test_expiry_and_recording_switch_or_stop_reject_join(self):
        for active in (None, "another-meeting"):
            result = self.create()
            self.recorder.active = active
            with self.assertRaises(HTTPException):
                self.ready(result)
        result = self.create()
        with mock.patch.object(calendar_watch.time, "monotonic", return_value=float("inf")), \
                self.assertRaises(HTTPException):
            self.ready(result)
        self.assertNotIn("join", self.events)

    def test_new_request_invalidates_previous_token(self):
        result = self.create()
        new = {"id": result["id"], **server.start(result["id"], server.StartOpts(join=True))}
        with self.assertRaises(HTTPException):
            self.ready(result)
        self.ready(new)
        self.assertEqual(self.events.count("join"), 1)

    def test_launch_failure_is_not_retried_and_recording_survives(self):
        result = self.create()
        with mock.patch.object(calendar_watch, "open_join", side_effect=OSError("open failed")), \
                mock.patch.object(server.log, "exception"), self.assertRaises(HTTPException) as raised:
            self.ready(result)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(self.recorder.active, result["id"])
        with self.assertRaises(HTTPException):
            self.ready(result)
        self.assertEqual(db.get_meeting(result["id"])["title"], "Test")

    def test_untrusted_location_cannot_reserve_join(self):
        for url in (None, "https://example.com/call", "https://meet.google.com.evil.test/call"):
            self.assertIsNone(calendar_watch.pending_join("mid", url))
        self.assertFalse(calendar_watch._pending_joins)

    def test_ready_endpoint_preserves_local_host_origin_guards(self):
        result = self.create()
        client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        path = f"/api/meetings/{result['id']}/notes-ready"
        body = {"join_token": result["join_token"]}
        self.assertEqual(client.post(path, json=body, headers={"Origin": "https://evil.test"}).status_code, 403)
        self.assertEqual(client.post(path, json=body, headers={"Host": "evil.test"}).status_code, 403)
        self.assertEqual(client.post(path, json=body).status_code, 200)
        self.assertEqual(client.post(path, json=body).status_code, 409)


class MacLaunch(unittest.TestCase):
    def test_open_waits_for_checked_dispatch_and_reports_failure(self):
        with mock.patch.object(calendar_watch.subprocess, "run") as run:
            self.assertTrue(calendar_watch.open_join("https://meet.google.com/abc-defg-hij"))
            run.assert_called_once_with(["open", "https://meet.google.com/abc-defg-hij"], check=True, timeout=15)
            run.side_effect = subprocess.CalledProcessError(1, "open")
            with self.assertRaises(subprocess.CalledProcessError):
                calendar_watch.open_join("https://meet.google.com/abc-defg-hij")
            run.reset_mock()
            self.assertFalse(calendar_watch.open_join("file:///tmp/untrusted"))
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
