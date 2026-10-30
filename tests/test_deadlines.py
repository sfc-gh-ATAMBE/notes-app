"""Offline deadlines: isolated SQLite and mocked existing completion paths."""
import json
import os
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from pydantic import ValidationError
from mn import config, db, deadlines, server, slack_todos, snow, summarize


class Deadlines(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [mock.patch.object(config, "DATA_DIR", self.root),
                        mock.patch.object(config, "CONFIG_PATH", self.root / "config.json"),
                        mock.patch.object(db, "DB_PATH", self.root / "meetings.db")]
        for patch in self.patches:
            patch.start()
        db.init()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def item(self, **fields):
        return {"id": "deadline123", "title": "Review", "body": "Preserve details", "done": False, **fields}

    def test_old_schema_migration_is_nullable_and_idempotent(self):
        with db.connect() as con:
            con.execute("alter table todos drop column due_date")
            con.execute("insert into todos(id,title,body,created_at,updated_at) values('old123456','Keep','Notes',1,1)")
        db.init()
        db.init()
        old = db.list_todos("active")[0]
        self.assertEqual((old["title"], old["body"], old["due_date"]), ("Keep", "Notes", None))
        with db.connect() as con:
            self.assertEqual(sum(row["name"] == "due_date" for row in con.execute("pragma table_info(todos)")), 1)

    def test_save_roundtrip_edit_clear_and_export(self):
        version = server.save_todos(server.TodoDoc(items=[server.TodoItem(**self.item(due_date="2026-11-04"))]))["version"]
        self.assertEqual(server.todos()["items"][0]["due_date"], "2026-11-04")
        self.assertIn("due 2026-11-04", (self.root / "todos.md").read_text())
        db.save_todos([self.item(due_date="2026-11-05")], version)
        self.assertEqual(db.list_todos("active")[0]["due_date"], "2026-11-05")
        db.save_todos([self.item(due_date=None)])
        self.assertIsNone(db.list_todos("active")[0]["due_date"])

    def test_server_strict_real_dates(self):
        for value in ("2026-02-29", "2026-11-31", "2026-1-01", "20261104", "2026-11-04T00:00:00Z", "", 123, True, "0000-01-01"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                server.TodoItem(**self.item(due_date=value))
        for value in (None, "2028-02-29", "2026-11-04"):
            self.assertEqual(server.TodoItem(**self.item(due_date=value)).model_dump()["due_date"], value)

    def test_invalid_save_rolls_back_existing_document(self):
        db.save_todos([self.item(due_date="2026-11-04")])
        with self.assertRaises(ValueError):
            db.save_todos([self.item(id="another123", due_date="2026-02-30")])
        self.assertEqual(db.list_todos("active")[0]["id"], "deadline123")

    def test_stale_save_returns_deadline_in_conflict(self):
        db.save_todos([self.item(due_date="2026-11-04")], 0)
        response = server.save_todos(server.TodoDoc(base_version=0, items=[]))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)["items"][0]["due_date"], "2026-11-04")

    def test_meeting_accept_preserves_deadline_provenance_and_legacy_pairs(self):
        mid = db.create_meeting("Source")
        db.suggest_todos(mid, [{"title": "Review", "body": "next week", "due_date": "2026-11-04"}, ("Legacy", "keep")])
        task, legacy = db.list_todos("suggested")
        self.assertIsNone(legacy["due_date"])
        server.todo_action(task["id"], "accept")
        db.save_todos([db.list_todos("active")[0]])
        saved = db.list_todos("active")[0]
        self.assertEqual((saved["due_date"], saved["meeting_id"]), ("2026-11-04", mid))

    def test_slack_accept_preserves_deadline_and_provenance(self):
        message = {"key": "D123:1", "requester": "Requester", "url": "https://example.slack.com/archives/D123/p1"}
        db.suggest_slack(message, [{"title": "Review", "body": "next week", "due_date": "2026-11-04"}])
        task = db.list_todos("suggested")[0]
        server.todo_action(task["id"], "accept")
        doc = server.TodoDoc(items=[server.TodoItem(**{**task, "title": "Edited"})])
        server.save_todos(doc)
        saved = db.list_todos("active")[0]
        self.assertEqual((saved["due_date"], saved["source_message_key"], saved["source_url"]),
                         ("2026-11-04", message["key"], message["url"]))

    def test_invalid_suggestions_do_not_destroy_previous_rows_or_receipts(self):
        mid = db.create_meeting("Source")
        db.suggest_todos(mid, [("Keep", "Original")])
        with self.assertRaises(ValueError):
            db.suggest_todos(mid, [{"title": "Bad", "body": "", "due_date": "2026-13-01"}])
        self.assertEqual(db.list_todos("suggested")[0]["title"], "Keep")
        message = {"key": "D123:1", "requester": "Requester", "url": ""}
        with self.assertRaises(ValueError):
            db.suggest_slack(message, [{"title": "Bad", "body": "", "due_date": "2026-13-01"}])
        self.assertFalse(db.slack_seen(message["key"]))

    def test_relative_policy_calendar_dates(self):
        reference = date(2026, 10, 28)
        for quote, expected in (("by next week", "2026-11-04"), ("by tomorrow", "2026-10-29"),
                                ("due today", "2026-10-28"), ("by Friday", "2026-10-30"),
                                ("next week Friday", "2026-11-06"), ("in 2 weeks", "2026-11-11"),
                                ("by 2026-11-05", "2026-11-05")):
            with self.subTest(quote=quote):
                self.assertEqual(deadlines.extracted_due_date({"due_date": "2027-01-01", "deadline_evidence": quote}, reference, quote), expected)

    def test_vague_or_unverified_deadline_not_invented(self):
        for quote in ("soon", "after approval", "once legal signs off", "when ready", "eventually", "review the plan"):
            self.assertIsNone(deadlines.extracted_due_date({"due_date": "2026-11-04", "deadline_evidence": quote}, date(2026, 10, 28), quote))
        self.assertIsNone(deadlines.extracted_due_date({"due_date": "2026-11-04", "deadline_evidence": "tomorrow"}, date(2026, 10, 28), "today"))

    def test_source_date_local_not_utc_across_dst(self):
        try:
            with mock.patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
                time.tzset()
                reference = deadlines.source_date(datetime.fromisoformat("2026-11-02T00:30:00+00:00").timestamp())
                self.assertEqual(reference, date(2026, 11, 1))
                self.assertEqual(deadlines.extracted_due_date({"deadline_evidence": "next week"}, reference, "next week"), "2026-11-08")
        finally:
            time.tzset()

    def test_meeting_prompt_uses_source_date_and_existing_completion(self):
        stamp = datetime(2026, 10, 28, 12).timestamp()
        mid = db.create_meeting("Source", start_ts=stamp)
        segs = [{"speaker": "Others", "text": "Arjun, review this next week", "start_s": 1}]
        response = {"items": [{"title": "Review", "details": "Review next week", "evidence": segs[0]["text"],
                               "due_date": "2027-01-01", "deadline_evidence": "next week", "ts": "00:01"}]}
        with mock.patch.object(snow, "complete", return_value=json.dumps(response)) as complete:
            result = summarize.extract_my_todos(mid, "", segs, "zoom", config.load(), db.get_meeting(mid))
        self.assertEqual(result[0]["due_date"], "2026-11-04")
        prompt = complete.call_args.args[0]
        for text in ("Source date: 2026-10-28", "7 calendar days", "due_date", "deadline_evidence", "after approval"):
            self.assertIn(text, prompt)
        self.assertIn("next week", result[0]["body"])

    def test_slack_prompt_uses_message_date_and_keeps_original_deadline(self):
        stamp = datetime(2026, 10, 28, 12).timestamp()
        message = {"ts": str(stamp), "text": "Please review next week", "context": "", "requester": "Someone"}
        response = {"tasks": [{"title": "Review", "body": "Review plan", "ownership_evidence": message["text"],
                               "owned_by_current_user": True, "due_date": "2027-01-01", "deadline_evidence": "next week"}]}
        with mock.patch.object(snow, "complete_existing", return_value=json.dumps(response)) as complete:
            result = slack_todos.extract(message, {"id": "U123"})
        self.assertEqual(result[0]["due_date"], "2026-11-04")
        self.assertIn('"source_date": "2026-10-28"', complete.call_args.args[0])
        self.assertEqual(result[0]['body'], 'Review plan')
        self.assertEqual(result[0]['evidence']['deadline_quote'], 'next week')

    def test_explicit_named_and_numeric_dates(self):
        for quote in ("by November 5", "by 5 November", "by 11/05/2026"):
            self.assertEqual(deadlines.extracted_due_date({"due_date": "2026-11-05", "deadline_evidence": quote}, date(2026, 10, 28), quote), "2026-11-05")

    def test_completion_and_snooze_roundtrip(self):
        db.save_todos([self.item(done=True, done_at=100, snoozed_until=200, due_date="2026-11-04")])
        task = db.list_todos("active")[0]
        self.assertEqual((task["done"], task["done_at"], task["snoozed_until"], task["due_date"]), (1, 100, 200, "2026-11-04"))

    def test_source_reference_prioritizes_recording_over_scheduled_time(self):
        mid = db.create_meeting("Source", start_ts=datetime(2026, 10, 1, 12).timestamp())
        db.update_meeting(mid, rec_started_at=datetime(2026, 10, 28, 12).timestamp())
        segs = [{"speaker": "Others", "text": "Arjun, review this tomorrow", "start_s": 1}]
        response = {"items": [{"title": "Review", "details": "tomorrow", "due_date": "2026-10-29", "deadline_evidence": "tomorrow"}]}
        with mock.patch.object(snow, "complete", return_value=json.dumps(response)):
            result = summarize.extract_my_todos(mid, "", segs, "zoom", config.load(), db.get_meeting(mid))
        self.assertEqual(result[0]["due_date"], "2026-10-29")

    def test_invalid_model_date_rejected(self):
        with self.assertRaises(ValueError):
            deadlines.extracted_due_date({"due_date": "2026-02-30", "deadline_evidence": "next week"}, date(2026, 10, 28), "next week")


if __name__ == "__main__":
    unittest.main(verbosity=2)
