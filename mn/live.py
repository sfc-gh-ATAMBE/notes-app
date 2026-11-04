"""Live transcription while recording.

mn-capture appends 16 kHz mono int16 PCM per track to ``rec_N/<track>.live.pcm``; byte offset / 32000
is seconds since that session's recording start. One ``LiveSession`` thread per recording polls
those files every few seconds and transcribes a rolling window per track with word timestamps.

Commit rule: words ending more than ``HOLD`` seconds before the end of the window are final and are
stored as segments with ``source='live'`` after time-local overlap reconciliation;
the rest of the window is provisional (shown greyed out)
and re-transcribed next pass, so words cut at a window edge get another chance. Committed progress
per track is saved to ``rec_N/live_state.json`` so processing after stop (or after a crash) only has
to transcribe what live mode didn't reach.
"""
import json
import logging
import threading
import time
from pathlib import Path

import numpy as np

from . import config, db, transcribe, speakers

log = logging.getLogger("mn")

RATE = 16000
BYTES_PER_S = RATE * 2
TRACKS = (("system", "Others"), ("mic", None))  # None -> cfg["my_label"]
POLL = 5.0          # seconds between passes
MAX_WINDOW = transcribe.MAX_WINDOW  # includes the acoustic overlap
HOLD = transcribe.HOLD
OVERLAP = transcribe.OVERLAP

_model_lock = transcribe.MODEL_LOCK  # one MLX Whisper call at a time across live + batch work


