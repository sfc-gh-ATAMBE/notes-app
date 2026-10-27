"""Offline tests for v2 recorder safeguards, titles, sectioning and chunk discovery.

Run: .venv/bin/python -m tests.test_v2   (uses a temp data dir; no audio, no Snowflake)
"""
import json
import tempfile
import time
from pathlib import Path
from unittest import mock

from mn import config, db

tmp = Path(tempfile.mkdtemp())
config.DATA_DIR = tmp
db.DB_PATH = tmp / "meetings.db"
config.CONFIG_PATH = tmp / "config.json"
db.init()

from mn import pipeline, summarize, transcribe  # noqa: E402


class FakeProc:
    def __init__(self):
        self.alive = True
        self.signals = []

    def poll(self):
        return None if self.alive else 0

    def send_signal(self, s):
        self.signals.append(s)
        self.alive = False

    def wait(self, timeout=None):
        return 0


def fresh_recorder(mid, silent_for, end_ts=None):
    r = pipeline.Recorder()
    r.proc, r.meeting_id = FakeProc(), mid
    r.last_speech = 1000.0
    db.update_meeting(mid, status="recording", end_ts=end_ts)
    return r, 1000.0 + silent_for


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    assert cond, name


with mock.patch.object(pipeline, "notify"), mock.patch.object(pipeline.subprocess, "run") as run, \
        mock.patch.object(pipeline, "call_active", return_value=False), \
        mock.patch.object(pipeline.threading, "Thread") as thread:
    thread.return_value.start = lambda: None
    run.return_value.stdout = "Keep recording"
    cfg = config.load()

    # speech detector thresholds
    check("speech: varying voice-band energy", pipeline.is_speech({"mic": 0.8, "mic_var": 12}, cfg))
    check("no speech: steady fan", not pipeline.is_speech({"mic": 1.0, "mic_var": 0.8, "sys": 1.0, "sys_var": 0.7}, cfg))
    check("no speech: silence", not pipeline.is_speech({"mic": 0.0, "mic_var": 0.3}, cfg))

    mid = db.create_meeting(None, time.time())
    check("placeholder title", db.get_meeting(mid)["title"].startswith("Meeting — ")
          and db.get_meeting(mid)["title_is_placeholder"] == 1)
    check("typed title kept", db.get_meeting(db.create_meeting("Budget sync"))["title_is_placeholder"] == 0)

    r, now = fresh_recorder(mid, 4 * 60)
    check("4 min silence: nothing", r.check_silence(now) is None and r.active == mid)

    r, now = fresh_recorder(mid, 5 * 60 + 1)
    check("5 min silence: prompt", r.check_silence(now) == "prompted" and r.active == mid)
    check("prompt only once per silent stretch", r.check_silence(now + 30) is None)

    r, now = fresh_recorder(mid, 15 * 60 + 1)
    with mock.patch.object(pipeline.jobs, "put") as put:
        check("15 min silence: auto-stop", r.check_silence(now) == "stopped" and r.active is None)
        check("stop queues processing", put.call_args[0][0] == ("process", mid))

    r, now = fresh_recorder(mid, 5 * 60 + 1, end_ts=900.0)
    with mock.patch.object(pipeline.jobs, "put"):
        check("past calendar end + 5 min silence: silent stop", r.check_silence(now) == "stopped_end")
    run.assert_not_called()  # the prompt thread is mocked; no dialogs ran for the stop cases

    r, now = fresh_recorder(mid, 5 * 60 + 1, end_ts=now + 600)
    check("before calendar end: prompt instead", r.check_silence(now) == "prompted")

    # "Keep recording" resets the silence clock
    r, now = fresh_recorder(mid, 6 * 60)
    r._prompt(mid, "t", 6, 540)
    check("keep recording resets timer", time.time() - r.last_speech < 5)

    # capture process died
    r, now = fresh_recorder(mid, 10)
    r.proc.alive = False
    with mock.patch.object(pipeline.jobs, "put") as put:
        check("crashed capture detected", r.check_silence(now) == "crashed" and put.called)

    # switching meetings stops the current one first
    r, _ = fresh_recorder(mid, 10)
    old_proc = r.proc
    mid2 = db.create_meeting("Next meeting")
    with mock.patch.object(pipeline.jobs, "put") as put, \
            mock.patch.object(pipeline.subprocess, "Popen", return_value=FakeProc()) as popen, \
            mock.patch.object(pipeline.time, "sleep"):
        r.start(mid2)
        check("switch: old capture signalled", old_proc.signals)
        check("switch: old meeting queued", put.call_args_list[0][0][0] == ("process", mid))
        check("switch: new meeting recording", r.active == mid2 and db.get_meeting(mid2)["status"] == "recording")
        check("switch: session folder + chunk arg", popen.call_args[0][0][-1] == str(cfg["chunk_seconds"])
              and (config.meeting_dir(mid2) / "rec_0" / "session.json").exists())

# recovery of interrupted recordings
mid3 = db.create_meeting("Crashed one", time.time())
db.update_meeting(mid3, status="recording", rec_started_at=time.time() - 60)
with mock.patch.object(pipeline.jobs, "put") as put:
    pipeline.recover()
    check("recover: requeued", ("process", mid3) in [c[0][0] for c in put.call_args_list])
    check("recover: notice set", db.get_meeting(mid3)["error"].startswith("Audio capture stopped"))

# chunk discovery across sessions + legacy files
d = config.meeting_dir(mid3)
(d / "mic.m4a").write_bytes(b"x")
for n, start in ((0, 100.0), (1, 500.0)):
    s = d / f"rec_{n}"
    s.mkdir(exist_ok=True)
    (s / "session.json").write_text(json.dumps({"start_epoch": start}))
    (s / "chunks.jsonl").write_text("\n".join(json.dumps({"track": t, "idx": i, "file": f"{t}_{i:03d}.m4a", "start": i * 300.0})
                                              for t in ("mic", "system") for i in range(2)))
parts = transcribe.audio_parts(d, rec_started_at=100.0)
offsets = [round(p[2]) for p in parts]
check("chunks ordered with session offsets", offsets == sorted(offsets) and 700 in offsets and offsets[0] == 0)

# long-meeting sectioning
segs = [{"start_s": i * 30.0, "end_s": i * 30.0 + 25, "speaker": "Others", "text": "x"} for i in range(200)]
secs = summarize._sections(segs, 20 * 60)
check("sections of 20 min", len(secs) == 5 and all(s[-1]["start_s"] - s[0]["start_s"] < 1200 for s in secs))

# title generation cleanup
mid4 = db.create_meeting(None)
db.save_summary(mid4, "local", "## Context\nBudget review", "m")
with mock.patch.object(summarize.snow, "complete", return_value='"Q4 Budget Review and Hiring Plan."'):
    summarize.generate_title(mid4)
m4 = db.get_meeting(mid4)
check("generated title cleaned", m4["title"] == "Q4 Budget Review and Hiring Plan" and m4["title_is_placeholder"] == 0)
print("all passed")
