"""Pull calendar snapshots written by the cloud automation, and keep the fallback alive.

Primary source: the Snowflake AGENT TASK ``COCO_ROUTINE_MEETING_NOTES_CALENDAR`` runs every 30
minutes in Snowflake's sandbox (independent of this laptop and of CoCo Desktop) and writes
``/meeting-notes/calendar.incoming.json`` to the personal workspace. We copy it down with the
``cortex`` CLI every 10 minutes and right after the laptop wakes.

Fallback: the hourly CoCo Desktop automation still writes snapshots locally. Whichever snapshot
is newer wins (``calendar_sync.import_snapshot`` ignores older ones). On wake we also kick off an
immediate cloud run, and relaunch CoCo Desktop in the background if it isn't running so its
missed runs catch up.
"""
import json
import logging
import shutil
import subprocess
import tempfile
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

from . import calendar_sync

log = logging.getLogger("mn")

WORKSPACE = "USER$ATAMBE.PUBLIC.DEFAULT$"
REMOTE_DIR = f"{WORKSPACE}:/meeting-notes/"
REMOTE_NAME = "calendar.incoming.json"
AUTOMATION = "meeting_notes_calendar"
DESKTOP_APP = "Cortex Code"
PULL_EVERY = 600       # seconds between regular pulls
TICK = 30              # loop granularity; a much longer gap between ticks means we slept
STALE = 20 * 60        # on wake, ask for a fresh cloud run if the cloud file is older than this
AUTH_BACKOFF = 6 * 3600  # after a failed (browser) login, leave Snowflake alone this long

_lock = threading.Lock()
_auth_failed_at = 0.0


def _auth_error(e):
    s = str(e)
    return "SAML" in s or "Browser action" in s or "authenticat" in s.lower()


def _cloud_allowed():
    return time.time() - _auth_failed_at > AUTH_BACKOFF


def _cortex():
    return shutil.which("cortex") or str(Path.home() / ".local/bin/cortex")


def _run(args, timeout=120):
    r = subprocess.run([_cortex(), *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
    return r.stdout


def remote_modified():
    """Last-modified epoch of the cloud snapshot, or None if it doesn't exist yet."""
    out = json.loads(_run(["ws", "ls", REMOTE_DIR, "--json"]))
    for row in out.get("rows", []):
        if row["name"].endswith("/" + REMOTE_NAME):
            return parsedate_to_datetime(row["last_modified"]).timestamp()
    return None


def pull():
    """Import the cloud snapshot if it's newer than what we have. Returns a short status string."""
    with _lock:
        modified = remote_modified()
        if modified is None:
            return "no cloud snapshot yet"
        if modified <= calendar_sync.fetched_at():
            return "cloud snapshot not newer"
        with tempfile.TemporaryDirectory() as d:
            _run(["ws", "cp", REMOTE_DIR + REMOTE_NAME, d + "/"])
            raw = json.loads((Path(d) / REMOTE_NAME).read_text())
        n, moved = calendar_sync.import_snapshot(raw, stamp=modified)
        return f"imported {n} events from cloud ({moved} meeting times updated)"


def _on_wake():
    global _auth_failed_at
    try:
        if not _cloud_allowed():
            raise RuntimeError("skipped: Snowflake login failed recently")
        modified = remote_modified()
        if modified is None or time.time() - modified > STALE:
            # Don't wait for the run; the next pull picks up its output.
            subprocess.Popen([_cortex(), "automation", "execute", AUTOMATION],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log.info("woke with stale cloud calendar; started a cloud run")
    except Exception as e:
        if _auth_error(e):
            _auth_failed_at = time.time()
        log.warning("wake: cloud check failed: %s", e)
    if subprocess.run(["pgrep", "-qf", f"/Contents/MacOS/{DESKTOP_APP}"]).returncode != 0:
        subprocess.run(["open", "-g", "-a", DESKTOP_APP])  # catches up missed Desktop runs
        log.info("woke with CoCo Desktop closed; relaunched it in the background")


def watch():
    global _auth_failed_at
    last_tick = time.time()
    next_pull = 0.0
    while True:
        now = time.time()
        woke = now - last_tick > TICK * 4
        last_tick = now
        if woke:
            _on_wake()
            next_pull = now + 90  # give the cloud run time to finish, then pull
        if now >= next_pull and _cloud_allowed():
            try:
                log.info("calendar cloud pull: %s", pull())
            except Exception as e:
                if _auth_error(e):
                    _auth_failed_at = time.time()
                log.warning("calendar cloud pull failed: %s", e)
            next_pull = now + PULL_EVERY
        time.sleep(TICK)
