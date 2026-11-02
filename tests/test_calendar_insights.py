"""Offline calendar insights: temporary DB/snapshot, no login or notification process."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from mn import calendar_insights as insights, calendar_nova, calendar_sync, calendar_watch, config, db, pipeline, server


class CalendarInsights(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [mock.patch.object(config, "DATA_DIR", self.root),
                        mock.patch.object(db, "DB_PATH", self.root / "meetings.db"),
                        mock.patch.object(calendar_sync, "SNAPSHOT", self.root / "calendar.json")]
        for patch in self.patches:
            patch.start()
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        db.init()
        self.now = self.ts("2026-10-28T08:00:00-07:00")

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()
        self.temp.cleanup()

    @staticmethod
    def ts(value):
        return datetime.fromisoformat(value).timestamp()

    def event(self, name="a", start=9, end=10, **fields):
        return {"uid": name, "title": name, "start_ts": self.now + (start - 8) * 3600,
                "end_ts": self.now + (end - 8) * 3600, "my_response": "accepted", **fields}

    def compute(self, *events):
        return insights.compute(events, self.now)

    def snapshot(self, events=None, stamp=None):
        calendar_sync.SNAPSHOT.write_text(json.dumps({"fetched_at": self.now if stamp is None else stamp,
                                                     "source": "nova", "insight_events": events or [], "events": events or []}))

    def test_overlap_and_touching_boundaries(self):
        self.assertEqual(len(self.compute(self.event(), self.event("b", 9.5, 11))["conflicts"]), 1)
        self.assertFalse(self.compute(self.event(), self.event("b", 10, 11))["conflicts"])

    def test_excluded_events(self):
        for fields in ({"status": "cancelled"}, {"my_response": "declined"},
                       {"transparency": "transparent"}, {"transparency": "free"},
                       {"all_day": True}, {"event_type": "workingLocation"},
                       {"event_type": "outOfOffice"}, {"event_type": "focusTime"}):
            with self.subTest(fields=fields):
                self.assertFalse(self.compute(self.event(), self.event("b", **fields))["conflicts"])

    def test_tentative_unanswered_and_unknown_are_potential(self):
        for response in ("tentative", "needsAction", ""):
            other = self.event("b", my_response=response, people=[{"email": "someone"}])
            self.assertEqual(self.compute(self.event(), other)["conflicts"][0]["kind"], "potential")

    def test_own_event_conventions(self):
        for fields in ({"people": []}, {"organizer_self": True, "people": [{"email": "someone"}]}):
            other = self.event("b", my_response="", **fields)
            self.assertEqual(self.compute(self.event(), other)["conflicts"][0]["kind"], "definite")

    def test_multiway_and_duplicate_events(self):
        events = [self.event(name) for name in "abc"]
        self.assertEqual(len(self.compute(*events, events[0])["conflicts"]), 3)

    def test_midnight_and_day_clipping(self):
        result = self.compute(self.event("a", -1, 1), self.event("b", 0, 2), self.event("tomorrow", 25, 26))
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual(datetime.fromtimestamp(result["conflicts"][0]["start_ts"]).hour, 0)

    def test_dst_boundaries(self):
        for date, hours in (("2026-03-08", 23), ("2026-11-01", 25)):
            now = datetime.fromisoformat(date + "T12:00:00").replace(tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()
            day, lo, hi = insights.day_bounds(now)
            self.assertEqual(day, date)
            self.assertEqual((hi - lo) / 3600, hours)
        first = self.event(start=0, end=1)
        second = self.event("b", start=0, end=1)
        first.update(start_ts=self.ts("2026-11-01T01:15:00-07:00"), end_ts=self.ts("2026-11-01T01:45:00-07:00"))
        second.update(start_ts=self.ts("2026-11-01T01:15:00-08:00"), end_ts=self.ts("2026-11-01T01:45:00-08:00"))
        self.assertFalse(insights.compute([first, second], self.ts("2026-11-01T08:00:00-08:00"))["conflicts"])

    def test_office_evidence_not_video_or_weekday(self):
        result = self.compute(self.event(physical_location="Snowflake San Mateo office"),
                              self.event("b", physical_location="https://zoom.us/j/123"),
                              self.event("c", people=[{"resource": True, "name": "Unrelated room"}]))
        self.assertEqual(len(result["notices"]), 1)
        self.assertEqual(result["notices"][0]["kind"], "Office")
        self.assertIn("Event location", result["notices"][0]["evidence"][0])

    def test_virtual_only_location_labels_do_not_emit_in_person_notices(self):
        for location in ("Zoom", "Google Meet", "Microsoft Teams", "Virtual", "Online",
                         "  zOoM  ", " google   meet ", " MICROSOFT TEAMS "):
            with self.subTest(location=location):
                result = self.compute(self.event(physical_location=location))
                self.assertFalse(result["notices"])
        result = self.compute(self.event(physical_location="Virtual"), self.event("b"))
        self.assertEqual(len(result["conflicts"]), 1)

    def test_hybrid_locations_preserve_physical_and_office_evidence(self):
        for location in ("Snowflake San Mateo office", "Snowflake office / Zoom",
                         "Snowflake office https://zoom.us/j/123"):
            with self.subTest(location=location):
                notice = self.compute(self.event(physical_location=location,
                                                 location="https://zoom.us/j/123"))["notices"][0]
                self.assertEqual(notice["kind"], "Office")
                self.assertEqual(notice["evidence"], ["Event location: " + location])
        room = {"resource": True, "name": "Snowflake office room 123", "response": "accepted"}
        notice = self.compute(self.event(physical_location="Zoom", people=[room]))["notices"][0]
        self.assertEqual(notice["kind"], "Office")
        self.assertEqual(notice["evidence"], ["Room resource: " + room["name"]])
        notice = self.compute(self.event(physical_location="Cafe 42", location="https://zoom.us/j/123"))["notices"][0]
        self.assertEqual(notice["kind"], "In-person location")

    def test_room_evidence_and_declined_room(self):
        person = {"resource": True, "name": "Snowflake office room 123", "response": "accepted"}
        self.assertEqual(self.compute(self.event(people=[person]))["notices"][0]["kind"], "Office")
        self.assertFalse(self.compute(self.event(people=[dict(person, response="declined")]))["notices"])

    def test_transparent_all_day_working_location(self):
        event = self.event(event_type="workingLocation", all_day=True, transparency="transparent",
                           working_location={"type": "officeLocation", "office": {"label": "San Mateo"}})
        result = self.compute(event, self.event("b"))
        self.assertFalse(result["conflicts"])
        notice = result["notices"][0]
        self.assertIn("San Mateo", notice["evidence"][0])
        self.assertTrue(notice["source"]["all_day"])

    def test_home_custom_ooo_and_generic_travel(self):
        for working in ({"type": "homeOffice"}, {"type": "customLocation", "custom": "Cafe"}):
            notice = self.compute(self.event(event_type="workingLocation", working_location=working))["notices"][0]
            self.assertEqual(notice["kind"], "Working location")
        result = self.compute(self.event("Flight to Seattle"), self.event("Lunch", physical_location="Cafe 42"),
                              self.event("Vacation", event_type="outOfOffice"))
        self.assertEqual([n["kind"] for n in result["notices"]], ["Travel / scheduling", "In-person location", "Out of office"])
        self.assertFalse(self.compute(self.event("Weekly sync"))["notices"])

    def test_conversion_preserves_physical_location_and_prep(self):
        raw = calendar_nova._convert({"id": "a", "summary": "Office sync", "location": "Snowflake office",
                    "description": "<p>agenda https://zoom.us/j/123</p>",
                    "start": {"dateTime": "2026-10-28T09:00:00-07:00"},
                    "end": {"dateTime": "2026-10-28T10:00:00-07:00"}, "organizer": {"self": True}})
        event = calendar_sync.normalize({"ok": True, "events": [raw]})[0]
        self.assertEqual(event["location"], "https://zoom.us/j/123")
        self.assertEqual(event["physical_location"], "Snowflake office")
        self.assertIn("agenda", event["agenda"])
        self.assertTrue(event["organizer_self"])

    def test_normalize_all_day_only_in_insight_snapshot(self):
        raw = calendar_nova._convert({"id": "a", "start": {"date": "2026-10-28"},
                    "end": {"date": "2026-10-29"}, "eventType": "workingLocation",
                    "workingLocationProperties": {"type": "officeLocation", "officeLocation": {"label": "Office"}}})
        payload = {"ok": True, "events": [raw], "source": "nova"}
        calendar_sync.import_snapshot(payload, stamp=self.now)
        self.assertFalse(calendar_sync.load())
        self.assertEqual(insights.current(now=self.now)["notices"][0]["kind"], "Office")

    def test_invalid_or_missing_duration_never_conflicts(self):
        raw = {"id": "a", "start": "2026-10-28T09:00:00-07:00"}
        event = calendar_sync.normalize({"ok": True, "events": [raw]})[0]
        self.assertFalse(self.compute(event, self.event("b"))["conflicts"])
        self.assertFalse(self.compute(self.event(end=8), self.event("b"))["conflicts"])

    def test_nonpositive_intervals_never_emit_conflicts_or_notices(self):
        for end in (9, 8):
            for fields in ({"physical_location": "Snowflake office"},
                           {"physical_location": "Cafe 42"},
                           {"event_type": "workingLocation", "all_day": True,
                            "working_location": {"type": "officeLocation"}},
                           {"event_type": "outOfOffice"}):
                with self.subTest(end=end, fields=fields):
                    result = self.compute(self.event("Flight", end=end, **fields), self.event("b"))
                    self.assertFalse(result["conflicts"])
                    self.assertFalse(result["notices"])
        for end in (None, "2026-10-28T09:00:00-07:00", "2026-10-28T08:00:00-07:00"):
            raw = {"id": "a", "title": "Flight", "start": "2026-10-28T09:00:00-07:00",
                   "physical_location": "Snowflake office"}
            if end is not None:
                raw["end"] = end
            with self.subTest(normalized_end=end):
                event = calendar_sync.normalize({"ok": True, "events": [raw]})[0]
                self.assertGreater(event["end_ts"], event["start_ts"])
                result = self.compute(event, self.event("b"))
                self.assertFalse(result["conflicts"])
                self.assertFalse(result["notices"])

    def test_daily_dedup_restart_late_conflict_and_banner_update(self):
        self.snapshot([])
        with mock.patch.object(pipeline, "notify") as notify:
            insights.current(notify=True, now=self.now)
            notify.assert_not_called()
            self.snapshot([self.event(), self.event("b")])
            insights.current(notify=True, now=self.now)
            db.init()  # equivalent durable-state reopen on restart
            insights.current(notify=True, now=self.now + 1)
            self.snapshot([self.event(), self.event("b"), self.event("c")])
            result = insights.current(notify=True, now=self.now + 2)
            self.assertEqual(len(result["conflicts"]), 3)
            self.assertEqual(notify.call_count, 1)

    def test_schedule_before_eight_wake_catchup_evening_and_next_day(self):
        events = [self.event(), self.event("b")]
        with mock.patch.object(pipeline, "notify") as notify:
            self.snapshot(events, self.now - 60)
            insights.current(notify=True, now=self.now - 60)
            notify.assert_not_called()
            self.snapshot(events, self.now + 4 * 3600)
            insights.current(notify=True, now=self.now + 4 * 3600)
            self.assertEqual(notify.call_count, 1)
            tomorrow = self.now + 24 * 3600
            self.snapshot([self.event("c", 33, 34), self.event("d", 33, 34)], tomorrow)
            insights.current(notify=True, now=tomorrow)
            self.assertEqual(notify.call_count, 2)
        with mock.patch.object(pipeline, "notify") as notify:
            insights._save("notified:2026-10-28", {})
            self.snapshot(events, self.now + 12 * 3600)
            insights.current(notify=True, now=self.now + 12 * 3600)
            notify.assert_not_called()

    def test_stale_failed_and_future_fetch_never_notify(self):
        for stamp in (self.now - 901, self.now + 1):
            self.snapshot([self.event(), self.event("b")], stamp)
            with mock.patch.object(pipeline, "notify") as notify:
                self.assertEqual(insights.current(notify=True, now=self.now)["status"], "stale")
                notify.assert_not_called()
        self.snapshot([self.event(), self.event("b")])
        insights.failed(now=self.now + 1)
        with mock.patch.object(pipeline, "notify") as notify:
            self.assertEqual(insights.current(notify=True, now=self.now + 2)["status"], "stale")
            notify.assert_not_called()

    def test_unavailable_keeps_last_computed_and_get_never_notifies(self):
        self.snapshot([self.event(), self.event("b")])
        with mock.patch.object(pipeline, "notify") as notify, mock.patch.object(insights.time, "time", return_value=self.now):
            self.assertEqual(server.calendar_insight_status()["status"], "ready")
            calendar_sync.SNAPSHOT.write_text("invalid")
            result = server.calendar_insight_status()
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(len(result["conflicts"]), 1)
            notify.assert_not_called()

    def test_failed_pull_and_partial_pagination(self):
        with mock.patch.object(calendar_nova, "fetch_raw", side_effect=RuntimeError("offline")), \
                mock.patch.object(insights, "failed") as failed:
            with self.assertRaises(RuntimeError):
                calendar_nova.pull()
            failed.assert_called_once()
        session = mock.Mock()
        session.call_json.return_value = {"events": [], "nextPageToken": "more"}
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(self.now, tz)

        with mock.patch.object(calendar_nova.nova, "Session", return_value=session), \
                mock.patch.object(calendar_nova, "datetime", FixedDateTime):
            with self.assertRaises(ValueError):
                calendar_nova.fetch_raw()
            self.assertEqual(session.call_json.call_count, 10)
            self.assertEqual(session.call_json.call_args_list[0].args[1]["timeMin"],
                             "2026-10-28T00:00:00-07:00")

    def test_successful_pull_runs_check_and_reminders_skip_location(self):
        with mock.patch.object(calendar_nova, "fetch_raw", return_value={"ok": True, "source": "nova", "events": []}), \
                mock.patch.object(insights, "current") as current:
            calendar_nova.pull()
            current.assert_called_once_with(notify=True)
        self.assertFalse(calendar_watch._accepted(self.event(event_type="workingLocation")))
        self.assertFalse(calendar_watch._accepted(self.event(transparency="transparent")))

    def test_malformed_fetch_and_cancelled_tombstones(self):
        session = mock.Mock()
        with mock.patch.object(calendar_nova.nova, "Session", return_value=session):
            for page in ({}, {"error": "offline"}, {"items": ["bad"]}, {"items": [{"summary": "missing id"}]}):
                session.call_json.return_value = page
                with self.subTest(page=page), self.assertRaises(ValueError):
                    calendar_nova.fetch_raw()
            session.call_json.return_value = {"items": [{"id": "gone", "status": "cancelled"}]}
            self.assertEqual(calendar_nova.fetch_raw()["events"], [])

    def test_legacy_attendee_without_response_is_not_definite(self):
        other = self.event("b", my_response="", attendees="Someone")
        self.assertEqual(self.compute(self.event(), other)["conflicts"][0]["kind"], "potential")

    def test_notification_uses_safe_argument_vector(self):
        with mock.patch.object(pipeline.subprocess, "Popen") as process:
            pipeline.notify('" & do shell script "bad', '$(bad)')
            self.assertEqual(process.call_args.args[0][-2:], ['" & do shell script "bad', '$(bad)'])
            self.assertNotIn("shell", process.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
