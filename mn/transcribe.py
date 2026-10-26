"""Local transcription with mlx-whisper.

The mic track is attributed to me and the system-audio track to "Others", which gives
reliable two-way speaker labels without a diarization model. Named speakers come from
the Zoom transcript when one is available.
"""
import difflib
import json
import re
import subprocess
import tempfile
import threading
from pathlib import Path

import numpy as np

from . import config

MODEL_LOCK = threading.Lock()  # MLX Whisper calls are serialized (live transcription runs concurrently)


def _load_16k(path: Path) -> np.ndarray:
    """Decode any CoreAudio-readable file to 16 kHz mono float32 using afconvert."""
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "a.wav"
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(path), str(wav)],
                       check=True, capture_output=True)
        pcm = _wav_data(wav.read_bytes())
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def _wav_data(b: bytes) -> bytes:
    """Return the 'data' chunk of a RIFF/WAVE file (afconvert writes WAVE_FORMAT_EXTENSIBLE,
    which the stdlib wave module rejects)."""
    i = 12
    while i + 8 <= len(b):
        cid, size = b[i:i + 4], int.from_bytes(b[i + 4:i + 8], "little")
        if cid == b"data":
            return b[i + 8:i + 8 + size]
        i += 8 + size + (size & 1)
    raise ValueError("no data chunk in wav")


def _transcribe_track(path: Path, model: str, speaker: str, offset: float = 0.0):
    import mlx_whisper  # heavy import, load lazily

    if not path.exists() or path.stat().st_size < 2048:
        return []
    try:
        audio = _load_16k(path)
    except subprocess.CalledProcessError:  # truncated chunk from a crash
        return []
    if audio.size < 16000:  # under a second
        return []
    with MODEL_LOCK:
        out = mlx_whisper.transcribe(audio, path_or_hf_repo=model, condition_on_previous_text=False,
                                     no_speech_threshold=0.6, hallucination_silence_threshold=2.0)
    segs = []
    for s in out.get("segments", []):
        text = s["text"].strip()
        if text and s.get("no_speech_prob", 0) < 0.8:
            segs.append({"start": float(s["start"]) + offset, "end": float(s["end"]) + offset,
                         "speaker": speaker, "text": text})
    return segs


def _norm_words(text):
    return [re.sub(r"[^\w']", "", w.lower()) for w in text.split()]


def _drop_echo(mic, system):
    """Remove the speakers' audio bleeding into the mic.

    Whole mic segments that match a nearby system segment are dropped. Otherwise, runs of 3+ words
    that also occur in the system audio at the same time are cut out of the mic segment (live
    segments don't line up one-to-one with the system track's), and what's left is kept only if
    it still has a few words of its own.
    """
    kept = []
    for m in mic:
        near = [s for s in system if not (s["end"] < m["start"] - 2 or s["start"] > m["end"] + 2)]
        if any(difflib.SequenceMatcher(None, m["text"].lower(), s["text"].lower()).ratio() > 0.6 for s in near):
            continue
        if not near:
            kept.append(m)
            continue
        words = m["text"].split()
        norm = _norm_words(m["text"])
        sys_norm = _norm_words(" ".join(s["text"] for s in near))
        echo = [False] * len(words)
        for b in difflib.SequenceMatcher(None, norm, sys_norm, autojunk=False).get_matching_blocks():
            if b.size >= 3:
                for i in range(b.a, b.a + b.size):
                    echo[i] = True
        rest = [w for w, e in zip(words, echo) if not e]
        if not any(echo):
            kept.append(m)
        elif len(rest) >= 3 and len(rest) >= 0.3 * len(words):
            kept.append({**m, "text": " ".join(rest)})
    return kept


def mention_regex(names):
    alts = sorted((re.escape(n) for n in names), key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(alts) + r")\b", re.IGNORECASE)


def mark_mentions(segs, names):
    rx = mention_regex(names)
    for s in segs:
        s["mentions_me"] = bool(rx.search(s["text"]))
    return segs


def audio_parts(meeting_dir: Path, rec_started_at: float | None):
    """List (track, file, offset_seconds) for every recorded chunk, in time order.

    v2 recordings live in rec_<n>/ session folders (session.json holds the session's start
    epoch, chunks.jsonl each chunk's offset within the session). v1 recordings are a single
    mic.m4a/system.m4a pair in the meeting folder.
    """
    parts = [(t, meeting_dir / f"{t}.m4a", 0.0) for t in ("system", "mic") if (meeting_dir / f"{t}.m4a").exists()]
    for sess in sorted(meeting_dir.glob("rec_*"), key=lambda p: int(p.name[4:]) if p.name[4:].isdigit() else 0):
        try:
            sess_start = json.loads((sess / "session.json").read_text())["start_epoch"]
        except Exception:
            sess_start = rec_started_at or 0
        base = sess_start - (rec_started_at or sess_start)
        manifest = sess / "chunks.jsonl"
        lines = [json.loads(l) for l in manifest.read_text().splitlines() if l.strip()] if manifest.exists() else []
        for c in lines:
            parts.append((c["track"], sess / c["file"], base + float(c["start"])))
    return sorted(parts, key=lambda p: p[2])


def transcribe_meeting(meeting_dir: Path, cfg=None, rec_started_at=None, progress=None, only=None):
    """Transcribe recorded chunks. ``only``: set of session folders to include (None = all)."""
    cfg = cfg or config.load()
    model = cfg["whisper_model"]
    parts = [p for p in audio_parts(meeting_dir, rec_started_at) if only is None or p[1].parent in only]
    system, mic = [], []
    for i, (track, path, offset) in enumerate(parts, 1):
        if progress:
            progress(f"Transcribing audio {i}/{len(parts)}")
        if track == "system":
            system += _transcribe_track(path, model, "Others", offset)
        else:
            mic += _transcribe_track(path, model, cfg["my_label"], offset)
    return finalize(mic + system, cfg)


def finalize(segs, cfg):
    """Echo removal across tracks, mention flags, time order."""
    system = [s for s in segs if s["speaker"] == "Others"]
    mic = [s for s in segs if s["speaker"] != "Others"]
    segs = sorted(_drop_echo(mic, system) + system, key=lambda s: s["start"])
    return mark_mentions(segs, cfg["my_names"])
