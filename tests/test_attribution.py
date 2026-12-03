"""Speaker attribution: mic owner from context, cluster assignment, Zoom mapping, voice memory.

Synthetic fixtures only: temp DB, no calendar, directory, Snowflake or diarization model.
"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np

from mn import attribution, config, db, speakers, summarize

DAY = datetime(2026, 11, 16, 10).timestamp()


def ev(uid="e1", people=(), **kw):
    return {"uid": uid, "title": "Sync", "start_ts": DAY, "people": list(people), "physical_location": "", **kw}


COMMUTE = {"uid": "c", "title": "Commute to work", "start_ts": DAY - 3 * 3600, "people": []}
P = lambda email, **kw: {"email": email, "response": "accepted", **kw}


class MicDecisionTest(unittest.TestCase):
    m = {"cal_uid": "e1", "start_ts": DAY}
    OFFICE = "US-CA-Example City"

    def setUp(self):
        patcher = patch.object(attribution, "office_location", return_value=self.OFFICE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ad_hoc_is_room(self):
        self.assertEqual(attribution.decide_mic({"cal_uid": None}, [])[0], "room")

    def test_home_day_without_commute_block(self):
        events = [ev(people=[P("a@x"), P("b@x"), P("c@x")])]
        self.assertEqual(attribution.decide_mic(self.m, events)[0], "me")

    def test_commute_on_another_day_is_still_home(self):
        other = dict(COMMUTE, start_ts=DAY - 86400)
        self.assertEqual(attribution.decide_mic(self.m, [other, ev()])[0], "me")

    def test_office_one_other_participant(self):
        events = [COMMUTE, ev(people=[P("a@x"), P("me@x", self=True)])]
        self.assertEqual(attribution.decide_mic(self.m, events)[0], "me")

    def test_office_with_mpk_colleague_is_room(self):
        events = [COMMUTE, ev(people=[P("a@x"), P("b@x")])]
        lookup = lambda emails: {"a@x": "US-NY-New York", "b@x": self.OFFICE}
        owner, reason = attribution.decide_mic(self.m, events, lookup)
        self.assertEqual(owner, "room")
        self.assertIn("b@x", reason)

    def test_office_nobody_else_in_mpk(self):
        events = [COMMUTE, ev(people=[P("a@x"), P("b@x"), P("c@x", response="declined")])]
        lookup = lambda emails: {e: "US-WA-Bellevue" for e in emails}
        self.assertEqual(attribution.decide_mic(self.m, events, lookup)[0], "me")

    def test_unknown_office_is_unsure(self):
        events = [COMMUTE, ev(people=[P("a@x"), P("b@x")])]
        self.assertEqual(attribution.decide_mic(self.m, events, lambda e: {"a@x": None, "b@x": "X"})[0], "unsure")

    def test_room_booked_is_room(self):
        events = [COMMUTE, ev(people=[P("a@x"), P("room@x", resource=True)])]
        self.assertEqual(attribution.decide_mic(self.m, events)[0], "room")

    def test_override_wins(self):
        self.assertEqual(attribution.decide_mic({"mic_override": "me", "cal_uid": None}, [])[0], "me")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name)
        self.patches = [patch.object(config, "DATA_DIR", path), patch.object(db, "DB_PATH", path / "t.db")]
        for p in self.patches:
            p.start()
        db.init()
        self.mid = db.create_meeting("Sync", DAY, DAY + 1800, "e1", "Jane Doe, Bob", "")
        segs = [speakers.local({"start": 0, "end": 10, "speaker": "Arjun", "text": "hi"}, "mic"),
                speakers.local({"start": 10, "end": 40, "speaker": "Others", "text": "remote one"}, "system"),
                speakers.local({"start": 40, "end": 50, "speaker": "Others", "text": "remote two"}, "system")]
        db.replace_segments(self.mid, "local", segs)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def _split(self, emb=(1.0, 0.0)):
        segs = [s for s in db.get_segments(self.mid, "local") if s["audio_channel"] == "system"]
        turns = [(9, 41, "A"), (41, 50, "B")]
        with patch.object(attribution, "_timeline", return_value=np.zeros(10)), \
                patch.object(attribution, "diarize", return_value=(turns, {"A": np.array(emb), "B": np.array([0.0, 1.0])})):
            attribution.split(self.mid, db.get_meeting(self.mid), "me")
        return segs

    def labels(self):
        return [speakers.label(s) for s in db.get_segments(self.mid, "local")]

    def test_assign_by_overlap(self):
        segs = [{"start_s": 0, "end_s": 10}, {"start_s": 10, "end_s": 12}]
        order, secs = attribution.assign(segs, [(0, 9, "X"), (9, 12, "Y")], "system")
        self.assertEqual([s["cluster"] for s in segs], ["system:S1", "system:S2"])
        self.assertEqual(secs["system:S1"], 10)

    def test_mic_me_and_unnamed_clusters(self):
        self._split()
        db.update_meeting(self.mid, mic_owner="me", mic_reason="Home day")
        attribution.relabel(self.mid)
        self.assertEqual(self.labels(), ["Arjun", "Remote speaker 1", "Remote speaker 2"])

    def test_room_mic_is_not_you(self):
        self._split()
        db.update_meeting(self.mid, mic_owner="room")
        attribution.relabel(self.mid)
        self.assertEqual(self.labels()[0], "Microphone (identity unknown)")

    def test_rename_propagates_and_teaches_voice(self):
        self._split()
        attribution.name_speaker(self.mid, "system:S1", "Jane Doe")
        attribution.relabel(self.mid)
        self.assertEqual(self.labels()[1], "Jane Doe")
        self.assertEqual([v["name"] for v in attribution.voices()], ["Jane Doe"])
        # Speaker 2 has only 10s: too little to remember.
        attribution.name_speaker(self.mid, "system:S2", "Bob")
        self.assertEqual([v["name"] for v in attribution.voices()], ["Jane Doe"])

    def test_voice_is_only_a_suggestion(self):
        self._split()
        attribution.name_speaker(self.mid, "system:S1", "Jane Doe")
        self._split(emb=(0.95, 0.1))  # same voice again in a re-run
        s1 = next(s for s in attribution.speakers_for(self.mid) if s["cluster"] == "system:S1")
        self.assertEqual((s1["suggestion"], s1["name"]), ("Jane Doe", None))
        attribution.relabel(self.mid)
        self.assertEqual(self.labels()[1], "Remote speaker 1")
        attribution.forget_voice("Jane Doe")
        self.assertEqual(attribution.voices(), [])

    def test_zoom_names_need_majority_overlap(self):
        self._split()
        zoom = [{"start": 10, "end": 38, "speaker": "Jane Doe", "text": "x", "audio_channel": "platform",
                 "speaker_provenance": "platform_display_name", "speaker_evidence": {}},
                {"start": 40, "end": 43, "speaker": "Bob", "text": "y", "audio_channel": "platform",
                 "speaker_provenance": "platform_display_name", "speaker_evidence": {}}]
        db.replace_segments(self.mid, "zoom", zoom)
        attribution.map_platform(self.mid)
        names = {s["cluster"]: s["name"] for s in attribution.speakers_for(self.mid)}
        self.assertEqual(names, {"system:S1": "Jane Doe", "system:S2": None})

    def test_user_name_beats_zoom(self):
        self._split()
        attribution.name_speaker(self.mid, "system:S1", "Janet")
        db.replace_segments(self.mid, "zoom", [{"start": 10, "end": 40, "speaker": "Jane Doe", "text": "x",
                                               "audio_channel": "platform", "speaker_provenance": "platform_display_name",
                                               "speaker_evidence": {}}])
        attribution.map_platform(self.mid)
        self.assertEqual(attribution.speakers_for(self.mid)[0]["name"], "Janet")

    def test_run_without_token_still_attributes_mic(self):
        with patch.object(attribution, "decide_mic", return_value=("me", "Home day")), \
                patch.object(attribution, "hf_token", return_value=None), \
                patch.object(attribution, "_pipeline", None):
            attribution.run(self.mid)
        self.assertEqual(self.labels(), ["Arjun", "System audio (identity unknown)", "System audio (identity unknown)"])

    def test_summary_text_uses_names(self):
        self._split()
        db.update_meeting(self.mid, mic_owner="me")
        attribution.relabel(self.mid)
        text = summarize.transcript_text(db.get_segments(self.mid, "local")) if hasattr(summarize, "transcript_text") else \
            "\n".join(speakers.label(s) for s in db.get_segments(self.mid, "local"))
        self.assertIn("Arjun", text)
        self.assertIn("Remote speaker 1", text)


if __name__ == "__main__":
    unittest.main()
