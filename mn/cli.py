"""Command-line access to meetings (used by the CoCo `meetings` skill).

  mn list [--days N]            recent meetings
  mn search <query...>          full-text search across transcripts, notes, summaries
  mn show <id> [--transcript]   summary (and optionally transcript) as markdown
  mn ask <id> <question...>     ask the AI a question about one meeting
  mn zoom <id>                  import the Zoom transcript now (optional; needs zoom_transcript_view)
  mn capture-url <url> [--target NAME] [--passcode P] [--description D] [--title T] [--wait]
                                headlessly capture a recorded session from a web page into a new meeting
  mn capture-status [<job|id>]  progress of URL captures
  mn capture-retry <id> [--passcode P]  re-run a failed capture in the same meeting
  mn zoom-login [<url>]         one-time Zoom sign-in (needed for company Zoom recordings)
  mn graph <list|show|workstreams|find-url|add-resource|add-client|add-concept|link|archive>
                                view or edit the local knowledge graph via the running app
  mn serve                      run the local app
  mn install | uninstall        start the app at login (launchd) / remove that
  mn init                       set your name and email (used in transcripts and bylines)
  mn doctor [--json]            check this Mac's setup and print fixes
"""
import argparse
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from . import config, db, identity

LABEL = identity.bundle_id()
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


def _api(method, path, body=None):
    """Call the running local service (captures run there so they survive this process)."""
    import requests
    port = config.load()["port"]
    try:
        r = requests.request(method, f"http://127.0.0.1:{port}{path}", json=body, timeout=30)
    except requests.ConnectionError:
        sys.exit("Meeting Notes isn't running (start it with `mn install` or `mn serve`).")
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text[:300]
        sys.exit(f"error {r.status_code}: {detail}")
    return r.json()


def _wait_capture(key, as_json):
    last = None
    while True:
        s = _api("GET", f"/api/capture/{key}")
        line = s.get("meeting_progress") or s.get("progress") or s.get("state")
        if not as_json and line != last:
            print(f"  {line}", flush=True)
            last = line
        if s["state"] in ("done", "error"):
            return s
        time.sleep(5)


