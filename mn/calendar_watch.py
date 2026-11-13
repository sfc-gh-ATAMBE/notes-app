"""Watches the calendar and pops a native macOS reminder before meetings.

Source: the ICS feed if ``ics_url`` is set, otherwise the snapshot that the hourly CoCo Desktop
automation writes (see calendar_sync). Reminders are keyed by event id + start time, so a moved
event is reminded at its new time and a removed event is never reminded.
"""
import logging
import re
import secrets
import subprocess
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone

import recurring_ical_events
import requests
from icalendar import Calendar

from . import calendar_sync, config, db
from .pipeline import recorder

log = logging.getLogger("mn")

_events_cache = {"at": 0.0, "events": []}
_reminded: set[str] = set()
_pending_joins = {}
_join_lock = threading.Lock()
JOIN_READY_SECONDS = 120


def pending_join(mid, url):
    """Reserve a single-use launch; only the rendered notes page may acknowledge it."""
    if not url or not JOIN_RX.fullmatch(url):
        return None
    with _join_lock:
        now = time.monotonic()
        for token, pending in list(_pending_joins.items()):
            if pending[2] <= now or pending[0] == mid:
                del _pending_joins[token]
        token = secrets.token_urlsafe(32)
        _pending_joins[token] = (mid, url, now + JOIN_READY_SECONDS)
        return token


def cancel_join(token):
    with _join_lock:
        _pending_joins.pop(token, None)


def join_notes_ready(mid, token):
    """Consume before dispatch, including on failure: retries must never launch twice."""
    with _join_lock:
        pending = _pending_joins.get(token)
        if not pending or pending[0] != mid:
            raise ValueError("No pending join for this notes page.")
        del _pending_joins[token]
    if pending[2] <= time.monotonic():
        raise ValueError("Join request expired. Use Join & take notes again.")
    with recorder.lock:
        if recorder.active != mid:
            raise ValueError("Recording stopped or switched; meeting was not joined.")
        return open_join(pending[1])


DIALOG = """
on run argv
  set t to item 1 of argv
  set w to item 2 of argv
  set warn to item 3 of argv
  set hasJoin to item 4 of argv
  if hasJoin is "1" then
    set btns to {"Dismiss", "Take notes", "Join & take notes"}
    set def to "Join & take notes"
  else
    set btns to {"Dismiss", "Take notes"}
    set def to "Take notes"
  end if
  try
    set r to display dialog ("Starting " & w & ":" & return & return & t & warn) with title "Meeting Notes" ¬
      buttons btns default button def giving up after 300
    if gave up of r then return "Dismiss"
    return button returned of r
  on error
    return "Dismiss"
  end try
end run
"""

ZOOM_RX = re.compile(r"https://[\w.-]*zoom\.us/[^\s<>\"]+")
# Meeting links we're willing to launch: calendar text is untrusted, so only https links on
# known video-meeting hosts are ever opened.
JOIN_RX = re.compile(r"https://(?:[\w-]+\.)*(?:zoom\.us|meet\.google\.com|teams\.microsoft\.com|teams\.live\.com|webex\.com)/[^\s<>\"']+", re.I)


def join_url(text):
    """The first launchable video-meeting link in an event's location/description, or None."""
    m = JOIN_RX.search(text or "")
    return m.group(0).rstrip(").,;") if m else None


def open_join(url):
    """Launch the meeting (macOS hands zoom.us/meet links to the Zoom app or browser)."""
    if url and JOIN_RX.fullmatch(url):
        subprocess.run(["open", url], check=True, timeout=15)
        return True
    return False


