"""Who is speaking: mic owner from context, remote voices split into clusters, names layered on.

Names come from (strongest first) the user, Zoom display names matched by time overlap, then
context (mic = me). Remembered voices only ever produce *suggestions* the user must accept.
"""
import json
import logging
import subprocess
import time
from datetime import datetime

import numpy as np

from . import calendar_sync, config, db

log = logging.getLogger("mn")

HF_KEYCHAIN = "meeting-notes-hf"
DIRECTORY_TTL = 30 * 86400
PLATFORM_OVERLAP = 0.6       # share of a cluster's speech a Zoom name must cover
VOICE_MIN_SECONDS = 20.0     # enough clean speech to remember a voice
SUGGEST_SYSTEM, SUGGEST_ROOM = 0.60, 0.70  # cosine thresholds; room mic is noisier

SCHEMA = """
create table if not exists meeting_speakers (
  meeting_id text not null, cluster text not null, name text, name_source text,
  seconds real not null default 0, embedding text,
  suggestion text, suggestion_score real,
  primary key (meeting_id, cluster));
create table if not exists voices (
  name text primary key, embedding text not null, seconds real not null, updated_at real);
create table if not exists employee_locations (
  email text primary key, location text, fetched_at real);
"""


def migrate(con):
    con.executescript(SCHEMA)
    cols = {r["name"] for r in con.execute("pragma table_info(meetings)")}
    for name in ("mic_owner", "mic_reason", "mic_override"):
        if name not in cols:
            con.execute(f"alter table meetings add column {name} text")


# ---- mic = me -------------------------------------------------------------------------------

def _office_day(start_ts, events):
    day = datetime.fromtimestamp(start_ts).date()
    return any(e.get("title", "").strip().lower() == "commute to work"
               and datetime.fromtimestamp(e["start_ts"]).date() == day for e in events)


def locations(emails):
    """Workday office per email, cached locally; unknown emails map to None."""
    emails = sorted({e.lower() for e in emails if e})
    now = time.time()
    with db.connect() as con:
        rows = {r["email"]: r for r in con.execute(
            f"select * from employee_locations where email in ({','.join('?' * len(emails))})", emails)}
    stale = [e for e in emails if e not in rows or now - (rows[e]["fetched_at"] or 0) > DIRECTORY_TTL]
    cfg = config.load()
    from . import snow
    table = snow._object_name(cfg.get("employee_directory_table"))
    if stale and table:
        try:
            found = dict(snow._query(cfg["snowflake_role"],
                f"select lower(employee_email), employee_location from {table} "
                f"where is_employee_active and lower(employee_email) in ({','.join(['%s'] * len(stale))})",
                stale))
            with db.connect() as con:
                con.executemany("insert or replace into employee_locations values(?,?,?)",
                                [(e, found.get(e), now) for e in stale])
            for e in stale:
                rows[e] = {"location": found.get(e)}
        except Exception:
            log.exception("employee directory lookup failed")
    return {e: (rows[e]["location"] if e in rows else None) for e in emails}


def office_location():
    return (config.load().get("office_location") or "").strip()


def decide_mic(m, events=None, lookup=locations):
    """('me' | 'room' | 'unsure', reason)."""
    if m.get("mic_override") in ("me", "room"):
        return m["mic_override"], "Set by you"
    if not m.get("cal_uid"):
        return "room", "Ad-hoc recording, likely in person"
    events = calendar_sync.load() if events is None else events
    start = m.get("rec_started_at") or m.get("start_ts") or time.time()
    if not _office_day(start, events):
        return "me", "Home day (no Commute to work block)"
    ev = next((e for e in events if e.get("uid") == m["cal_uid"]), None)
    if ev is None:
        return "unsure", "Office day; calendar event not found"
    if any(p.get("resource") for p in ev.get("people", [])) or ev.get("physical_location"):
        return "room", "Office day with a meeting room booked"
    others = [p for p in ev.get("people", []) if not p.get("self") and not p.get("resource")
              and (p.get("response") == "accepted" or p.get("organizer"))]
    if len(others) <= 1:
        return "me", "Office day, one other participant"
    office = office_location()
    if not office:
        return "unsure", "Office day; set your office location in settings to detect shared rooms"
    locs = lookup([p["email"] for p in others])
    same = [e for e, loc in locs.items() if loc == office]
    if same:
        return "room", f"Office day; {same[0]} is also based in your office"
    if all(locs.values()):
        return "me", "Office day; no other participant is based in your office"
    return "unsure", "Office day; some participants' offices are unknown"


# ---- diarization ----------------------------------------------------------------------------

