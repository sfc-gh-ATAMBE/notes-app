"""URL capture: navigation helpers, job lifecycle, unread flag, API and CLI. Offline only."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from mn import cli, config, db, pipeline, url_capture

HOST = {"host": f"127.0.0.1:{config.load()['port']}"}

# Shape of the Expedition agenda: each card lists its Watch button BEFORE its speakers, so
# "the button after the speaker list" belongs to the next card (the bug a positional click hit).
AGENDA_HTML = """
<div class="card"><h3>Close Faster, Audit Smarter</h3><button>Watch Recording</button><a>Chanin N.</a></div>
<div class="card"><h3>The AI Blueprint for Finance Teams</h3><p>keynote</p>
  <div class="actions"><button>Watch Recording</button></div><a>Gordon Lee</a><a>Brian Robins</a></div>
<div class="card"><h3>Finance Agents in Practice</h3><button>Watch Recording</button><a>Brad Floering</a></div>
"""


class HelperTest(unittest.TestCase):
    def test_choose_media_prefers_master_playlist_and_ignores_ui_sounds(self):
        urls = ["https://events.example.com/sounds/nice_ping.mp3",
                "https://cdn.example.com/abc/rendition.m3u8?cdn=f",
                "https://stream.example.com/XYZ.m3u8",
                "https://cdn.example.com/abc/3.ts"]
        self.assertEqual(url_capture.choose_media(urls), "https://stream.example.com/XYZ.m3u8")
        self.assertEqual(url_capture.choose_media(urls[:2]), "https://cdn.example.com/abc/rendition.m3u8?cdn=f")
        self.assertEqual(url_capture.choose_media(["https://x.example.com/v/talk.mp4?sig=1"]), "https://x.example.com/v/talk.mp4?sig=1")
        self.assertIsNone(url_capture.choose_media(urls[:1]))

    def test_navigation_stays_on_the_page_sites(self):
        sites = {url_capture.site("events.snowflake.com"), url_capture.site("www.snowflake.com")}
        self.assertEqual(sites, {"snowflake.com"})
        self.assertTrue(url_capture.allowed("https://events.snowflake.com/session/1", sites))
        self.assertTrue(url_capture.allowed("#top", sites))
        self.assertTrue(url_capture.allowed("", sites))
        self.assertFalse(url_capture.allowed("https://www.linkedin.com/company/1", sites))

    def test_guided_reply_parsing_is_bounded(self):
        self.assertEqual(url_capture.parse_action('ok {"action":"click","index":2}', 3)["index"], 2)
        self.assertIsNone(url_capture.parse_action('{"action":"click","index":3}', 3))
        self.assertIsNone(url_capture.parse_action('{"action":"navigate","url":"x"}', 3))
        self.assertEqual(url_capture.parse_action('{"action":"fail","why":"none"}', 3)["action"], "fail")
        self.assertIsNone(url_capture.parse_action("no json here", 3))

    def test_redact_hides_signed_url_secrets(self):
        out = url_capture.redact("https://c.example.com/1.ts?skid=d&signature=SECRET&token=T2")
        self.assertNotIn("SECRET", out)
        self.assertNotIn("T2", out)
        self.assertIn("skid=d", out)


class TargetSelectionTest(unittest.TestCase):
    """Runs the real in-page script in headless Chromium against an offline page."""

    def test_covered_control_falls_back_to_dismiss_then_script_click(self):
        class Loc:
            def __init__(self):
                self.tries, self.scripted = 0, False

            def click(self, timeout=None):
                self.tries += 1
                raise TimeoutError("another element would receive the click")

            def evaluate(self, js):
                self.scripted = True

        b = url_capture.Browser(lambda s: None)
        dismissed = []
        b.dismiss_cookies = lambda: dismissed.append(1)
        loc = Loc()
        b.click(loc)
        self.assertEqual((loc.tries, len(dismissed), loc.scripted), (2, 1, True))

    def test_clicks_the_watch_button_on_the_named_card(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:
                self.skipTest(f"chromium unavailable: {exc}")
            page = browser.new_page()
            page.set_content(AGENDA_HTML)
            page.evaluate("() => document.querySelectorAll('button').forEach((b, i) => b.onclick = () => window.clicked = i)")
            r = page.evaluate(url_capture.FIND_TARGET_JS, ["The AI Blueprint for Finance Teams", url_capture.PLAY_WORDS])
            self.assertTrue(r["found"])
            self.assertEqual(r["control"], "watch recording")
            page.locator("[data-mn-target]").click()
            self.assertEqual(page.evaluate("window.clicked"), 1)
            self.assertFalse(page.evaluate(url_capture.FIND_TARGET_JS, ["Not on this page", url_capture.PLAY_WORDS])["found"])
            browser.close()


class JobTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, "DATA_DIR", self.path), patch.object(db, "DB_PATH", self.path / "fixture.db"),
                        patch.object(url_capture, "_ensure_worker", lambda: None),
                        patch.object(url_capture, "audio_duration", lambda path: 2580.0)]
        for item in self.patches:
            item.start()
        db.init()
        url_capture._jobs.clear()
        while not pipeline.jobs.empty():
            pipeline.jobs.get_nowait()
        while not url_capture._queue.empty():
            url_capture._queue.get_nowait()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_submit_creates_captured_meeting_with_context_note_and_no_passcode(self):
        s = url_capture.submit("https://events.example.com/agenda", target="The Talk", passcode="hunter2",
                               description="Keynote for finance teams")
        m = db.get_meeting(s["meeting_id"])
        self.assertEqual((m["status"], m["captured"], m["unread"], m["title"]), ("capturing", 1, 0, "The Talk"))
        self.assertEqual(m["location"], "https://events.example.com/agenda")
        self.assertIn("Keynote for finance teams", json.dumps(db.get_meeting_document(s["meeting_id"])))
        self.assertNotIn("hunter2", json.dumps(s))
        self.assertNotIn("hunter2", json.dumps(m))
        with self.assertRaises(ValueError):
            url_capture.submit("file:///etc/passwd")

    def test_run_writes_batch_layout_and_queues_processing(self):
        s = url_capture.submit("https://events.example.com/agenda", passcode="pw")
        seen = {}

        def fake_fetch(url, out, target=None, passcode=None, progress=None):
            seen.update(url=url, passcode=passcode)
            progress("Downloading audio")
            out.write_bytes(b"\0" * 20000)
            return "The AI Blueprint for Finance Teams"

        self.assertTrue(url_capture.run(s["job"], fetch=fake_fetch))
        self.assertEqual(seen, {"url": "https://events.example.com/agenda", "passcode": "pw"})
        mid = s["meeting_id"]
        sdir = config.meeting_dir(mid) / "rec_0"
        self.assertEqual(json.loads((sdir / "chunks.jsonl").read_text()), {"track": "system", "file": "system_000.m4a", "start": 0.0})
        self.assertIn("start_epoch", json.loads((sdir / "session.json").read_text()))
        m = db.get_meeting(mid)
        self.assertEqual(m["status"], "processing")
        self.assertEqual(m["title"], "The AI Blueprint for Finance Teams")  # page heading replaces placeholder
        self.assertAlmostEqual(m["rec_stopped_at"] - m["rec_started_at"], 2580.0)
        self.assertEqual(pipeline.jobs.get_nowait(), ("process", mid))
        self.assertIsNone(url_capture._jobs[s["job"]]["_passcode"])
        self.assertEqual(url_capture.status(mid)["meeting_id"], mid)

    def test_capture_failure_is_visible_and_clears_passcode(self):
        s = url_capture.submit("https://events.example.com/agenda", passcode="pw")

        def failing(*a, **k):
            raise url_capture.CaptureError("No playable recording appeared on the page")

        self.assertFalse(url_capture.run(s["job"], fetch=failing))
        m = db.get_meeting(s["meeting_id"])
        self.assertEqual(m["status"], "error")
        self.assertIn("No playable recording", m["error"])
        self.assertEqual(url_capture.status(s["job"])["state"], "error")
        self.assertIsNone(url_capture._jobs[s["job"]]["_passcode"])
        self.assertTrue(pipeline.jobs.empty())

    def test_restart_turns_interrupted_capture_into_error(self):
        s = url_capture.submit("https://events.example.com/agenda")
        url_capture.recover()
        self.assertIn("interrupted", db.get_meeting(s["meeting_id"])["error"])

    def test_processing_marks_only_captured_meetings_unread(self):
        captured = url_capture.submit("https://events.example.com/agenda", title="Captured")["meeting_id"]
        normal = db.create_meeting("Normal", 100)
        for mid in (captured, normal):
            db.update_meeting(mid, status="processing", rec_started_at=100)
        seg = [{"start": 0, "end": 1, "speaker": "Others", "text": "hello"}]
        with patch.object(pipeline, "_transcript", return_value=seg), \
                patch.object(pipeline.summarize, "summarize"), patch.object(pipeline.summarize, "export_markdown"), \
                patch.object(pipeline, "try_zoom"), patch.object(pipeline.overview, "meeting_finished"), \
                patch.object(pipeline.audio_retention, "audio_available", return_value=True):
            for mid in (captured, normal):
                pipeline.process(mid)
        self.assertEqual((db.get_meeting(captured)["status"], db.get_meeting(captured)["unread"]), ("done", 1))
        self.assertEqual(db.get_meeting(normal)["unread"], 0)

    def test_api_submit_status_and_mark_read(self):
        from mn import server
        client = TestClient(server.app)
        r = client.post("/api/capture-url", json={"url": "https://events.example.com/a", "target": "Talk", "passcode": "pw"}, headers=HOST)
        self.assertEqual(r.status_code, 200, r.text)
        job, mid = r.json()["job"], r.json()["meeting_id"]
        self.assertEqual(client.get(f"/api/capture/{job}", headers=HOST).json()["meeting_id"], mid)
        self.assertEqual(client.get("/api/capture/nope", headers=HOST).status_code, 404)
        self.assertEqual(len(client.get("/api/capture", headers=HOST).json()["jobs"]), 1)
        self.assertEqual(client.post("/api/capture-url", json={"url": "ftp://example.com/x"}, headers=HOST).status_code, 422)
        foreign = client.post("/api/capture-url", json={"url": "https://e.example.com/a"}, headers={**HOST, "origin": "https://evil.example"})
        self.assertEqual(foreign.status_code, 403)
        db.update_meeting(mid, unread=1, status="done")
        self.assertEqual(client.post(f"/api/meetings/{mid}/read", headers=HOST).status_code, 200)
        self.assertEqual(db.get_meeting(mid)["unread"], 0)
        self.assertEqual(client.post("/api/meetings/missing/read", headers=HOST).status_code, 404)

    def test_reprocess_refused_while_capturing(self):
        from mn import server
        mid = url_capture.submit("https://events.example.com/a")["meeting_id"]
        r = TestClient(server.app).post(f"/api/meetings/{mid}/reprocess", headers=HOST)
        self.assertEqual(r.status_code, 409)


class CliTest(unittest.TestCase):
    def test_capture_url_posts_to_service_and_waits(self):
        calls = []
        states = iter([{"job": "j1", "meeting_id": "m1", "state": "capturing", "meeting_progress": "Downloading audio"},
                       {"job": "j1", "meeting_id": "m1", "state": "done", "title": "Talk"}])

        def fake_api(method, path, body=None):
            calls.append((method, path, body))
            return {"job": "j1", "meeting_id": "m1", "state": "queued"} if method == "POST" else next(states)

        with patch.object(cli, "_api", fake_api), patch.object(cli.time, "sleep"), patch("builtins.print"):
            cli.main(["capture-url", "https://e.example.com/a", "--target", "Talk", "--passcode", "pw", "--wait"])
        self.assertEqual(calls[0], ("POST", "/api/capture-url", {"url": "https://e.example.com/a", "target": "Talk",
                                                                  "passcode": "pw", "description": None, "title": None}))
        self.assertEqual([c[1] for c in calls[1:]], ["/api/capture/j1", "/api/capture/j1"])

    def test_capture_failure_exits_nonzero(self):
        with patch.object(cli, "_api", lambda m, p, b=None: {"job": "j", "meeting_id": "m", "state": "error", "error": "No playable recording"}), \
                patch("builtins.print"):
            with self.assertRaises(SystemExit) as e:
                cli.main(["capture-url", "https://e.example.com/a"])
        self.assertIn("No playable recording", str(e.exception))


if __name__ == "__main__":
    unittest.main()
