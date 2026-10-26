"""Command-line access to meetings (used by the CoCo `meetings` skill).

  mn list [--days N]            recent meetings
  mn search <query...>          full-text search across transcripts, notes, summaries
  mn show <id> [--transcript]   summary (and optionally transcript) as markdown
  mn ask <id> <question...>     ask Cortex a question about one meeting
  mn zoom <id>                  check Snowhouse for the Zoom transcript now
  mn serve                      run the local app
  mn install | uninstall        start the app at login (launchd) / remove that
"""
import argparse
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from . import config, db

LABEL = "com.atambe.meetingnotes"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def install():
    log = str(config.DATA_DIR / "server.log")
    # The app bundle (bin/build-app) owns the Screen Recording / Microphone permissions.
    app_bin = Path.home() / "Applications" / "Meeting Notes.app" / "Contents" / "MacOS" / "MeetingNotes"
    if not app_bin.exists():
        subprocess.run([str(config.PROJECT_DIR / "bin" / "build-app")], check=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(app_bin)],
        "WorkingDirectory": str(config.PROJECT_DIR),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1"},
    }))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    for _ in range(60):  # bootout is asynchronous; wait for the old instance to exit
        if subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], capture_output=True).returncode != 0:
            break
        time.sleep(0.5)
    subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
    print(f"installed {PLIST}; logs: {log}")


def uninstall():
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print("uninstalled")


def main(argv=None):
    p = argparse.ArgumentParser(prog="mn", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list"); ls.add_argument("--days", type=int, default=30); ls.add_argument("--json", action="store_true")
    se = sub.add_parser("search"); se.add_argument("query", nargs="+"); se.add_argument("--json", action="store_true")
    sh = sub.add_parser("show"); sh.add_argument("id"); sh.add_argument("--transcript", action="store_true")
    ak = sub.add_parser("ask"); ak.add_argument("id"); ak.add_argument("question", nargs="+")
    zm = sub.add_parser("zoom"); zm.add_argument("id")
    sub.add_parser("serve")
    sub.add_parser("install")
    sub.add_parser("uninstall")
    ci = sub.add_parser("calendar-import", help="import the calendar snapshot written by the CoCo automation")
    ci.add_argument("file", nargs="?", help="JSON file (default ~/MeetingNotes/calendar.incoming.json)")
    sub.add_parser("calendar-login", help="alias for: mn connect calendar")
    sub.add_parser("calendar-pull", help="fetch the calendar from Nova now")
    cn = sub.add_parser("connect", help="one-time browser sign-in to a Nova server (read-only access)")
    cn.add_argument("server", choices=["calendar", "slack", "drive"])
    a = p.parse_args(argv)
    if a.cmd == "install":
        return install()
    if a.cmd == "uninstall":
        return uninstall()
    db.init()

    if a.cmd == "connect":
        from . import nova
        print(f"Opening your browser to connect {a.server}...")
        nova.login(a.server)
        s = nova.Session(a.server)
        names = sorted(s.tools())
        print(f"Connected to {a.server}. Read-only tools available: {', '.join(n for n in names if nova.READ_ONLY.match(n))}")
        return

    if a.cmd in ("calendar-login", "calendar-pull"):
        from . import calendar_nova
        if a.cmd == "calendar-login":
            print("Opening your browser to connect Google Calendar...")
            calendar_nova.login()
        print(calendar_nova.pull())
        return

    if a.cmd == "calendar-import":
        from . import calendar_sync
        src = Path(a.file) if a.file else calendar_sync.INCOMING
        try:
            n, moved = calendar_sync.import_snapshot(json.loads(src.read_text()))
        except (OSError, ValueError) as e:
            sys.exit(f"calendar-import failed, previous snapshot kept: {e}")
        src.unlink(missing_ok=True)
        print(f"imported {n} events; {moved} meeting times updated")
        return

    if a.cmd == "serve":
        from .server import main as serve
        return serve()
    if a.cmd == "list":
        cutoff = time.time() - a.days * 86400
        rows = [m for m in db.list_meetings(1000) if (m["rec_started_at"] or m["start_ts"] or m["created_at"]) >= cutoff]
        if a.json:
            return print(json.dumps(rows, indent=1, default=str))
        for m in rows:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["rec_started_at"] or m["start_ts"] or m["created_at"]))
            print(f"{m['id']}  {when}  [{m['status']}/{m['transcript_source'] or '-'}]  {m['title']}")
        return
    if a.cmd == "search":
        rows = db.search(" ".join(a.query), 30)
        if a.json:
            return print(json.dumps(rows, indent=1, default=str))
        for r in rows:
            print(f"{r['meeting_id']}  {r['title']}  ({r['kind']} @ {r['ref']})\n    {r['speaker'] or ''}: {r['snippet']}")
        return
    m = db.get_meeting(a.id)
    if not m:
        sys.exit(f"no meeting {a.id}")
    d = config.meeting_dir(a.id)
    if a.cmd == "show":
        print((d / "summary.md").read_text() if (d / "summary.md").exists() else "(no summary)")
        print((d / "notes.md").read_text() if (d / "notes.md").exists() else "")
        if a.transcript and (d / "transcript.md").exists():
            print((d / "transcript.md").read_text())
    elif a.cmd == "ask":
        from .summarize import ask
        print(ask(a.id, " ".join(a.question)))
    elif a.cmd == "zoom":
        from .pipeline import try_zoom
        print("adopted Zoom transcript" if try_zoom(a.id) else "no Zoom transcript found yet")


if __name__ == "__main__":
    main()