def hf_token():
    r = subprocess.run(["security", "find-generic-password", "-s", HF_KEYCHAIN, "-a", "default", "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() or None


_pipeline = None


def _diarizer():
    global _pipeline
    if _pipeline is None:
        token = hf_token()
        if not token:
            raise RuntimeError("No Hugging Face token in Keychain (service meeting-notes-hf)")
        from pyannote.audio import Pipeline
        _pipeline = Pipeline.from_pretrained("pyannote/speaker-diarization-community-1", token=token)
    return _pipeline


def _timeline(mid, m, track):
    from . import transcribe
    parts = [p for p in transcribe.audio_parts(config.meeting_dir(mid), m.get("rec_started_at")) if p[0] == track]
    clips = [(int(off * 16000), transcribe._load_16k(path)) for _, path, off in parts]
    if not clips:
        return None
    out = np.zeros(max(o + len(a) for o, a in clips), dtype=np.float32)
    for o, a in clips:
        out[o:o + len(a)] = a
    return out


def diarize(audio):
    """[(start, end, label)], {label: embedding}."""
    import torch
    res = _diarizer()({"waveform": torch.from_numpy(audio)[None], "sample_rate": 16000})
    ann = res.speaker_diarization
    turns = [(t.start, t.end, lab) for t, _, lab in ann.itertracks(yield_label=True)]
    embs = {lab: np.asarray(res.speaker_embeddings[i]) for i, lab in enumerate(ann.labels())}
    return turns, embs


def assign(segs, turns, prefix):
    """Give each segment the cluster that overlaps it most; returns seconds per cluster."""
    order = {}
    for _, _, lab in sorted(turns):
        order.setdefault(lab, f"{prefix}:S{len(order) + 1}")
    secs = {}
    for s in segs:
        best, best_ov = None, 0.0
        for a, b, lab in turns:
            ov = min(b, s["end_s"]) - max(a, s["start_s"])
            if ov > best_ov:
                best, best_ov = lab, ov
        s["cluster"] = order.get(best)
        if s["cluster"]:
            secs[s["cluster"]] = secs.get(s["cluster"], 0) + s["end_s"] - s["start_s"]
    return order, secs


def _cos(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    return float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def suggest(embedding, room=False):
    with db.connect() as con:
        voices = [(r["name"], json.loads(r["embedding"])) for r in con.execute("select * from voices")]
    scored = sorted(((_cos(embedding, e), n) for n, e in voices), reverse=True)
    if scored and scored[0][0] >= (SUGGEST_ROOM if room else SUGGEST_SYSTEM):
        return scored[0][1], round(scored[0][0], 2)
    return None, None


def split(mid, m, mic_owner):
    """Diarize system audio (and the mic when it's a room); store clusters on segments."""
    tracks = ["system"] + (["mic"] if mic_owner != "me" else [])
    segs = db.get_segments(mid, "local")
    with db.connect() as con:
        # Cluster numbering isn't stable across runs, so names can't carry over to a re-split.
        con.execute("delete from meeting_speakers where meeting_id=?", (mid,))
    for track in tracks:
        audio = _timeline(mid, m, track)
        mine = [s for s in segs if s["audio_channel"] == track]
        if audio is None or not mine:
            continue
        turns, embs = diarize(audio)
        order, secs = assign(mine, turns, track)
        with db.connect() as con:
            for lab, cluster in order.items():
                name, score = suggest(embs[lab], room=track == "mic") if lab in embs else (None, None)
                con.execute(
                    "insert into meeting_speakers(meeting_id,cluster,seconds,embedding,suggestion,suggestion_score)"
                    " values(?,?,?,?,?,?) on conflict(meeting_id,cluster) do update set seconds=excluded.seconds,"
                    " embedding=excluded.embedding, suggestion=excluded.suggestion,"
                    " suggestion_score=excluded.suggestion_score",
                    (mid, cluster, secs.get(cluster, 0),
                     json.dumps(embs[lab].tolist()) if lab in embs else None, name, score))
            con.executemany("update segments set speaker_id=? where meeting_id=? and source='local' and idx=?",
                            [(s["cluster"], mid, s["idx"]) for s in mine])


# ---- names ----------------------------------------------------------------------------------

def map_platform(mid):
    """Name local clusters after Zoom display names that cover most of their speech."""
    zoom = [s for s in db.get_segments(mid, "zoom") if s.get("speaker_provenance") == "platform_display_name"]
    if not zoom:
        return
    local = [s for s in db.get_segments(mid, "local") if s.get("speaker_id")]
    with db.connect() as con:
        speakers = {r["cluster"]: dict(r) for r in con.execute(
            "select * from meeting_speakers where meeting_id=?", (mid,))}
        for cluster, row in speakers.items():
            if row["name_source"] == "user":
                continue
            mine = [s for s in local if s["speaker_id"] == cluster]
            total = sum(s["end_s"] - s["start_s"] for s in mine)
            cover = {}
            for s in mine:
                for z in zoom:
                    ov = min(z["end_s"], s["end_s"]) - max(z["start_s"], s["start_s"])
                    if ov > 0:
                        cover[z["speaker"]] = cover.get(z["speaker"], 0) + ov
            if total and cover:
                name, ov = max(cover.items(), key=lambda kv: kv[1])
                if ov / total >= PLATFORM_OVERLAP:
                    con.execute("update meeting_speakers set name=?, name_source='zoom' where meeting_id=? and cluster=?",
                                (name, mid, cluster))


def name_speaker(mid, cluster, name):
    """User names (or clears) a cluster; a confident sample also teaches the voice."""
    name = (name or "").strip()[:120] or None
    with db.connect() as con:
        row = con.execute("select * from meeting_speakers where meeting_id=? and cluster=?", (mid, cluster)).fetchone()
        if not row:
            raise KeyError(cluster)
        con.execute("update meeting_speakers set name=?, name_source=? where meeting_id=? and cluster=?",
                    (name, "user" if name else None, mid, cluster))
        if name and row["embedding"] and row["seconds"] >= VOICE_MIN_SECONDS:
            emb = np.asarray(json.loads(row["embedding"]))
            old = con.execute("select * from voices where name=?", (name,)).fetchone()
            if old:
                w = old["seconds"]
                emb = (np.asarray(json.loads(old["embedding"])) * w + emb * row["seconds"]) / (w + row["seconds"])
            con.execute("insert or replace into voices values(?,?,?,?)",
                        (name, json.dumps(emb.tolist()), (old["seconds"] if old else 0) + row["seconds"], time.time()))


def forget_voice(name):
    with db.connect() as con:
        con.execute("delete from voices where name=?", (name,))


def voices():
    with db.connect() as con:
        return [{"name": r["name"], "seconds": round(r["seconds"]), "updated_at": r["updated_at"]}
                for r in con.execute("select name, seconds, updated_at from voices order by name")]


def speakers_for(mid):
    with db.connect() as con:
        return [dict(r, embedding=None) for r in con.execute(
            "select * from meeting_speakers where meeting_id=? order by cluster", (mid,))]


def _cluster_label(cluster):
    track, n = cluster.split(":S")
    return f"{'Room' if track == 'mic' else 'Remote'} speaker {n}"


def relabel(mid, cfg=None):
    """Rewrite local segment speakers from the mic decision and cluster names."""
    cfg = cfg or config.load()
    m = db.get_meeting(mid)
    owner = m.get("mic_override") or m.get("mic_owner")
    names = {s["cluster"]: s for s in speakers_for(mid)}
    rows = []
    for s in db.get_segments(mid, "local"):
        named = names.get(s.get("speaker_id") or "")
        ev = {"channel": s["audio_channel"], "cluster": s.get("speaker_id"), "identity_verified": False}
        if s["audio_channel"] == "mic" and owner == "me":
            spk, prov, ev["reason"] = cfg["my_label"], "context_inferred", m.get("mic_reason")
        elif named and named["name"]:
            spk, prov, ev["source"] = named["name"], "user_named" if named["name_source"] == "user" else "platform_mapped", named["name_source"]
        elif named:
            spk, prov = _cluster_label(named["cluster"]), "diarized"
        elif s.get("speaker_provenance") in ("context_inferred", "diarized", "user_named", "platform_mapped"):
            # Previously attributed, now without evidence (e.g. mic switched to room): back to the channel.
            spk, prov = ("Others" if s["audio_channel"] == "system" else cfg["my_label"]), "audio_channel"
            ev = {"channel": s["audio_channel"], "identity_verified": False}
        else:
            continue  # nothing new to say; leave the stored segment untouched
        rows.append((spk, prov, json.dumps(ev, sort_keys=True), mid, s["idx"]))
    with db.connect() as con:
        con.executemany("update segments set speaker=?, speaker_provenance=?, speaker_evidence=? "
                        "where meeting_id=? and source='local' and idx=?", rows)


def run(mid, cfg=None):
    """Post-transcription pass: decide the mic, split voices, apply names. Never raises."""
    cfg = cfg or config.load()
    m = db.get_meeting(mid)
    try:
        owner, reason = decide_mic(m)
    except Exception:
        log.exception("mic decision failed for %s", mid)
        owner, reason = "unsure", "Could not read calendar context"
    db.update_meeting(mid, mic_owner=owner, mic_reason=reason)
    try:
        split(mid, db.get_meeting(mid), m.get("mic_override") or owner)
        map_platform(mid)
    except Exception as e:
        log.warning("speaker split skipped for %s: %s", mid, e)
    relabel(mid, cfg)
