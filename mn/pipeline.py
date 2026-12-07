"""Recording control (with silence/auto-stop safeguards) and the post-meeting pipeline."""
import json
import logging
import re
import queue
import signal
import subprocess
import threading
import time

from . import attribution, audio_retention, config, db, live, llm, overview, slack_todos, snow, summarize, transcribe

log = logging.getLogger("mn")
CAPTURE_BIN = config.PROJECT_DIR / "bin" / "mn-capture"

PROMPT_SCRIPT = """
on run argv
  try
    set r to display dialog ("No one seems to have spoken for " & item 2 of argv & " minutes in:" & return & return & item 1 of argv & return & return & "Recording stops automatically after " & item 3 of argv & " minutes of silence.") ¬
      with title "Meeting Notes" buttons {"Keep recording", "Stop recording"} default button "Stop recording" giving up after (item 4 of argv as integer)
    if gave up of r then return "timeout"
    return button returned of r
  on error
    return "timeout"
  end try
end run
"""
NOTIFY_SCRIPT = 'on run argv\n display notification (item 2 of argv) with title "Meeting Notes" subtitle (item 1 of argv)\nend run'


def notify(title, message):
    subprocess.Popen(["osascript", "-e", NOTIFY_SCRIPT, title, message],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def is_speech(sample, cfg):
    """One per-second sample from mn-capture -> did either track contain obvious speech?"""
    return any(sample.get(t, 0) >= cfg["speech_active_min"] and sample.get(f"{t}_var", 0) >= cfg["speech_var_db_min"]
               for t in ("mic", "sys"))


class Recorder:
    """Runs mn-capture for one meeting at a time and watches its speech activity.

    Silence rules (silence = no obvious speech on either track):
      - silence >= silence_prompt_min and past the calendar end -> stop without asking
      - silence >= silence_prompt_min -> ask once per silent stretch whether to stop
      - silence >= silence_stop_min -> stop
    Starting a different meeting stops (and queues processing for) the current one.
    """

    def __init__(self):
        self.proc = None
        self.meeting_id = None
        self.lock = threading.RLock()
        self.last_speech = 0.0
        self.prompted_for = None  # last_speech value we already prompted about
        self.speech_recent = False
        self.call_seen = False         # a Zoom/Meet call was detected during this recording
        self.call_gone_since = None    # when that call was last seen to have ended

    def start(self, mid):
        with self.lock:
            m = db.get_meeting(mid)
            if m["audio_deleted_at"] is not None:
                raise RuntimeError("This meeting's audio has expired; recording cannot be resumed. "
                                   "Transcript, notes and summaries are preserved. Start a new meeting to record.")
            current = self.active
            if current == mid:
                return
            if m["status"] in ("processing", "capturing"):
                raise RuntimeError("This meeting is still processing.")
            if current:
                log.info("switching recording %s -> %s", current, mid)
                self.stop(reason="Switched to a new meeting")
            d = config.meeting_dir(mid)
            sess = 0
            while (d / f"rec_{sess}").exists():
                sess += 1
            sdir = d / f"rec_{sess}"
            sdir.mkdir(mode=0o700)
            now = time.time()
            (sdir / "session.json").write_text(json.dumps({"start_epoch": now}))
            cfg = config.load()
            proc = subprocess.Popen([str(CAPTURE_BIN), str(sdir), str(cfg["chunk_seconds"])],
                                    stdout=subprocess.PIPE, stderr=open(d / "capture.log", "ab"), text=True, bufsize=1)
            time.sleep(1.5)
            if proc.poll() is not None:
                err = (d / "capture.log").read_text()[-500:]
                raise RuntimeError("capture failed (grant Screen & System Audio Recording and Microphone "
                                   f"permission to this app in System Settings): {err}")
            self.proc, self.meeting_id = proc, mid
            self.last_speech, self.prompted_for = now, None
            self.call_seen, self.call_gone_since = False, None
            m = db.get_meeting(mid)
            rec_start = m["rec_started_at"] or now
            db.update_meeting(mid, status="recording", error=None, progress=None, rec_started_at=rec_start)
            threading.Thread(target=self._read_meter, args=(proc,), daemon=True).start()
            if cfg.get("live_transcription", True):
                live.start(mid, sdir, now - rec_start)

    def _read_meter(self, proc):
        cfg = config.load()
        for line in proc.stdout:
            try:
                sample = json.loads(line)
            except ValueError:
                continue
            speech = is_speech(sample, cfg)
            with self.lock:
                if self.proc is proc:
                    self.speech_recent = speech
                    if speech:
                        self.last_speech = time.time()

    def stop(self, reason=None):
        with self.lock:
            if not self.proc:
                return None
            mid, proc = self.meeting_id, self.proc
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
            self.proc = self.meeting_id = None
        live.stop(mid)
        db.update_meeting(mid, status="processing", rec_stopped_at=time.time(), progress="Queued")
        jobs.put(("process", mid))
        if reason:
            notify(db.get_meeting(mid)["title"], f"Recording stopped: {reason}")
        log.info("stopped %s (%s)", mid, reason or "user")
        return mid

    def _prompt(self, mid, title, silent_min, wait_s):
        cfg = config.load()
        r = subprocess.run(["osascript", "-e", PROMPT_SCRIPT, title, str(silent_min),
                            str(cfg["silence_stop_min"]), str(max(30, wait_s))], capture_output=True, text=True)
        choice = r.stdout.strip()
        if choice == "Stop recording" and self.active == mid:
            self.stop()
        elif choice == "Keep recording":
            with self.lock:
                if self.meeting_id == mid:
                    self.last_speech = time.time()

    def check_silence(self, now=None):
        """Apply the silence rules once; called every few seconds by the monitor thread."""
        cfg = config.load()
        now = now or time.time()
        with self.lock:
            if self.proc and self.proc.poll() is not None:  # capture crashed: keep what we have
                dead_mid = self.meeting_id
                self.proc = self.meeting_id = None
            else:
                dead_mid = None
        if dead_mid:
            live.stop(dead_mid)
            db.update_meeting(dead_mid, status="processing", rec_stopped_at=now, progress="Queued",
                              error="Audio capture stopped unexpectedly; processed what was recorded.")
            jobs.put(("process", dead_mid))
            notify(db.get_meeting(dead_mid)["title"], "Recording stopped unexpectedly")
            return "crashed"
        with self.lock:
            mid = self.active
            if not mid:
                return None
            silent = now - self.last_speech
            already_prompted = self.prompted_for == self.last_speech
        m = db.get_meeting(mid)
        if cfg.get("stop_when_call_ends", True):
            on_call = call_active()
            if on_call:
                self.call_seen, self.call_gone_since = True, None
            elif self.call_seen:
                self.call_gone_since = self.call_gone_since or now
                if now - self.call_gone_since >= CALL_END_GRACE_S:
                    self.stop(reason="the call ended")
                    notify(m["title"], "Call ended, so recording stopped")
                    return "stopped_call"
        prompt_s, stop_s = cfg["silence_prompt_min"] * 60, cfg["silence_stop_min"] * 60
        if silent >= stop_s:
            self.stop(reason=f"no speech for {cfg['silence_stop_min']} minutes")
            return "stopped"
        if silent >= prompt_s and m["end_ts"] and now >= m["end_ts"]:
            self.stop(reason="meeting ended and no one is speaking")
            return "stopped_end"
        if silent >= prompt_s and not already_prompted:
            with self.lock:
                self.prompted_for = self.last_speech
            threading.Thread(target=self._prompt, daemon=True,
                             args=(mid, m["title"], int(silent // 60), int(stop_s - silent))).start()
            return "prompted"
        return None

    def monitor(self):
        while True:
            try:
                self.check_silence()
            except Exception:
                log.exception("silence check failed")
            time.sleep(5)

    def shutdown(self):
        """Server is exiting: finalize the audio files; recover() processes them on next start."""
        with self.lock:
            proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()

    def status(self):
        with self.lock:
            mid = self.active
            return {"meeting_id": mid, "silent_s": round(time.time() - self.last_speech) if mid else None,
                    "speaking": self.speech_recent if mid else None}

    @property
    def active(self):
        with self.lock:
            return self.meeting_id if self.proc and self.proc.poll() is None else None


# ------------------------------------------------------------------------------------- call detection
# Recording stops when a call that was seen during the recording goes away for this long (covers
# brief reconnects and switching from Meet to Zoom). In-person recordings never see a call, so they
# only use the silence rules.
CALL_END_GRACE_S = 45
_MEET_RX = re.compile(r"https://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}")
_BROWSERS = ("Google Chrome", "Arc", "Brave Browser", "Microsoft Edge")


def _running(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


def call_active():
    """True while a Zoom meeting (its CptHost process) or a Google Meet meeting tab is open."""
    if _running("CptHost"):
        return True
    for app in _BROWSERS:
        if not _running(f"{app}.app/Contents/MacOS"):
            continue  # don't launch a browser by asking it for tabs
        try:
            out = subprocess.run(["osascript", "-e", f'tell application "{app}" to get URL of tabs of windows'],
                                 capture_output=True, text=True, timeout=5).stdout
        except subprocess.TimeoutExpired:
            continue
        if _MEET_RX.search(out):
            return True
    return False


recorder = Recorder()
jobs: "queue.Queue[tuple[str, str]]" = queue.Queue()


def process(mid):
    cfg = config.load()
    with recorder.lock:
        m = db.get_meeting(mid)
        if not m or recorder.active == mid or m["status"] == "recording":
            return False
        if not audio_retention.audio_available(m):
            log.info("Skipping transcription: recording audio unavailable for %s", mid)
            if m["status"] == "processing":
                db.update_meeting(mid, status="error", progress=None,
                                  error="Recording audio expired or is missing; existing transcript preserved.")
            return False
        keep_notice = (m["error"] or "").startswith("Audio capture stopped")
        db.update_meeting(mid, status="processing", error=m["error"] if keep_notice else None)
    stage = lambda s: db.update_meeting(mid, progress=s)
    try:
        segs = _transcript(mid, m, cfg, stage)
        if not audio_retention.audio_available(db.get_meeting(mid)):
            raise RuntimeError("Recording audio expired or is missing; existing transcript preserved.")
        db.replace_segments(mid, "local", segs)
        db.replace_segments(mid, "live", [])
        stage("Identifying speakers")
        attribution.run(mid, cfg)
        for f in config.meeting_dir(mid).glob("rec_*/*.live.pcm"):
            f.unlink(missing_ok=True)  # the .m4a chunks stay as the durable audio
        if not m["transcript_source"]:
            db.update_meeting(mid, transcript_source="local")
        if segs:
            summarize.summarize(mid, "local", cfg, progress=stage)
            if db.get_meeting(mid)["title_is_placeholder"]:
                stage("Generating title")
                summarize.generate_title(mid, cfg)
        done = {"status": "done", "progress": None}
        if db.get_meeting(mid).get("captured"):
            done["unread"] = 1  # captured unattended: flag it until it's opened
        db.update_meeting(mid, **done)
        try:
            try_zoom(mid)
        except Exception:
            log.exception("zoom lookup failed for %s (local transcript kept)", mid)
    except Exception as e:  # keep the error visible in the UI
        log.exception("processing %s failed", mid)
        if isinstance(e, snow.SessionRequired) and db.get_segments(mid):
            # The transcript is saved; only the model steps need a session. Re-run them
            # automatically after sign-in instead of leaving the meeting failed.
            db.update_meeting(mid, status="error", error=AWAITING_SIGNIN, progress=None)
        else:
            db.update_meeting(mid, status="error", error=str(e)[:2000], progress=None)
    finally:
        db.reindex(mid)
        summarize.export_markdown(mid, cfg)
        overview.meeting_finished(mid)


AWAITING_SIGNIN = "Waiting for Snowflake sign-in; the summary will be generated automatically after you sign in."
# Earlier builds stored the raw exception text; treat those meetings the same way.
SIGNIN_ERRORS = (AWAITING_SIGNIN, "Sign in to Snowflake")
_pending_documents: set = set()  # regenerations that hit a signed-out session


def awaiting_signin(m):
    return m["status"] == "error" and (m["error"] or "").startswith(SIGNIN_ERRORS)


def resume(mid):
    """Finish a meeting whose transcript was saved but whose summary needed sign-in."""
    cfg = config.load()
    with recorder.lock:
        m = db.get_meeting(mid)
        if not m or not awaiting_signin(m) or recorder.active == mid:
            return False
        db.update_meeting(mid, status="processing", error=None, progress="Writing summary")
    stage = lambda s: db.update_meeting(mid, progress=s)
    try:
        summarize.summarize(mid, m["transcript_source"] or "local", cfg, progress=stage)
        if db.get_meeting(mid)["title_is_placeholder"]:
            stage("Generating title")
            summarize.generate_title(mid, cfg)
        done = {"status": "done", "progress": None}
        if db.get_meeting(mid).get("captured"):
            done["unread"] = 1
        db.update_meeting(mid, **done)
        log.info("resumed %s after sign-in", mid)
        try:
            try_zoom(mid)
        except Exception:
            log.exception("zoom lookup failed for %s (local transcript kept)", mid)
    except Exception as e:
        log.exception("resuming %s failed", mid)
        signed_out = isinstance(e, snow.SessionRequired)
        db.update_meeting(mid, status="error", progress=None,
                          error=AWAITING_SIGNIN if signed_out else str(e)[:2000])
    finally:
        db.reindex(mid)
        summarize.export_markdown(mid, cfg)
        overview.meeting_finished(mid)
    return True


def resume_after_signin():
    """Queue every job that stopped only because Snowflake was signed out."""
    waiting = [m["id"] for m in db.list_meetings(1000) if awaiting_signin(m)]
    if not (waiting or _pending_documents) or not llm.ready("summaries"):
        return 0
    for mid in waiting:
        jobs.put(("resume", mid))
    for mid in sorted(_pending_documents):
        jobs.put(("document", mid))
    count = len(waiting) + len(_pending_documents)
    _pending_documents.clear()
    log.info("signed in: re-running %d job(s) that needed a Snowflake session", count)
    return count


def _transcript(mid, m, cfg, stage):
    """Final local transcript. Sessions with live PCM reuse the live text and only transcribe the
    part live mode hadn't committed; other sessions (older recordings, re-transcribe after the PCM
    was deleted, or final_retranscribe=true) are transcribed from the .m4a chunks."""
    d = config.meeting_dir(mid)
    sessions = sorted(d.glob("rec_*"))
    live_sessions = [] if cfg.get("final_retranscribe") else [
        s for s in sessions if all((s / f"{t}.live.pcm").exists() for t, _ in live.TRACKS)]
    batch_sessions = set(sessions) - set(live_sessions) | {d}  # d: v1 recordings in the meeting folder
    segs = []
    if live_sessions:
        segs += [{**s, "start": s["start_s"], "end": s["end_s"]}
                 for s in db.get_segments(mid, "live")]
        for i, s in enumerate(live_sessions, 1):
            stage(f"Finishing live transcript {i}/{len(live_sessions)}")
            segs += live.leftovers(s, m["rec_started_at"], cfg)[0]
    if batch_sessions - {d} or any(d.glob("*.m4a")):
        segs += transcribe.transcribe_meeting(d, cfg, m["rec_started_at"], progress=stage, only=batch_sessions)
    return transcribe.finalize(segs, cfg)


def recover():
    """On startup, process recordings interrupted by a crash/restart and re-queue stuck jobs."""
    for m in db.list_meetings(1000):
        if m["status"] == "recording":
            d = config.meeting_dir(m["id"])
            files = list(d.glob("rec_*/*.m4a")) + list(d.glob("*.m4a"))
            last = max((f.stat().st_mtime for f in files), default=m["rec_started_at"] or time.time())
            db.update_meeting(m["id"], status="processing", rec_stopped_at=last, progress="Queued",
                              error="Audio capture stopped when the app restarted; processed what was recorded.")
            jobs.put(("process", m["id"]))
            log.info("recovering interrupted recording %s", m["id"])
        elif m["status"] == "processing":
            jobs.put(("process", m["id"]))


def try_zoom(mid):
    """Retain a platform transcript only after exact-occurrence evidence selection."""
    cfg = config.load()
    m = db.get_meeting(mid)
    from . import speakers, postmeeting
    if not m or m['status'] != 'done' or recorder.active == mid:
        return False
    start = m["rec_started_at"] or m["start_ts"]
    end = m["rec_stopped_at"] or m["end_ts"]
    db.update_meeting(mid, zoom_checked_at=time.time())
    try:
        found = snow.find_zoom_transcript(start, end, m["title"], cfg["my_names"],
            meeting_id=speakers.zoom_id(m.get('location')) or (m.get('zoom_meeting_id') if m.get('zoom_recording_start') else None),
            recording_start=m.get('zoom_recording_start'))
    except (postmeeting.ImportUnavailable, snow.SessionRequired) as exc:
        db.update_meeting(mid, transcript_import_status=str(exc))
        return False
    except Exception:
        db.update_meeting(mid, transcript_import_status='provider_read_failed_access_or_schema_unverified')
        raise
    if not found:
        db.update_meeting(mid, transcript_import_status='no_exact_occurrence_transcript')
        return False
    zid, segs = found
    # Recording state can change while a bounded provider read is in flight.
    current = db.get_meeting(mid)
    if current['status'] != 'done' or recorder.active == mid or any(current.get(key) != m.get(key)
            for key in ('rec_started_at', 'rec_stopped_at', 'start_ts', 'end_ts', 'location', 'zoom_meeting_id', 'zoom_recording_start')):
        db.update_meeting(mid, transcript_import_status='meeting_changed_during_read')
        return False
    anchor = str(segs[0]['speaker_evidence']['recording_start'])
    existing = db.get_segments(mid, 'zoom')
    unchanged = len(existing) == len(segs) and all(
        (old['start_s'], old['end_s'], old['speaker'], old['text'], old['speaker_evidence']) ==
        (new['start'], new['end'], new['speaker'], new['text'], json.dumps(new['speaker_evidence'], sort_keys=True))
        for old, new in zip(existing, segs))
    if unchanged and current.get('transcript_import_status') in ('imported_display_names_unverified', 'already_imported_occurrence'):
        db.update_meeting(mid, transcript_import_status='already_imported_occurrence')
        return False
    with recorder.lock:
        if recorder.active == mid:
            return False
        expected = {key: m.get(key) for key in ('status', 'rec_started_at', 'rec_stopped_at', 'start_ts',
                    'end_ts', 'location', 'zoom_meeting_id', 'zoom_recording_start')}
        db.replace_segments(mid, "zoom", segs,
            expected_meeting=expected, meeting_fields={'zoom_meeting_id': zid, 'zoom_recording_start': anchor,
                'transcript_source': 'zoom', 'transcript_import_status': 'imported_candidate_pending'})
    attribution.map_platform(mid)
    attribution.relabel(mid, cfg)
    try:
        summarize.summarize(mid, "zoom", cfg, automatic=False)
    except Exception:
        db.update_meeting(mid, transcript_import_status='imported_candidate_failed_retry_available')
        raise
    db.update_meeting(mid, transcript_import_status='imported_display_names_unverified')
    # Native summary's former +/-30 minute match is not exact occurrence evidence.
    # Do not attach it until an authorized schema supplies an exact occurrence key.
    db.reindex(mid)
    summarize.export_markdown(mid, cfg)
    overview.meeting_finished(mid)
    log.info("adopted Zoom transcript %s for %s", zid, mid)
    return True


def zoom_sweep():
    """Re-check recent local-only meetings for a newly landed Zoom transcript."""
    now = time.time()
    for m in db.list_meetings():
        started = m["rec_started_at"]
        if (m["status"] == "done" and m["transcript_source"] == "local" and started
                and now - started < 5 * 86400 and now - (m["zoom_checked_at"] or 0) > 3600):
            try:
                try_zoom(m["id"])
            except Exception:
                log.exception("zoom check failed for %s", m["id"])


def worker():
    last_sweep = last_retention = last_slack = 0.0
    while True:
        try:
            kind, mid = jobs.get(timeout=60)
            if kind == "process":
                process(mid)
            elif kind == "zoom":
                try_zoom(mid)
            elif kind == "resume":
                resume(mid)
            elif kind in ("speakers", "speakers_split"):  # rename / mic override, then re-summarize
                if kind == "speakers_split" and audio_retention.audio_available(db.get_meeting(mid)):
                    attribution.run(mid)
                else:
                    attribution.relabel(mid)
                db.reindex(mid)
                jobs.put(("document", mid))
            elif kind == 'document':
                try:
                    summarize.summarize(mid)
                except snow.SessionRequired:
                    _pending_documents.add(mid)
                    log.info("regeneration of %s waits for Snowflake sign-in", mid)
                    continue
                db.reindex(mid)
                summarize.export_markdown(mid)
                overview.meeting_finished(mid)
        except queue.Empty:
            pass
        except Exception:
            log.exception("job failed")
        now = time.time()
        try:
            resume_after_signin()
        except Exception:
            log.exception("sign-in resume check failed")
        try:
            overview.tick(now)
        except Exception:
            log.warning('Workstream overview job failed; retained for retry')
        if now - last_slack >= slack_todos.POLL_SECONDS:
            last_slack = now
            try:
                slack_todos.poll(now)
            except Exception:
                log.warning("Slack suggestion poll failed; will retry")
        if now - last_retention >= 3600:
            last_retention = now
            try:
                audio_retention.sweep(recorder, now)
            except Exception:
                log.exception("audio retention sweep failed")
        if time.time() - last_sweep > 3600:
            last_sweep = time.time()
            try:
                zoom_sweep()
            except Exception:
                log.exception("zoom sweep failed")
