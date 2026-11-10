import os, sys, time, json, shutil, subprocess, tempfile, threading
from pathlib import Path
SRC = Path.home() / "MeetingNotes/meetings/20261023-0830-c5d7c5/rec_0"
CFG = (Path.home() / "MeetingNotes/config.json").read_text()
tmp = Path(tempfile.mkdtemp()); os.environ["HOME"] = str(tmp)
(tmp / "MeetingNotes").mkdir(); (tmp / "MeetingNotes/config.json").write_text(CFG)
import logging; logging.basicConfig(level=logging.INFO); sys.path.insert(0, "."); from mn import config, db, live, transcribe, pipeline
db.init(); mid = db.create_meeting("live test", time.time())
sdir = config.meeting_dir(mid) / "rec_0"; sdir.mkdir()
(sdir / "session.json").write_text(json.dumps({"start_epoch": 1000.0}))
db.update_meeting(mid, rec_started_at=1000.0)
# Source audio: first 3 minutes of each track -> raw 16k PCM
full = {}
for t in ("mic", "system"):
    w = tmp / f"{t}.wav"
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(SRC / f"{t}_000.m4a"), str(w)], check=True)
    full[t] = transcribe._wav_data(w.read_bytes())[: 180 * 32000]
live.POLL = 0.5
sess = live.LiveSession(mid, sdir, 0.0).start()
time.sleep(20); t0 = time.time(); SPEED = 2
fh = {t: open(sdir / f"{t}.live.pcm", "ab") for t in full}
pos = 0; maxprov = 0
while pos < 180 * 32000:
    time.sleep(0.5); pos = min(int((time.time() - t0) * SPEED * 32000) // 2 * 2, 180 * 32000)
    for t, f in fh.items():
        f.write(full[t][f.tell():pos]); f.flush()
    maxprov = max(maxprov, len(sess.provisional()))
lag_end = time.time()
time.sleep(3); sess.stop(); sess.thread.join()
committed = db.get_segments(mid, "live")
state = json.loads((sdir / "live_state.json").read_text())
print(f"replayed 180s at {SPEED}x in {lag_end - t0:.0f}s; committed {len(committed)} segs; max provisional {maxprov}; state {state}")

left, cov = live.leftovers(sdir, 1000.0, config.load())
print(f"leftovers: {len(left)} segs, covered={cov}")
final = transcribe.finalize([{"start": s["start_s"], "end": s["end_s"], "speaker": s["speaker"], "text": s["text"]} for s in committed] + left, config.load())
ltxt = " ".join(s["text"] for s in final)
# Batch reference on the same 3 minutes
ref = []
for t, spk in (("mic", "Arjun"), ("system", "Others")):
    a = __import__("numpy").frombuffer(full[t], dtype="int16").astype("float32") / 32768
    import mlx_whisper
    out = mlx_whisper.transcribe(a, path_or_hf_repo=config.load()["whisper_model"], condition_on_previous_text=False, language="en", temperature=0.0, no_speech_threshold=0.6, hallucination_silence_threshold=2.0)
    ref += [{"start": s["start"], "end": s["end"], "speaker": spk, "text": s["text"].strip()} for s in out["segments"] if s["text"].strip() and s.get("no_speech_prob", 0) < 0.8]
rtxt = " ".join(s["text"] for s in transcribe.finalize(ref, config.load()))
import difflib
lw, rw = ltxt.lower().split(), rtxt.lower().split()
print(f"words live={len(lw)} batch={len(rw)} similarity={difflib.SequenceMatcher(None, lw, rw).ratio():.2f}")
dup = sum(1 for a, b in zip(final, final[1:]) if a["text"] == b["text"])
for a, b in zip(final, final[1:]):
    if a["text"] == b["text"]: print("DUP", a, b)
print("adjacent duplicate segments:", dup)
for s in final[:8]: print(f"  {s['start']:6.1f} {s['speaker']}: {s['text'][:90]}")
m = db.get_meeting(mid); cfg = config.load()
t0 = time.time(); segs = pipeline._transcript(mid, m, cfg, lambda x: None)
print(f"_transcript (normal stop): {len(segs)} segs, {sum(len(x['text'].split()) for x in segs)} words in {time.time()-t0:.1f}s")
# Crash case: pretend live only reached 90 s on both tracks and later commits were lost
db.replace_segments(mid, "live", [s for s in db.get_segments(mid, "live") if s["end_s"] <= 90] and
    [{"start": s["start_s"], "end": s["end_s"], "speaker": s["speaker"], "text": s["text"]} for s in db.get_segments(mid, "live") if s["end_s"] <= 90])
(sdir / "live_state.json").write_text(json.dumps({"mic": 90.0, "system": 90.0}))
t0 = time.time(); segs2 = pipeline._transcript(mid, m, cfg, lambda x: None)
print(f"_transcript (crash at 90s): {len(segs2)} segs, {sum(len(x['text'].split()) for x in segs2)} words in {time.time()-t0:.1f}s; last {segs2[-1]['start']:.0f}s")
shutil.rmtree(tmp)
