"""Read Google Calendar directly from the Nova (Natoma) MCP server. Primary calendar source.

No Snowflake login and no CoCo Desktop involved: ``mn connect calendar`` does a one-time browser
sign-in (see ``nova.py``); after that, access renews silently. Only the read-only ``list_events``
tool is ever called.

The CoCo Desktop automation remains a fallback writer; ``calendar_sync.import_snapshot`` keeps
whichever snapshot is newest.
"""
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from . import calendar_sync, nova

log = logging.getLogger("mn")

PULL_EVERY = 600   # seconds between pulls
TICK = 30          # loop granularity; a much longer gap between ticks means the laptop slept
ZOOM = re.compile(r"https://[\w.-]*zoom\.us/[^\s\"'<>«]+")
TAGS = re.compile(r"<[^>]+>")
LoginRequired = nova.LoginRequired

_lock = threading.Lock()
_login_needed_logged = False


def login():
    nova.login("calendar")


def _person(a):
    """Calendar attendee -> {email, name, optional, organizer, resource} (resources = rooms)."""
    return {"email": (a.get("email") or "").lower(), "name": a.get("displayName") or "",
            "optional": bool(a.get("optional")), "organizer": bool(a.get("organizer")),
            "resource": bool(a.get("resource")), "self": bool(a.get("self")),
            "response": a.get("responseStatus", "")}


def _convert(e):
    """Google Calendar event -> the snapshot format calendar_sync.normalize expects."""
    start, end = e.get("start", {}), e.get("end", {})
    people = [_person(a) for a in e.get("attendees", [])]
    me = next((p for p in people if p["self"]), {})
    blob = " ".join(str(e.get(k) or "") for k in ("location", "description", "hangoutLink"))
    for ep in (e.get("conferenceData") or {}).get("entryPoints", []):
        blob += " " + str(ep.get("uri") or "")
    zoom = ZOOM.search(blob)
    agenda = " ".join(TAGS.sub(" ", str(e.get("description") or "")).split())
    return {
        "id": e.get("id"),
        "title": e.get("summary") or "",
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "all_day": "dateTime" not in start,
        "status": e.get("status", ""),
        "my_response": me.get("response", ""),
        "attendees": [p["name"] or p["email"] for p in people][:40],
        "people": people[:60],
        "organizer_email": ((e.get("organizer") or {}).get("email") or "").lower(),
        "series_id": e.get("recurringEventId") or "",
        "agenda": agenda[:1000],  # untrusted; used only as a hint for meeting prep
        "location": zoom.group(0) if zoom else (e.get("location") or e.get("hangoutLink") or ""),
    }


def fetch_raw():
    s = nova.Session("calendar")
    now = datetime.now(timezone.utc)
    args = {"calendarId": "primary", "singleEvents": True, "orderBy": "startTime", "maxResults": 250,
            "timeMin": (now - timedelta(hours=2)).isoformat(), "timeMax": (now + timedelta(hours=48)).isoformat()}
    events, pages = [], 0
    while True:
        page = s.call_json("list_events", args)
        events += page.get("events") or page.get("items") or []
        pages += 1
        token = page.get("nextPageToken")
        if not token or pages >= 10:
            break
        args = dict(args, pageToken=token)
    return {"ok": True, "source": "nova", "events": [_convert(e) for e in events if e.get("id")]}


def pull():
    with _lock:
        n, moved = calendar_sync.import_snapshot(fetch_raw())
        return f"imported {n} events from Nova ({moved} meeting times updated)"


def status():
    return {"signed_in": nova.connected("calendar")}


def watch():
    global _login_needed_logged
    last_tick, next_pull = time.time(), 0.0
    while True:
        now = time.time()
        if now - last_tick > TICK * 4:
            next_pull = now + 15  # just woke: pull as soon as the network is likely back
        last_tick = now
        if now >= next_pull:
            try:
                log.info("calendar: %s", pull())
                _login_needed_logged = False
                next_pull = now + PULL_EVERY
            except LoginRequired as e:
                if not _login_needed_logged:
                    log.warning("calendar: %s", e)
                    _login_needed_logged = True
                next_pull = now + PULL_EVERY
            except Exception as e:
                log.warning("calendar pull failed: %s", e)
                next_pull = now + 120  # network may not be up yet after wake; retry soon
        time.sleep(TICK)
