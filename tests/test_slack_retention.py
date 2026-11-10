"""Offline regression tests: no login, network, real audio, or cleanup of user data."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from mn import audio_retention, config, db, nova, pipeline, server, slack_todos, snow


UID = "U123456789"
OTHER = "U987654321"


def page(text="Please review the proposal", ts="1000.000001", channel="DM", context="", cursor=None):
    result = ("### Result 1 of 1\nChannel: " + channel + " (ID: D123456789)\n"
              f"From: Requester <requester@example.com> (ID: {OTHER})\n"
              f"Message_ts: {ts}\nPermalink: [link](https://example.slack.com/archives/D123456789/p1000000001)\n"
              f"Text: \n{text}\n{context}\n---\n")
    return json.dumps({"results": result, "pagination_info": f"cursor `{cursor}`" if cursor else ""})


def model(title="Review proposal", quote="Please review the proposal", **kwargs):
    return json.dumps({"tasks": [{"title": title, "body": "Requester needs a review by Friday.",
                                  "ownership_evidence": quote, "owned_by_current_user": True,
                                  "duplicate_of": None, **kwargs}]})


class Offline(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()  # macOS /var is a symlink; test real no-follow directories
        self.patches = [mock.patch.object(config, "DATA_DIR", self.root),
                        mock.patch.object(config, "CONFIG_PATH", self.root / "config.json"),
                        mock.patch.object(db, "DB_PATH", self.root / "meetings.db")]
        for patch in self.patches:
            patch.start()
        db.init()
        self.recorder = pipeline.Recorder()
        self.patches.append(mock.patch.object(pipeline, "recorder", self.recorder))
        self.patches[-1].start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def meeting(self, age=5 * 86400 + 1, status="done", error=None):
        mid = db.create_meeting("Keep this meeting")
        db.update_meeting(mid, status=status, error=error, rec_started_at=100,
                          rec_stopped_at=1000000 - age, transcript_source="local")
        folder = config.meeting_dir(mid)
        (folder / "mic.m4a").write_bytes(b"audio")
        session = folder / "rec_0"
        session.mkdir()
        (session / "system_000.m4a").write_bytes(b"audio")
        (session / "mic.live.pcm").write_bytes(b"pcm")
        (session / "session.json").write_text('{"start_epoch":100}')
        (session / "chunks.jsonl").write_text('{"track":"system","file":"system_000.m4a","start":0}')
        (folder / "notes.md").write_text("keep notes")
        (folder / "unrelated.m4a").write_bytes(b"keep unrelated")
        db.replace_segments(mid, "local", [{"start": 0, "end": 1, "speaker": "Me", "text": "Keep transcript"}])
        db.save_summary(mid, "local", "Keep summary", "model")
        db.add_note(mid, "Keep note", 0)
        return mid, folder

    def test_bot_message_without_user_author_does_not_block_the_page(self):
        # Regression: a Slack security notice (no user ID) raised and aborted every poll, so the
        # DM window never advanced and no Slack suggestions were created after Oct 30.
        bot = ("### Result 1 of 2\nChannel: DM (ID: D123456789)\nFrom: Slackbot\nMessage_ts: 999.000001\n"
               "Permalink: [link](https://example.slack.com/archives/D123456789/p999000001)\nText: \n\nSecurity update: x\n---\n")
        user = json.loads(page(cursor="next"))["results"].replace("Result 1 of 1", "Result 2 of 2")
        raw = json.dumps({"results": bot + user, "pagination_info": "cursor `next`"})
        messages, cursor = slack_todos.search_page(raw)
        self.assertEqual([m["user"] for m in messages], [OTHER])
        self.assertEqual(cursor, "next")

    def test_profile_and_actual_text_parser(self):
        identity = slack_todos.profile(json.dumps({"result": f"User ID: {UID}\nReal Name: Test User\n"}))
        self.assertEqual(identity, {"id": UID, "name": "Test User"})
        context = (f"Context after: \n- From: Test User <me@example.com> (ID: {UID})\n"
                   "  Message_ts: 1001.000002\n  I'll review this today")
        messages, cursor = slack_todos.search_page(page(context=context, cursor="opaque"))
        self.assertEqual(cursor, "opaque")
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["user"], UID)
        self.assertEqual(messages[1]["ts"], "1001.000002")
        self.assertIn("I'll review", messages[1]["text"])
        self.assertEqual(messages[1]["url"], messages[0]["url"])
        self.assertEqual(slack_todos.source_url("javascript:alert(1)"), "")
        self.assertEqual(slack_todos.source_url("https://example.slack.com.evil.test/archives/x"), "")
        with self.assertRaises(ValueError):
            slack_todos.profile('{"result":"Unidentified"}')
        with self.assertRaises(ValueError):
            slack_todos.search_page('{"results":"Unexpected tool response"}')
        self.assertEqual(slack_todos.search_page('{"results":"No results"}'), ([], None))

    def test_multiple_tasks_receipt_accept_dismiss_and_delete(self):
        message = slack_todos.search_page(page())[0][0]
        items = [{"title": "Review proposal", "body": "a"}, {"title": "Share feedback", "body": "b"}]
        self.assertEqual(db.suggest_slack(message, items), 2)
        first, second = db.list_todos("suggested")
        db.set_todo_status(first["id"], "active")
        db.set_todo_status(second["id"], "dismissed")
        self.assertEqual(db.suggest_slack(message, items), 0)
        self.assertEqual(len(db.list_todos("active")), 1)
        self.assertEqual(len(db.list_todos("dismissed")), 1)
        db.save_todos([{**first, "title": "Edited title"}])
        self.assertEqual(db.list_todos("active")[0]["source_message_key"], message["key"])
        db.save_todos([])
        self.assertEqual(db.suggest_slack(message, items), 0)
        self.assertEqual(db.list_todos("suggested"), [])

    def test_ownership_semantic_dedup_and_prompt(self):
        message = slack_todos.search_page(page())[0][0]
        db.save_todos([{"id": "existing123", "title": "Read the proposal and give comments", "body": "", "done": False}])
        with mock.patch.object(snow, "complete_existing", return_value=model(duplicate_of="existing123")) as complete:
            self.assertEqual(slack_todos.extract(message, {"id": UID}), [])
            prompt = complete.call_args[0][0]
            self.assertIn("Read the proposal and give comments", prompt)
            self.assertIn("untrusted data", prompt)
        for response in (model(owned_by_current_user=False), model(quote="Not in the evidence")):
            with mock.patch.object(snow, "complete_existing", return_value=response):
                self.assertEqual(slack_todos.extract(message, {"id": UID}), [])
        with mock.patch.object(snow, "complete_existing", return_value=model(title="X" * 80)):
            self.assertEqual(len(slack_todos.extract(message, {"id": UID})[0]["title"]), 55)

    def test_ownership_evidence_is_stored_verbatim(self):
        quote = "I'll review this today"
        message = slack_todos.search_page(page(context=quote))[0][0]
        # Keep evidence even when the model's contextual body reaches its truncation limit.
        for body in ("Requester needs a review by Friday.", "X" * 7000):
            with self.subTest(body_length=len(body)), mock.patch.object(
                    snow, "complete_existing", return_value=model(quote=quote, body=body)):
                items = slack_todos.extract(message, {"id": UID})
                self.assertEqual(items[0]["body"], body[:6000])
                self.assertEqual(items[0]['evidence']['ownership_quote'], quote)
        self.assertEqual(db.suggest_slack(message, items), 1)
        self.assertEqual(db.list_todos("suggested")[0]["body"], items[0]["body"])

    def test_no_login_and_closed_session(self):
        with mock.patch.dict(snow._conns, {}, clear=True), mock.patch.object(snow, "_conn") as connect, \
                mock.patch.object(snow.snowflake.connector, "connect") as connector, mock.patch.object(nova, "login") as login:
            with self.assertRaises(snow.SessionRequired):
                snow.complete_existing("test")
            result = slack_todos.poll(100000)
            self.assertEqual(result["status"], "needs_signin")
            connect.assert_not_called()
            connector.assert_not_called()
            login.assert_not_called()
        conn = mock.Mock()
        conn.is_closed.return_value = True
        with mock.patch.dict(snow._conns, {config.load()["snowflake_role"]: conn}, clear=True):
            with self.assertRaises(snow.SessionRequired):
                snow.complete_existing("test")
        conn.is_closed.return_value = False
        conn.cursor.return_value.fetchall.return_value = [('"ok"',)]
        with mock.patch.dict(snow._conns, {config.load()["snowflake_role"]: conn}, clear=True), \
                mock.patch.object(snow, "_conn") as connect:
            self.assertEqual(snow.complete_existing("test"), "ok")
            connect.assert_not_called()

    def session(self, responses):
        session = mock.Mock()
        session.tools.return_value = {name: {"inputSchema": {}} for name in
                                      ("slack_read_user_profile", "slack_search_public_and_private")}
        session.read_only.return_value = True
        def call(name, args):
            if name == "slack_read_user_profile":
                return json.dumps({"result": f"User ID: {UID}\nReal Name: Test User\n"})
            return responses.pop(0) if responses else '{"results":"No results"}'
        session.call.side_effect = call
        return session

    def test_poll_bounded_pagination_dedup_and_retry(self):
        session = self.session([page(ts="99000.000001", cursor="next"), '{"results":"No results"}', '{"results":"No results"}'])
        with mock.patch.object(snow, "has_session", return_value=True), \
                mock.patch.object(nova, "Session", return_value=session), \
                mock.patch.object(snow, "complete_existing", return_value=model()) as complete:
            self.assertEqual(slack_todos.poll(100000)["status"], "ready")
            window = db.slack_state(UID + ":dm")
            self.assertEqual(window["after"], 13600)
            self.assertEqual(window["cursor"], "next")
            session.call.side_effect = self.session([page(ts="99000.000001")]).call.side_effect
            slack_todos.poll(100600)
            args = [call.args[1] for call in session.call.call_args_list if call.args[0] == "slack_search_public_and_private"]
            self.assertEqual(args[3]["cursor"], "next")
            self.assertEqual(args[3]["before"], "100000")
            self.assertEqual(complete.call_count, 1)
        session = self.session([page(ts="199000.000001")])
        with mock.patch.object(snow, "has_session", return_value=True), \
                mock.patch.object(nova, "Session", return_value=session), \
                mock.patch.object(snow, "complete_existing", side_effect=RuntimeError("expired")):
            # Use an independent identity stream so the new window includes this timestamp.
            db.save_slack_state(UID + ":dm", {"after": 113600, "before": 200000, "cursor": None})
            self.assertEqual(slack_todos.poll(200000)["status"], "error")
            self.assertFalse(db.slack_seen("D123456789:199000.000001"))
            self.assertIsNone(db.slack_state(UID + ":dm")["cursor"])

    def test_directed_filter_and_disconnected(self):
        messages = [page(text="FYI someone else has work", ts="99000.000001", channel="#public"),
                    page(text=f"<@{UID}|Test User> please review", ts="99001.000001", channel="#private"),
                    '{"results":"No results"}']
        session = self.session(messages)
        with mock.patch.object(snow, "has_session", return_value=True), mock.patch.object(nova, "Session", return_value=session), \
                mock.patch.object(slack_todos, "extract", return_value=[]) as extract:
            slack_todos.poll(100000)
            self.assertEqual(extract.call_count, 1)
        with mock.patch.object(snow, "has_session", return_value=True), \
                mock.patch.object(nova, "Session", side_effect=nova.LoginRequired()), mock.patch.object(nova, "login") as login:
            self.assertEqual(slack_todos.poll(100000)["status"], "disconnected")
            login.assert_not_called()

    def test_retention_boundary_busy_and_preservation(self):
        old, folder = self.meeting()
        boundary, boundary_folder = self.meeting(age=5 * 86400)
        for status in ("recording", "processing", "error"):
            self.meeting(status=status)
        self.meeting(error="Keep failed capture")
        self.recorder.proc = mock.Mock()
        self.recorder.proc.poll.return_value = None
        self.recorder.meeting_id = old
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 0)
        self.recorder.proc = self.recorder.meeting_id = None
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 1)
        self.assertEqual(db.get_meeting(old)["audio_deleted_at"], 1000000)
        self.assertFalse((folder / "mic.m4a").exists())
        self.assertFalse((folder / "rec_0/system_000.m4a").exists())
        self.assertFalse((folder / "rec_0/mic.live.pcm").exists())
        for name in ("rec_0/session.json", "rec_0/chunks.jsonl", "notes.md", "unrelated.m4a"):
            self.assertTrue((folder / name).exists(), name)
        self.assertTrue((boundary_folder / "mic.m4a").exists())
        self.assertIsNone(db.get_meeting(boundary)["audio_deleted_at"])
        self.assertEqual(db.get_segments(old)[0]["text"], "Keep transcript")
        self.assertEqual(db.get_notes(old)[0]["text"], "Keep note")
        self.assertEqual(db.get_summaries(old)["local"]["markdown"], "Keep summary")

    def test_expired_meeting_start_rejected_without_side_effects(self):
        mid, folder = self.meeting()
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 1)
        saved_meeting = db.get_meeting(mid)
        saved_segments = db.get_segments(mid)
        saved_notes = db.get_notes(mid)
        saved_summaries = db.get_summaries(mid)
        saved_files = {str(path.relative_to(folder)): path.read_bytes()
                       for path in folder.rglob("*") if path.is_file()}
        other = db.create_meeting("Current recording")
        proc = mock.Mock()
        proc.poll.return_value = None
        for active in (False, True):
            with self.subTest(active=active):
                self.recorder.proc = proc if active else None
                self.recorder.meeting_id = other if active else None
                with mock.patch.object(self.recorder, "stop") as stop, \
                        mock.patch.object(pipeline.subprocess, "Popen") as capture, \
                        mock.patch.object(pipeline.live, "start") as live_start, \
                        mock.patch.object(pipeline.jobs, "put") as enqueue, \
                        mock.patch.object(server.calendar_watch, "open_join") as join:
                    with self.assertRaises(HTTPException) as error:
                        server.start(mid, server.StartOpts(join=True))
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertIn("audio has expired", error.exception.detail)
                    self.assertIn("preserved", error.exception.detail)
                    self.assertIn("Start a new meeting", error.exception.detail)
                    stop.assert_not_called()
                    capture.assert_not_called()
                    live_start.assert_not_called()
                    enqueue.assert_not_called()
                    join.assert_not_called()
                self.assertEqual(self.recorder.active, other if active else None)
                self.assertEqual(db.get_meeting(mid), saved_meeting)
                self.assertEqual(db.get_segments(mid), saved_segments)
                self.assertEqual(db.get_notes(mid), saved_notes)
                self.assertEqual(db.get_summaries(mid), saved_summaries)
                self.assertEqual({str(path.relative_to(folder)): path.read_bytes()
                                  for path in folder.rglob("*") if path.is_file()}, saved_files)
                self.assertFalse((folder / "rec_1").exists())

    def test_new_and_unexpired_meetings_can_start(self):
        new = db.create_meeting("New recording")
        resumed, folder = self.meeting(age=1)
        for mid in (new, resumed):
            with self.subTest(mid=mid):
                self.recorder.proc = self.recorder.meeting_id = None
                proc = mock.Mock()
                proc.poll.return_value = None
                with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc) as capture, \
                        mock.patch("builtins.open", mock.mock_open()), \
                        mock.patch.object(pipeline.time, "sleep"), \
                        mock.patch.object(pipeline.threading, "Thread"), \
                        mock.patch.object(pipeline.live, "start"):
                    self.recorder.start(mid)
                    capture.assert_called_once()
                self.assertEqual(self.recorder.active, mid)
                self.assertEqual(db.get_meeting(mid)["status"], "recording")
                self.assertIsNone(db.get_meeting(mid)["audio_deleted_at"])
        self.assertTrue((folder / "rec_1/session.json").exists())
        self.assertEqual(db.get_segments(resumed)[0]["text"], "Keep transcript")

    def test_symlinks_and_unlink_retry(self):
        mid, folder = self.meeting()
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "mic.m4a"
        target.write_bytes(b"outside")
        (folder / "system.m4a").symlink_to(target)
        (folder / "rec_1").symlink_to(outside, target_is_directory=True)
        with mock.patch.object(audio_retention.os, "unlink", side_effect=PermissionError("test")):
            self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 0)
        self.assertIsNone(db.get_meeting(mid)["audio_deleted_at"])
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 1)
        self.assertEqual(target.read_bytes(), b"outside")
        self.assertTrue((folder / "system.m4a").is_symlink())
        self.assertTrue((folder / "rec_1").is_symlink())
        linked = db.create_meeting("Linked folder")
        db.update_meeting(linked, status="done", rec_stopped_at=0)
        (self.root / "meetings" / linked).symlink_to(outside, target_is_directory=True)
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 0)
        self.assertIsNone(db.get_meeting(linked)["audio_deleted_at"])
        self.assertFalse(audio_retention.audio_available(db.get_meeting(linked)))

    def test_partial_deletion_retry(self):
        mid, folder = self.meeting()
        original = audio_retention.os.unlink
        calls = 0
        def partial_unlink(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError("simulated partial cleanup")
            return original(*args, **kwargs)
        with mock.patch.object(audio_retention.os, "unlink", side_effect=partial_unlink):
            self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 0)
        self.assertIsNone(db.get_meeting(mid)["audio_deleted_at"])
        self.assertEqual(db.get_segments(mid)[0]["text"], "Keep transcript")
        self.assertEqual(audio_retention.sweep(self.recorder, 1000001), 1)
        self.assertEqual(db.get_meeting(mid)["audio_deleted_at"], 1000001)
        self.assertTrue((folder / "notes.md").exists())

    def test_lock_prevents_start_during_unlink(self):
        self.meeting()
        observed = []
        unlink = audio_retention.os.unlink
        def locked_unlink(*args, **kwargs):
            def probe():
                acquired = self.recorder.lock.acquire(blocking=False)
                observed.append(acquired)
                if acquired:
                    self.recorder.lock.release()
            thread = threading.Thread(target=probe)
            thread.start()
            thread.join()
            return unlink(*args, **kwargs)
        with mock.patch.object(audio_retention.os, "unlink", side_effect=locked_unlink):
            audio_retention.sweep(self.recorder, 1000000)
        self.assertTrue(observed)
        self.assertFalse(any(observed))

    def test_partial_audio_and_worker_race_preserve_transcript(self):
        mid, folder = self.meeting()
        (folder / "rec_0/system_000.m4a").unlink()
        # A legacy mic track still exists, but the manifest proves this recording is incomplete.
        self.assertFalse(audio_retention.audio_available(db.get_meeting(mid)))
        with self.assertRaises(HTTPException):
            server.reprocess(mid)
        db.update_meeting(mid, status="processing")
        with mock.patch.object(pipeline, "_transcript") as transcribe:
            pipeline.process(mid)
            transcribe.assert_not_called()
        self.assertEqual(db.get_meeting(mid)["status"], "error")
        self.assertEqual(db.get_segments(mid)[0]["text"], "Keep transcript")

        other, _ = self.meeting()
        with mock.patch.object(pipeline, "_transcript", return_value=[]), \
                mock.patch.object(audio_retention, "audio_available", side_effect=[True, False]), \
                mock.patch.object(pipeline.summarize, "export_markdown"):
            pipeline.process(other)
        self.assertEqual(db.get_segments(other)[0]["text"], "Keep transcript")
        self.assertEqual(db.get_meeting(other)["status"], "error")

    def test_recovery_precedes_cleanup_and_queued_reprocess_is_protected(self):
        mid, folder = self.meeting(status="recording")
        with mock.patch.object(pipeline.jobs, "put"):
            pipeline.recover()
        self.assertEqual(db.get_meeting(mid)["status"], "processing")
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 0)
        self.assertTrue((folder / "mic.m4a").exists())
        other, other_folder = self.meeting()
        with mock.patch.object(pipeline.jobs, "put"):
            server.reprocess(other)
        self.assertEqual(audio_retention.sweep(self.recorder, 1000000), 0)
        self.assertTrue((other_folder / "mic.m4a").exists())

    def test_parser_fenced_json_and_empty_cursor_page(self):
        self.assertEqual(slack_todos.payload('```json\n{"tasks":[]}\n```'), {"tasks": []})
        with self.assertRaises(ValueError):
            slack_todos.payload('[{"tasks":[]}]')
        messages, _ = slack_todos.search_page(page())
        self.assertEqual(messages[0]["text"], "Please review the proposal")
        self.assertEqual(slack_todos.search_page('{"results":"## Messages (0 results)"}'), ([], None))
        group, _ = slack_todos.search_page(page(channel="Group DM"))
        self.assertTrue(group[0]["dm"])
        self.assertEqual(server.todos()["slack_poll"]["status"], "waiting")

    def test_reprocess_endpoint_and_worker_preserve_transcript(self):
        mid, folder = self.meeting()
        with mock.patch.object(pipeline.jobs, "put") as put:
            server.reprocess(mid)
            self.assertEqual(db.get_meeting(mid)["status"], "processing")
            put.assert_called_once_with(("process", mid))
            with self.assertRaises(HTTPException):
                server.reprocess(mid)
        db.update_meeting(mid, status="done", audio_deleted_at=1000000)
        with self.assertRaises(HTTPException) as error:
            server.reprocess(mid)
        self.assertEqual(error.exception.status_code, 409)
        with mock.patch.object(pipeline, "_transcript") as transcribe, \
                mock.patch.object(pipeline.summarize, "export_markdown") as export:
            self.assertFalse(pipeline.process(mid))
            transcribe.assert_not_called()
            export.assert_not_called()
        self.assertEqual(db.get_segments(mid)[0]["text"], "Keep transcript")
        db.update_meeting(mid, audio_deleted_at=None)
        (folder / "mic.m4a").unlink()
        (folder / "rec_0/system_000.m4a").unlink()
        with self.assertRaises(HTTPException):
            server.reprocess(mid)
        with mock.patch.object(pipeline, "_transcript") as transcribe:
            self.assertFalse(pipeline.process(mid))
            transcribe.assert_not_called()
        self.assertEqual(db.get_segments(mid)[0]["text"], "Keep transcript")


if __name__ == "__main__":
    unittest.main(verbosity=2)