def _resolve(a):
    from . import resolve
    if a.kind == "alias":
        if not a.target:
            sys.exit("mn resolve alias <word> <target> [--as person|document|channel] [--context ...]")
        return print(json.dumps(resolve.learn(a.query, a.alias_kind, a.target, a.context)))
    out = getattr(resolve, a.kind)(a.query, a.context, a.limit)
    if a.json:
        return print(json.dumps(out, indent=1))
    print(f"{a.kind} {a.query!r}: {out['status'].upper()}")
    for c in out["candidates"]:
        ids = ", ".join(c.get("slack_ids", []) + c.get("emails", [])) or c.get("id", "")
        links = "  " + " ".join(c.get("urls", [])[:2]) if c.get("urls") else ""
        print(f"  {c['score']:.2f}  {c.get('name') or c.get('title')}  [{ids}]{links}")
        for e in c["evidence"][:3]:
            print(f"        - {e}")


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
    dr = sub.add_parser("doctor", help="check setup and print fixes"); dr.add_argument("--json", action="store_true")
    it = sub.add_parser("init", help="set your name and email")
    it.add_argument("--name"); it.add_argument("--email"); it.add_argument("--yes", action="store_true")
    sub.add_parser("uninstall")
    ci = sub.add_parser("calendar-import", help="import the calendar snapshot written by the CoCo automation")
    ci.add_argument("file", nargs="?", help="JSON file (default ~/MeetingNotes/calendar.incoming.json)")
    sub.add_parser("calendar-login", help="alias for: mn connect calendar")
    sub.add_parser("calendar-pull", help="fetch the calendar from Nova now")
    cn = sub.add_parser("connect", help="one-time browser sign-in to a Nova server (read-only access)")
    cn.add_argument("server", choices=["calendar", "slack", "drive"])
    cu = sub.add_parser("capture-url", help="headlessly capture a recorded session from a web page")
    cu.add_argument("url")
    cu.add_argument("--target", help="name of the session/video to open on the page")
    cu.add_argument("--passcode", help="page passcode (used once, never stored)")
    cu.add_argument("--description", help="context saved as the meeting's first note")
    cu.add_argument("--title", help="meeting title (default: target or page heading)")
    cu.add_argument("--wait", action="store_true", help="wait until transcribed and summarized")
    cu.add_argument("--force", action="store_true", help="capture again even if this URL was already captured")
    cu.add_argument("--json", action="store_true")
    cr = sub.add_parser("capture-retry", help="re-run a failed capture in the same meeting")
    cr.add_argument("id")
    cr.add_argument("--passcode")
    cr.add_argument("--wait", action="store_true")
    cr.add_argument("--json", action="store_true")
    zl = sub.add_parser("zoom-login", help="one-time Zoom sign-in for capturing Zoom recordings")
    zl.add_argument("url", nargs="?", help="a Zoom recording link to open after signing in")
    cs = sub.add_parser("capture-status", help="progress of URL captures")
    cs.add_argument("key", nargs="?", help="job id or meeting id (default: all captures this session)")
    cs.add_argument("--wait", action="store_true")
    cs.add_argument("--json", action="store_true")
    pv = sub.add_parser("publish-verify-images", help="create a synthetic 2x2 PNG test Google Doc to verify image publishing")
    pv.add_argument("--confirm", action="store_true", help="required: really create the test Doc")
    from . import graph_cli
    graph_cli.add_parser(sub)
    from . import slackbot_cli
    slackbot_cli.add_parser(sub)
    rv = sub.add_parser("resolve", help="who/what do I mean: rank people, documents or Slack channels from context")
    rv.add_argument("kind", choices=["person", "document", "channel", "alias"])
    rv.add_argument("query", help="name/title/channel; for alias: the word to remember, e.g. Will")
    rv.add_argument("target", nargs="?", help="alias only: what it means (Slack id U..., doc url/unit, channel C...)")
    rv.add_argument("--context", default="", help="what the request is about (topic, thread, meeting)")
    rv.add_argument("--as", dest="alias_kind", default="person", choices=["person", "document", "channel"])
    rv.add_argument("--limit", type=int, default=5)
    rv.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.cmd == "graph":
        return graph_cli.run(a)
    if a.cmd == "resolve":
        db.init()
        return _resolve(a)
    if a.cmd in ("slackbot", "backup", "coco"):
        db.init()
        return slackbot_cli.run(a)
    if a.cmd == "publish-verify-images":
        if not a.confirm:
            print("Refusing: this creates a test Google Doc in your Drive. Re-run with --confirm.")
            return 2
        # Import only publish: re-importing db here would make it local to main()
        # and break every other command, including serve.
        from . import publish
        db.init()
        print(json.dumps(publish.verify_image_route(confirm=True), indent=2))
        return 0
    if a.cmd == "doctor":
        from . import doctor
        return doctor.doctor(a.json)
    if a.cmd == "init":
        from . import doctor
        return doctor.init(a.name, a.email, interactive=not a.yes)
    if a.cmd == "install":
        return install()
    if a.cmd == "uninstall":
        return uninstall()

    if a.cmd == "zoom-login":
        from . import url_capture
        print("Sign into Zoom in the Chrome window that opens; it closes by itself when you're signed in.")
        ok = url_capture.zoom_login(a.url)
        print("Signed into Zoom." if ok else "Timed out before Zoom sign-in finished.")
        return 0 if ok else 1
    if a.cmd in ("capture-url", "capture-retry"):
        if a.cmd == "capture-url":
            s = _api("POST", "/api/capture-url", {"url": a.url, "target": a.target, "passcode": a.passcode,
                                                 "description": a.description, "title": a.title,
                                                 "force": a.force})
        else:
            s = _api("POST", f"/api/capture/{a.id}/retry", {"passcode": a.passcode})
        if not a.json:
            verb = "existing capture" if s.get("existing") else "queued capture"
            print(f"{verb} -> meeting {s['meeting_id']} [{s['state']}] {s.get('title') or ''}")
        if a.wait:
            s = _wait_capture(s.get("job") or s["meeting_id"], a.json)
        if a.json:
            return print(json.dumps(s, indent=1))
        if s["state"] == "error":
            sys.exit(f"capture failed: {s.get('error') or s.get('meeting_error')}")
        if a.wait:
            print(f"done: {s.get('title')}  (mn show {s['meeting_id']})")
        return
    if a.cmd == "capture-status":
        if not a.key:
            jobs = _api("GET", "/api/capture")["jobs"]
            if a.json:
                return print(json.dumps(jobs, indent=1))
            for j in jobs:
                print(f"{j['job']}  {j['meeting_id']}  [{j['state']}] {j.get('meeting_progress') or j.get('progress') or ''}  {j.get('title')}")
            return
        s = _wait_capture(a.key, a.json) if a.wait else _api("GET", f"/api/capture/{a.key}")
        return print(json.dumps(s, indent=1) if a.json else
                     f"{s['meeting_id']} [{s['state']}] {s.get('meeting_progress') or s.get('progress') or ''} "
                     f"{s.get('error') or ''}  {s.get('title')}")
    db.init()

    if a.cmd == "connect":
        from . import nova
        print(f"Opening your browser to connect {a.server}...")
        nova.login(a.server)
        s = nova.Session(a.server)
        names = sorted(s.tools())
        print(f"Connected to {a.server}. Read-only tools available: {', '.join(n for n in names if s.read_only(n))}")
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