def fetch_events(force=False):
    cfg = config.load()
    if not cfg["ics_url"]:
        lo = time.time() - 2 * 3600
        return [e for e in calendar_sync.load() if e["end_ts"] > lo]
    now = time.time()
    if not force and now - _events_cache["at"] < 300:
        return _events_cache["events"]
    resp = requests.get(cfg["ics_url"], timeout=30)
    resp.raise_for_status()
    cal = Calendar.from_ical(resp.content)
    lo = datetime.now(timezone.utc) - timedelta(hours=2)
    hi = lo + timedelta(days=2)
    events = []
    for ev in recurring_ical_events.of(cal).between(lo, hi):
        start, end = ev.get("DTSTART").dt, ev.get("DTEND").dt if ev.get("DTEND") else None
        if not isinstance(start, datetime):  # all-day event
            continue
        if _declined(ev):
            continue
        attendees = ev.get("ATTENDEE") or []
        if not isinstance(attendees, list):
            attendees = [attendees]
        names = [a.params.get("CN") or str(a).removeprefix("mailto:") for a in attendees]
        text = f"{ev.get('LOCATION', '')} {ev.get('DESCRIPTION', '')}"
        zoom = ZOOM_RX.search(text)
        events.append({
            "uid": f"{ev.get('UID')}@{start.timestamp():.0f}",
            "title": str(ev.get("SUMMARY", "Untitled meeting")),
            "start_ts": start.timestamp(),
            "end_ts": end.timestamp() if isinstance(end, datetime) else start.timestamp() + 1800,
            "attendees": ", ".join(names[:40]),
            "upcoming_response": next((str(a.params.get('PARTSTAT', '')) for a in attendees
                if str(a).lower().removeprefix('mailto:') == cfg['my_email'].lower()), ''),
            "upcoming_owned": str(ev.get('ORGANIZER', '')).lower().removeprefix('mailto:') == cfg['my_email'].lower() and bool(cfg['my_email']),
            "location": zoom.group(0) if zoom else str(ev.get("LOCATION", ""))[:300],
        })
    events.sort(key=lambda e: e["start_ts"])
    _events_cache.update(at=now, events=events)
    return events


def _declined(ev):
    me = config.load()["my_email"].lower()
    attendees = ev.get("ATTENDEE") or []
    if not isinstance(attendees, list):
        attendees = [attendees]
    for a in attendees:
        if str(a).lower().removeprefix("mailto:") == me:
            return a.params.get("PARTSTAT", "").upper() == "DECLINED"
    return False


def upcoming():
    now = time.time()
    return [dict(e, join_url=join_url(e.get("location"))) for e in fetch_events() if e["end_ts"] > now][:20]


def _prompt(ev):
    cfg = config.load()
    mins = round((ev["start_ts"] - time.time()) / 60)
    when = "now" if mins == 0 else f"in {mins} min" if mins > 0 else f"started {-mins} min ago"
    current = recorder.active
    cur = db.get_meeting(current) if current else None
    link = join_url(ev.get("location"))
    warn = f"\n\nThis will stop recording: {cur['title']}" if cur and cur["cal_uid"] != ev["uid"] else ""
    r = subprocess.run(["osascript", "-e", DIALOG, ev["title"], when, warn, "1" if link else "0"],
                       capture_output=True, text=True)
    choice = r.stdout.strip()
    if choice not in ("Take notes", "Join & take notes"):
        return
    mid = db.create_meeting(ev["title"], ev["start_ts"], ev["end_ts"], ev["uid"], ev["attendees"], ev["location"])
    token = None
    try:
        recorder.start(mid)
        if choice == "Join & take notes":
            token = pending_join(mid, link)
    except Exception as e:
        db.update_meeting(mid, error=str(e))
    notes_url = f"http://127.0.0.1:{cfg['port']}/#/m/{mid}"
    if token:
        notes_url += f"?join={token}"
    try:
        if not webbrowser.open(notes_url):
            raise RuntimeError("Could not open notes; meeting was not joined.")
    except Exception as e:
        cancel_join(token)
        db.update_meeting(mid, error=str(e))
        log.exception("opening calendar notes failed")


# Blocks the scheduler automation creates; they're never meetings worth notes.
NO_REMINDER_TITLES = {"commute to work"}


def _accepted(ev):
    """Popups only for invites I accepted. Events without an attendee list (my own blocks) count;
    tentative and not-yet-answered invites don't. Events from the legacy ICS feed have no response
    field and keep the old behavior."""
    return (ev.get("my_response", "accepted").lower() in ("accepted", "")
            and ev.get("title", "").strip().lower() not in NO_REMINDER_TITLES
            and ev.get("event_type") not in ("workingLocation", "outOfOffice", "focusTime")
            and ev.get("transparency", "").lower() not in ("transparent", "free"))


def watch():
    while True:
        cfg = config.load()
        try:
            now = time.time()
            for ev in fetch_events():
                # Remind any time from the lead window until the meeting ends, so waking the
                # laptop mid-meeting still prompts; skip events that already have notes.
                lead = ev["start_ts"] - now
                if (ev["uid"] in _reminded or lead > cfg["remind_minutes_before"] * 60
                        or now >= ev["end_ts"] or not _accepted(ev) or db.has_cal_meeting(ev["uid"])):
                    continue
                _reminded.add(ev["uid"])
                threading.Thread(target=_prompt, args=(ev,), daemon=True).start()
        except Exception:
            log.exception("calendar poll failed")
        time.sleep(cfg["poll_seconds"])
