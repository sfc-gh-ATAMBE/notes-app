"""Calendar snapshots, written by the cloud task (``calendar_cloud``) or the CoCo Desktop automation.

The Desktop automation reads Google Calendar through CoCo's managed MCP tools and writes the full list of
events in the next window to ``calendar.incoming.json``; ``mn calendar-import`` validates it and
atomically replaces ``calendar.json``. Every snapshot is complete, so an event that moved shows up
at its new time and an event that was deleted or declined simply isn't there any more.
"""
import json
import logging
import os
import time
from datetime import datetime

from . import config, db
from .nova import UNTRUSTED

log = logging.getLogger("mn")

SNAPSHOT = config.DATA_DIR / "calendar.json"
INCOMING = config.DATA_DIR / "calendar.incoming.json"
MAX_EVENTS = 500


def _ts(value):
    """ISO 8601 (with offset or Z) -> epoch seconds."""
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def _clean(s, n):
    # Snapshots from the CoCo automation keep the connector's untrusted-data wrappers verbatim;
    # strip them as the Nova path does (the text itself stays untrusted).
    return " ".join(UNTRUSTED.sub(" ", str(s or "")).split())[:n]


def _people(raw):
    out = []
    for p in (raw or [])[:60]:
        if isinstance(p, dict) and p.get("email"):
            out.append({"email": _clean(p["email"], 200).lower(), "name": _clean(p.get("name"), 120),
                        "optional": bool(p.get("optional")), "organizer": bool(p.get("organizer")),
                        "resource": bool(p.get("resource")), "self": bool(p.get("self")),
                        "response": _clean(p.get("response"), 20)})
    return out


def _working_location(raw):
    if not isinstance(raw, dict):
        return {}
    office = raw.get("officeLocation") or {}
    custom = raw.get("customLocation") or {}
    return {"type": _clean(raw.get("type"), 40),
            "office": {k: _clean(office.get(k), 200) for k in
                       ("label", "buildingId", "floorId", "deskId")} if isinstance(office, dict) else {},
            "custom": _clean(custom.get("label"), 200) if isinstance(custom, dict) else ""}


def normalize(raw, include_notices=False):
    """Validate the automation's JSON and convert it to the watcher's event format."""
    if not isinstance(raw, dict) or raw.get("ok") is not True or not isinstance(raw.get("events"), list):
        raise ValueError('expected {"ok": true, "events": [...]}')
    if len(raw["events"]) > MAX_EVENTS:
        raise ValueError(f"too many events ({len(raw['events'])})")
    out = []
    for e in raw["events"]:
        if not isinstance(e, dict) or not e.get("id") or not e.get("start"):
            raise ValueError(f"event missing id/start: {str(e)[:120]}")
        if (e.get("all_day") and not include_notices) or e.get("status") == "cancelled":
            continue
        if str(e.get("my_response", "")).lower() == "declined":
            continue
        start = _ts(e["start"])
        end = _ts(e["end"]) if e.get("end") else start + 1800
        attendees = [a for a in (e.get("attendees") or []) if isinstance(a, str)]
        out.append({
            "uid": f"{_clean(e['id'], 200)}@{start:.0f}",  # same shape as the ICS watcher's uid
            "event_id": _clean(e["id"], 200),
            "title": _clean(e.get("title"), 300) or "Untitled meeting",
            "start_ts": start,
            "end_ts": max(end, start + 60),
            "insight_end_ts": end if e.get("end") else start,  # insights never invent duration for invalid intervals
            "all_day": bool(e.get("all_day")),
            "status": _clean(e.get("status"), 30),
            "transparency": _clean(e.get("transparency"), 30),
            "event_type": _clean(e.get("event_type"), 40),
            "physical_location": _clean(e.get("physical_location", e.get("location")), 300),
            "organizer_self": bool(e.get("organizer_self")),
            "working_location": _working_location(e.get("working_location")),
            "attendees": ", ".join(_clean(a, 120) for a in attendees[:40]),
            "location": _clean(e.get("location"), 300),
            # accepted | tentative | needsAction | "" (no attendee list, e.g. my own event)
            "my_response": _clean(e.get("my_response"), 20),
            # For meeting prep (all untrusted calendar data):
            "people": _people(e.get("people")),
            "organizer_email": _clean(e.get("organizer_email"), 200).lower(),
            "series_id": _clean(e.get("series_id"), 200),
            "agenda": _clean(e.get("agenda"), 1000),
        })
    out.sort(key=lambda x: x["start_ts"])
    return out


def fetched_at():
    """Epoch time of the current snapshot's data (0 if none)."""
    try:
        return float(json.loads(SNAPSHOT.read_text()).get("fetched_at") or 0)
    except (FileNotFoundError, ValueError):
        return 0.0


def import_snapshot(raw, stamp=None):
    """Replace the snapshot atomically and sync times of not-yet-finished calendar meetings.

    Two sources write snapshots (the cloud task and the CoCo Desktop automation); a snapshot
    older than the current one is ignored so a late or stale source can't roll times back.
    """
    events = normalize(raw)
    stamp = stamp or time.time()
    if stamp < fetched_at():
        log.info("calendar snapshot ignored: older than current")
        return len(events), 0
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SNAPSHOT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"fetched_at": stamp, "source": raw.get("source", "desktop"),
                               "events": events, "insight_events": normalize(raw, include_notices=True)}, indent=1))
    tmp.chmod(0o600)
    os.replace(tmp, SNAPSHOT)
    with db.connect() as con:
        from . import knowledge
        knowledge.ingest_calendar(con, events)
    moved = _sync_meetings(events)
    log.info("calendar snapshot: %d events, %d meeting times updated", len(events), moved)
    return len(events), moved


def _sync_meetings(events):
    """If an event we already created a meeting for was rescheduled, follow its new times.

    Only meetings that haven't finished are touched: 'scheduled' ones get new start and end,
    a 'recording' one gets the new end so the past-end-time auto-stop uses the right time.
    """
    by_event = {e["event_id"]: e for e in events}
    moved = 0
    for m in db.list_meetings(200):
        if m["status"] not in ("scheduled", "recording") or not m["cal_uid"] or "@" not in m["cal_uid"]:
            continue
        ev = by_event.get(m["cal_uid"].rsplit("@", 1)[0])
        if not ev:
            continue  # event removed: leave it alone; the user decides whether to keep recording
        fields = {"end_ts": ev["end_ts"]}
        if m["status"] == "scheduled":
            fields.update(start_ts=ev["start_ts"], cal_uid=ev["uid"])
        if any(m[k] != v for k, v in fields.items()):
            db.update_meeting(m["id"], **fields)
            moved += 1
    return moved


def load():
    """Events from the last snapshot ([] if the automation hasn't run yet)."""
    try:
        return json.loads(SNAPSHOT.read_text())["events"]
    except FileNotFoundError:
        return []