def read_pcm(path: Path, start_s: float, end_s: float | None = None) -> np.ndarray:
    """float32 samples from a live PCM file between two clock times (end None = to end of file)."""
    with open(path, "rb") as f:
        f.seek(int(start_s * RATE) * 2)
        n = -1 if end_s is None else max(0, int((end_s - start_s) * RATE)) * 2
        raw = f.read(n)
    raw = raw[: len(raw) // 2 * 2]
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def pcm_seconds(path: Path) -> float:
    return (path.stat().st_size // 2) / RATE if path.exists() else 0.0


def whisper_words(audio: np.ndarray, model: str, offset: float):
    """Decode with shared acoustic, confidence, and timestamp safeguards."""
    return transcribe.decode_words(audio, model, offset)


def group(words, speaker, max_gap=1.2, max_len=25.0):
    """Join words into transcript segments, breaking on pauses, sentence ends and length."""
    return transcribe.group_words(words, speaker, max_gap, max_len)


class TrackState:
    def __init__(self, name, speaker, path, committed):
        self.name, self.speaker, self.path = name, speaker, path
        self.committed = committed   # clock seconds up to which text is final
        self.provisional = []        # segments past the committed point
        self.history = []           # recent decoded words for acoustic-interval reconciliation only
        self.stuck = 0               # consecutive passes that didn't advance despite a backlog


class LiveSession:
    """Transcribes one recording session (rec_N folder) while it is being recorded."""

    def __init__(self, mid: str, sdir: Path, base: float):
        self.mid, self.sdir, self.base = mid, sdir, base  # base: session start - meeting rec start
        self.stop_evt = threading.Event()
        cfg = config.load()
        self.model = cfg.get("live_whisper_model") or cfg["whisper_model"]
        self.names = cfg["my_names"]
        state = self._load_state()
        self.tracks = [TrackState(t, spk or cfg["my_label"], sdir / f"{t}.live.pcm", state.get(t, 0.0))
                       for t, spk in TRACKS]
        for track in self.tracks:
            track.history = state.get("_words", {}).get(track.name, [])
        self.version = 0  # bumps whenever committed or provisional text changes (for the UI stream)
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"live-{mid}")

    # -- state -----------------------------------------------------------------------------------
    def _load_state(self):
        try:
            return json.loads((self.sdir / "live_state.json").read_text())
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        tmp = self.sdir / "live_state.json.tmp"
        tmp.write_text(json.dumps({**{t.name: t.committed for t in self.tracks},
            "_words": {t.name: t.history for t in self.tracks}}))
        tmp.replace(self.sdir / "live_state.json")

    # -- loop ------------------------------------------------------------------------------------
    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.stop_evt.set()

    def _run(self):
        log.info("live transcription started for %s (%s)", self.mid, self.sdir.name)
        try:  # load the model now so the first real pass isn't delayed by it
            import mlx_whisper
            with _model_lock:
                mlx_whisper.transcribe(np.zeros(RATE, dtype=np.float32), path_or_hf_repo=self.model)
        except Exception:
            log.exception("live: model warm-up failed")
        while not self.stop_evt.wait(POLL):
            try:
                for t in self.tracks:
                    if self.stop_evt.is_set():
                        break
                    self._pass(t)
            except Exception:
                log.exception("live transcription pass failed for %s", self.mid)
                time.sleep(POLL)
        for t in self.tracks:
            t.provisional = []
        self.version += 1
        log.info("live transcription stopped for %s", self.mid)

    def _pass(self, t: TrackState):
        avail = pcm_seconds(t.path)
        if avail - t.committed < 3.0:  # not enough new audio yet
            return
        w_start = max(0.0, t.committed - OVERLAP)
        w_end = transcribe.window_end(w_start, avail)
        words = transcribe.novel_words(
            whisper_words(read_pcm(t.path, w_start, w_end), self.model, w_start),
            t.committed, t.history)
        cut = w_end - HOLD
        if t.name == "mic":
            # Only finalize mic text the system track has already covered, so speaker bleed into the
            # mic can be matched against (and removed using) the system transcript at commit time.
            sys_t = next(x for x in self.tracks if x.name == "system")
            # ...unless the system track has fallen well behind, so the mic can never be frozen by it.
            if sys_t.path.exists() and pcm_seconds(sys_t.path) - sys_t.committed < 2 * MAX_WINDOW:
                cut = min(cut, sys_t.committed + 0.5)
        final = [w for w in words if w[1] <= cut]
        rest = [w for w in words if w[1] > cut]
        full = w_end - w_start >= MAX_WINDOW - 0.5  # window couldn't have grown any further
        if final:
            new_committed = final[-1][1]
        elif not words:
            new_committed = cut  # nothing said in the stable part: advance
        elif full:
            # Every word landed in the held-back tail of a full window (e.g. long silence then speech).
            # Re-reading the same window would give the same result forever, so jump to the speech.
            new_committed = min(cut, max(t.committed + 1.0, words[0][0] - 0.2))
            log.warning("live: %s window full with no stable words at %.1fs; advancing to %.1fs",
                        t.name, t.committed, new_committed)
            rest = []  # those words get re-transcribed from the new window
        else:
            new_committed = t.committed  # only provisional speech so far
        segs = group(final, t.speaker)
        if segs:
            self._commit(t, segs)
        # This is never decoder conditioning: even echo-rejected words mark a covered interval.
        t.history = [word for word in t.history + final if word[1] >= new_committed - OVERLAP - 1]
        # Last-resort guard: whatever the cause, never sit on the same spot while audio piles up.
        if new_committed <= t.committed and avail - t.committed > MAX_WINDOW:
            t.stuck += 1
            if t.stuck >= 6:
                log.warning("live: %s stuck at %.1fs (%.0fs behind); forcing ahead", t.name, t.committed,
                            avail - t.committed)
                new_committed, rest = cut, []
        if new_committed > t.committed:
            t.stuck = 0
        t.committed = max(t.committed, new_committed)
        t.provisional = group(rest, t.speaker)
        self._save_state()
        self.version += 1

    def _commit(self, t: TrackState, segs):
        segs = [speakers.local(segment, t.name) for segment in segs]
        for s in segs:
            s["start"] += self.base
            s["end"] += self.base
        if t.name == "mic":  # drop speaker bleed already heard on the system track
            others = [s for s in db.get_segments(self.mid, "live") if speakers.channel(s) == 'system']
            others = [{"start": o["start_s"], "end": o["end_s"], "text": o["text"]} for o in others[-40:]]
            segs = transcribe._drop_echo(segs, others)
        db.append_segments(self.mid, "live", transcribe.mark_mentions(segs, self.names))

    def provisional(self):
        out = []
        for t in self.tracks:
            for s in t.provisional:
                out.append({**speakers.local(s, t.name), "start": s["start"] + self.base, "end": s["end"] + self.base})
        return sorted(out, key=lambda s: s["start"])


_sessions: dict[str, LiveSession] = {}
_lock = threading.Lock()


def start(mid: str, sdir: Path, base: float):
    with _lock:
        old = _sessions.pop(mid, None)
        if old:
            old.stop()
        _sessions[mid] = LiveSession(mid, sdir, base).start()


def stop(mid: str):
    with _lock:
        s = _sessions.pop(mid, None)
    if s:
        s.stop()
        s.thread.join(timeout=120)  # let an in-flight Whisper call finish so state is consistent


def get(mid: str):
    with _lock:
        return _sessions.get(mid)


def leftovers(sdir: Path, rec_started_at: float, cfg):
    """After recording: transcribe what live mode didn't commit, from the live PCM files.

    Returns (segments, covered) where covered is True if live PCM existed for every track.
    Segments are in meeting-clock seconds.
    """
    try:
        sess_start = json.loads((sdir / "session.json").read_text())["start_epoch"]
    except Exception:
        sess_start = rec_started_at
    base = sess_start - rec_started_at
    try:
        state = json.loads((sdir / "live_state.json").read_text())
    except (OSError, ValueError):
        state = {}
    segs, covered = [], True
    history = state.get("_words", {})
    for name, spk in TRACKS:
        path = sdir / f"{name}.live.pcm"
        if not path.exists():
            covered = False
            continue
        done = float(state.get(name, 0.0))
        tail = transcribe.transcribe_windows(lambda start, end: read_pcm(path, start, end),
            pcm_seconds(path), cfg["whisper_model"], spk or cfg["my_label"], done,
            history.get(name, []))
        for segment in tail:
            segment["start"] += base
            segment["end"] += base
            segs.append(speakers.local(segment, name))
    return segs, covered
