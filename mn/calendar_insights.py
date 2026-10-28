"""Local, deterministic calendar insights; no network or AI calls.

Use the same system-local timezone as recorder titles and calendar UI. Local midnight
boundaries are converted separately so DST days need not contain exactly 24 hours.
"""
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta

from . import calendar_sync, db

log = logging.getLogger("mn")
FRESH_SECONDS = 15 * 60
_lock = threading.Lock()
OFFICE = re.compile(r"\bsnowflake\b.*\b(?:office|campus|hq|headquarters|room)\b|\b(?:office|campus|hq|headquarters)\b.*\bsnowflake\b", re.I)
TRAVEL = re.compile(r"\b(?:flight|airport|travel|train|hotel|offsite|in[ -]person)\b", re.I)
VIRTUAL_LOCATIONS = {"zoom", "google meet", "microsoft teams", "virtual", "online"}


def _read(key, default=None):
    with db.connect() as con:
        row = con.execute("select value from calendar_insight_state where key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default


def _save(key, value):
    with db.connect() as con:
        con.execute("insert into calendar_insight_state values (?,?) on conflict(key) do update set value=excluded.value",
                    (key, json.dumps(value)))


def failed(now=None):
    _save("failed_at", time.time() if now is None else now)


def day_bounds(now):
    local = datetime.fromtimestamp(now)
    midnight = datetime.combine(local.date(), datetime.min.time())
    return local.date().isoformat(), midnight.timestamp(), (midnight + timedelta(days=1)).timestamp()


def _source(ev):
    return {"uid": ev["uid"], "title": ev["title"], "start_ts": ev["start_ts"],
            "end_ts": ev.get("insight_end_ts", ev["end_ts"]), "all_day": ev.get("all_day", False)}


def _eligible(ev):
    return (ev.get("status", "").lower() != "cancelled"
            and ev.get("my_response", "").lower() != "declined")


def _accepted(ev):
    response = ev.get("my_response", "").lower()
    return response == "accepted" or (not response and
           (ev.get("organizer_self") or (not ev.get("people") and not ev.get("attendees"))))


def compute(events, now):
    day, lo, hi = day_bounds(now)
    today = {ev["uid"]: ev for ev in events if _eligible(ev)
             and ev.get("insight_end_ts", ev["end_ts"]) > ev["start_ts"]
             and ev["start_ts"] < hi and ev.get("insight_end_ts", ev["end_ts"]) > lo}
    meetings, notices = [], []
    for ev in sorted(today.values(), key=lambda ev: (ev["start_ts"], ev["uid"])):
        kind = ev.get("event_type", "default")
        if (not ev.get("all_day") and kind not in ("workingLocation", "outOfOffice", "focusTime")
                and ev.get("transparency", "").lower() not in ("transparent", "free")):
            meetings.append(ev)
        if kind not in ("workingLocation", "outOfOffice") and ev.get("transparency", "").lower() in ("transparent", "free"):
            continue
        source = _source(ev)
        location = ev.get("physical_location", "")
        working = ev.get("working_location") or {}
        evidence, label = [], None
        if kind == "workingLocation":
            label = "Working location"
            if working.get("type") == "officeLocation":
                office = working.get("office") or {}
                detail = ", ".join(f"{key}: {value}" for key, value in office.items() if value)
                evidence.append("Google working location: office" + (f" ({detail})" if detail else ""))
                label = "Office"
            elif working.get("type") == "homeOffice":
                evidence.append("Google working location: home")
            elif working.get("custom"):
                evidence.append("Google working location: " + working["custom"])
            else:
                evidence.append("Google working location (details unavailable)")
        elif kind == "outOfOffice":
            label, evidence = "Out of office", ["Google Calendar out-of-office event"]
        else:
            if location and OFFICE.search(location):
                label = "Office"
                evidence.append("Event location: " + location)
            for person in ev.get("people", []):
                # A room resource alone proves a reserved room, not a Snowflake office.
                if person.get("resource") and person.get("response", "").lower() != "declined":
                    name = person.get("name") or person.get("email", "")
                    if OFFICE.search(name):
                        label = "Office"
                        evidence.append("Room resource: " + name)
            if (not label and location and " ".join(location.casefold().split()) not in VIRTUAL_LOCATIONS
                    and not re.search(r"https?://", location, re.I)):
                label, evidence = "In-person location", ["Event location: " + location]
            if not label and TRAVEL.search(ev["title"]):
                label, evidence = "Travel / scheduling", ["Event title: " + ev["title"]]
        if label:
            notices.append({"kind": label, "evidence": evidence, "source": source,
                            "potential": not _accepted(ev)})
    conflicts = []
    for index, first in enumerate(meetings):
        for second in meetings[index + 1:]:
            start = max(first["start_ts"], second["start_ts"], lo)
            end = min(first.get("insight_end_ts", first["end_ts"]),
                      second.get("insight_end_ts", second["end_ts"]), hi)
            if start < end:
                conflicts.append({"kind": "definite" if _accepted(first) and _accepted(second) else "potential",
                                  "start_ts": start, "end_ts": end,
                                  "events": [_source(first), _source(second)]})
    return {"day": day, "conflicts": conflicts, "notices": notices}


def current(notify=False, now=None):
    now = time.time() if now is None else now
    with _lock:
        day, _, _ = day_bounds(now)
        try:
            snapshot = json.loads(calendar_sync.SNAPSHOT.read_text())
            stamp = float(snapshot.get("fetched_at") or 0)
            complete = "insight_events" in snapshot and snapshot.get("source") == "nova"
            fresh = complete and 0 <= now - stamp <= FRESH_SECONDS and stamp >= _read("failed_at", 0)
            result = compute(snapshot.get("insight_events", snapshot.get("events", [])), now)
            result.update(freshness={"status": "fresh" if fresh else "stale", "fetched_at": stamp},
                          status="ready" if fresh else "stale")
            _save("last", result)
        except (OSError, ValueError, KeyError, TypeError):
            result = _read("last", {"day": day, "conflicts": [], "notices": []})
            result.update(status="unavailable", freshness={"status": "unavailable", "fetched_at":
                          result.get("freshness", {}).get("fetched_at")})
            fresh = False
        # Catch up at startup/wake until 8 pm local; GET never sends notifications.
        hour = datetime.fromtimestamp(now).hour
        if notify and fresh and 8 <= hour < 20 and result["conflicts"]:
            key = "notified:" + day
            with db.connect() as con:
                claimed = con.execute("insert or ignore into calendar_insight_state values (?,?)",
                                      (key, json.dumps({"at": now, "fetched_at": stamp}))).rowcount
            if claimed:
                from .pipeline import notify as send_notification
                definite = sum(conflict["kind"] == "definite" for conflict in result["conflicts"])
                potential = len(result["conflicts"]) - definite
                try:
                    send_notification("Today's calendar", f"{definite} overlap(s), {potential} potential conflict(s). See Home or Upcoming.")
                except OSError:
                    log.exception("calendar conflict notification could not launch")
        return result
