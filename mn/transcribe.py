"""Local transcription with mlx-whisper.

Mic/system labels describe capture channels, not recognized people. Platform imports
may carry provider-reported display names; those are not verified account identities.
"""
import difflib
import json
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import NamedTuple

import numpy as np

from . import config, speakers

MODEL_LOCK = threading.Lock()  # MLX Whisper calls are serialized (live transcription runs concurrently)
RATE = 16000
MAX_WINDOW = 30.0
HOLD = 2.0
OVERLAP = 1.0


class Word(NamedTuple):
    start: float
    end: float
    text: str
    probability: float | None = None
    avg_logprob: float | None = None
    compression_ratio: float | None = None
    no_speech_prob: float | None = None


def _number(value):
    try:
        value = float(value)
        return value if np.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def has_audio(audio):
    """Skip digital silence only, not quiet speech or steady noise mistaken for silence.

    Whole-window RMS dilutes short utterances. Frame peaks preserve even short/quiet
    speech without cropping any onset or offset; this is not a voice classifier.
    """
    return bool(audio.size and np.any(np.isfinite(audio) & (np.abs(audio) >= 1 / 32768)))


def stationary_noise(audio):
    """Conservative broadband-noise veto, not a general VAD or speech segmenter.

    Require both a nearly flat averaged spectrum and stationary frame energy over
    at least a second. Do not crop audio or reject hum/quiet speech by amplitude.
    """
    frames = audio[:audio.size // 320 * 320].reshape(-1, 320)
    if len(frames) < 50 or not np.all(np.isfinite(frames)):
        return False
    energy = np.sqrt(np.mean(frames ** 2, axis=1))
    mean = float(np.mean(energy))
    if mean <= 0 or float(np.std(energy)) / mean >= 0.1:
        return False
    power = np.abs(np.fft.rfft(frames * np.hanning(320))) ** 2
    # A short tonal/voiced interval must not disappear in a whole-window average.
    for start in range(0, len(frames) - 9, 10):
        local_spectrum = np.mean(power[start:start + 10], axis=0)[1:]
        if np.max(local_spectrum) > 3 * (np.mean(local_spectrum) + 1e-20):
            return False
    spectrum = np.mean(power, axis=0)[1:]
    flatness = float(np.exp(np.mean(np.log(spectrum + 1e-20))) / (np.mean(spectrum) + 1e-20))
    return flatness > 0.9


# Whisper's well-known outputs on silence/room noise (any language it may slip into).
FILLER_PHRASES = {
    "thank you", "thank you very much", "thank you so much", "thanks", "thank you for watching",
    "thanks for watching", "please subscribe", "you", "bye", "bye bye", "okay", "so",
    "ありがとう", "ありがとうございます", "ありがとうございました", "ご視聴ありがとうございました",
    "gracias", "muchas gracias", "gracias por ver", "merci", "danke", "obrigado", "谢谢", "谢谢观看",
    "감사합니다", "спасибо",
}


def _normalized(text):
    return re.sub(r"[\s\W_]+", " ", text.lower()).strip()


def is_filler(text):
    """True when a segment consists only of (repeated) known hallucination phrases."""
    text = _normalized(text)
    if not text:
        return True
    if text in FILLER_PHRASES:
        return True
    rest = text
    for phrase in sorted(FILLER_PHRASES, key=len, reverse=True):
        rest = re.sub(r"(?:^|\s)" + re.escape(phrase) + r"(?=\s|$)", " ", rest)
    return not rest.strip()


def _frame_rms(audio):
    frames = audio[:audio.size // 320 * 320].reshape(-1, 320)
    return np.sqrt(np.mean(frames ** 2, axis=1)) if len(frames) else np.zeros(0)


def near_noise_floor(audio, start, end, margin_db=6.0):
    """Is the span's energy within margin_db of the clip's quiet (10th pct) frame level?"""
    clip = _frame_rms(audio)
    span = _frame_rms(audio[max(0, int(start * RATE)):max(0, int(end * RATE))])
    if len(clip) < 5 or not len(span):
        return False
    floor = float(np.percentile(clip, 10)) + 1e-9
    level = float(np.percentile(span, 90)) + 1e-9
    return 20 * np.log10(level / floor) < margin_db


def accepted_words(result, audio, offset=0.0):
    """Keep confidence until acceptance; missing scores are unknown, not zero confidence."""
    duration = audio.size / RATE
    words = []
    for segment in result.get("segments", []):
        logprob = _number(segment.get("avg_logprob"))
        compression = _number(segment.get("compression_ratio"))
        no_speech = _number(segment.get("no_speech_prob"))
        candidates = segment.get("words", [])
        probabilities = [_number(word.get("probability")) for word in candidates]
        known = [value for value in probabilities if value is not None]
        weak_words = bool(known) and sum(known) / len(known) < 0.15
        # MLX's silence rule combines evidence; no_speech alone can be high on real speech.
        low_logprob = logprob is not None and logprob < -1.0
        if ((no_speech is not None and no_speech > 0.6 and low_logprob)
                or (compression is not None and compression > 2.4 and (low_logprob or weak_words))):
            continue
        seg_start, seg_end = _number(segment.get("start")), _number(segment.get("end"))
        quiet = (seg_start is not None and seg_end is not None
                 and near_noise_floor(audio, seg_start, seg_end))
        text = segment.get("text")
        if not isinstance(text, str):
            text = "".join(w.get("word", "") for w in candidates if isinstance(w.get("word"), str))
        # Phantom "Thank you" etc.: drop unless clearly, loudly, confidently spoken.
        if is_filler(text) and (quiet or (no_speech is not None and no_speech > 0.3)
                                or (logprob is not None and logprob < -0.5)):
            continue
        if quiet and no_speech is not None and no_speech > 0.8:
            continue
        for word, probability in zip(candidates, probabilities):
            start, end = _number(word.get("start")), _number(word.get("end"))
            text = word.get("word", "")
            if not isinstance(text, str) or not text.strip() or start is None or end is None:
                continue
            # Never turn padded-model timestamps into real recording-clock timestamps.
            if start < 0 or end <= start or end > duration + 0.02:
                continue
            local = audio[max(0, int((start - 0.2) * RATE)):min(audio.size, int((end + 0.2) * RATE))]
            if not has_audio(local):
                continue
            words.append(Word(start + offset, min(end, duration) + offset, text,
                              probability, logprob, compression, no_speech))
    return sorted(words, key=lambda word: (word.start, word.end))


def audio_regions(audio):
    """Split only long digital-silence gaps, with 400 ms pre/post-roll.

    Nonzero uncertain audio stays intact. Isolating utterances also prevents MLX's
    internal hallucination-silence heuristic from eliding genuine repeated speech.
    """
    active = []
    for start in range(0, audio.size, 320):
        if has_audio(audio[start:start + 320]):
            active.append(start)
    if not active:
        return []
    regions = []
    begin = previous = active[0]
    for position in active[1:]:
        if position - previous > RATE:
            regions.append((max(0, begin - 6400), min(audio.size, previous + 320 + 6400)))
            begin = position
        previous = position
    regions.append((max(0, begin - 6400), min(audio.size, previous + 320 + 6400)))
    return regions


def decode_words(audio, model, offset=0.0):
    """Shared live/batch policy: unconditioned text, word timing, active MLX silence guard."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if audio.size > int(MAX_WINDOW * RATE):
        raise ValueError("decode window exceeds 30 seconds including overlap")
    if audio.size < RATE // 2 or not has_audio(audio) or stationary_noise(audio):
        return []
    import mlx_whisper
    words = []
    with MODEL_LOCK:
        for start, end in audio_regions(audio):
            clip = audio[start:end]
            if stationary_noise(clip):
                continue
            result = mlx_whisper.transcribe(clip, path_or_hf_repo=model, word_timestamps=True,
                language=config.load().get("whisper_language") or None, temperature=0.0,
                condition_on_previous_text=False, initial_prompt=None, no_speech_threshold=0.6,
                logprob_threshold=-1.0, compression_ratio_threshold=2.4,
                hallucination_silence_threshold=2.0)
            words.extend(accepted_words(result, clip, offset + start / RATE))
    return words


def novel_words(words, committed, history):
    """Match only the same word in the same acoustic interval, not repeated text globally."""
    remaining = []
    used = set()
    for word in words:
        if word[1] <= committed + 0.05:
            continue
        duplicate = False
        for index, old in enumerate(history):
            if index in used or _norm_words(word[2]) != _norm_words(old[2]):
                continue
            overlap = min(word[1], old[1]) - max(word[0], old[0])
            shortest = min(word[1] - word[0], old[1] - old[0])
            if overlap > 0 and overlap >= 0.5 * shortest and abs(word[1] - old[1]) <= 0.35:
                used.add(index)
                duplicate = True
                break
        if not duplicate:
            remaining.append(word)
    return remaining


def window_end(start, available):
    return min(available, start + MAX_WINDOW)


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


def group_words(words, speaker, max_gap=1.2, max_len=25.0):
    segments, current = [], []
    for word in words:
        if current and (word[0] - current[-1][1] > max_gap or word[1] - current[0][0] > max_len
                        or current[-1][2].rstrip().endswith((".", "?", "!"))):
            segments.append(current)
            current = []
        current.append(word)
    if current:
        segments.append(current)
    return [{"start": row[0][0], "end": row[-1][1], "speaker": speaker,
             "text": "".join(word[2] for word in row).strip()} for row in segments]


def transcribe_windows(read_audio, end, model, speaker, done=0.0, history=()):
    """Bounded windows with a held tail and time-local overlap reconciliation."""
    position, recent, segments = done, list(history), []
    while end - position > 0.5:
        start = max(0.0, position - OVERLAP)
        stop = window_end(start, end)
        words = novel_words(decode_words(read_audio(start, stop), model, start), position, recent)
        stable = [word for word in words if stop == end or word[1] <= stop - HOLD]
        segments.extend(group_words(stable, speaker))
        recent = [word for word in recent + stable if word[1] >= stop - HOLD - OVERLAP - 1]
        position = end if stop == end else max(position + 0.5, stop - HOLD)
    return segments


def _transcribe_track(path: Path, model: str, speaker: str, offset: float = 0.0):
    if not path.exists() or path.stat().st_size < 2048:
        return []
    try:
        audio = _load_16k(path)
    except subprocess.CalledProcessError:  # truncated chunk from a crash
        return []
    segments = transcribe_windows(lambda start, end: audio[int(start * RATE):int(end * RATE)],
                                 audio.size / RATE, model, speaker)
    return [{**segment, "start": segment["start"] + offset, "end": segment["end"] + offset}
            for segment in segments]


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
            system += [speakers.local(row, 'system') for row in _transcribe_track(path, model, "Others", offset)]
        else:
            mic += [speakers.local(row, 'mic') for row in _transcribe_track(path, model, cfg["my_label"], offset)]
    return finalize(mic + system, cfg)


def finalize(segs, cfg):
    """Echo removal across tracks, mention flags, time order."""
    system = [s for s in segs if speakers.channel(s) == 'system']
    mic = [s for s in segs if speakers.channel(s) == 'mic']
    other = [s for s in segs if speakers.channel(s) not in ('mic', 'system')]
    segs = sorted(_drop_echo(mic, system) + system + other, key=lambda s: s["start"])
    return mark_mentions(segs, cfg["my_names"])
