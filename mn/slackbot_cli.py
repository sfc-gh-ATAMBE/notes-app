"""`mn slackbot ...` and `mn backup`: set up, run and keep the Slack bot alive on this Mac."""
import getpass
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from . import config, identity, vault

LABEL = identity.bundle_id("slackbot")
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def add_parser(sub):
    sb = sub.add_parser("slackbot", help="Slack bot connected to your notes")
    sb.add_argument("action", choices=["manifest", "setup", "run", "install", "uninstall", "status"])
    sub.add_parser("backup", help="snapshot DB + text files (no audio) to Snowflake stage @~/meeting-notes-backup")


def install():
    log = str(config.DATA_DIR / "slackbot.log")
    py = str(config.PROJECT_DIR / ".venv" / "bin" / "python")
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        # caffeinate -s: keep the Mac awake while on AC power (lid may be closed only with an external display).
        "ProgramArguments": ["/usr/bin/caffeinate", "-s", "-i", py, "-m", "mn.cli", "slackbot", "run"],
        "WorkingDirectory": str(config.PROJECT_DIR),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1"},
    }))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    time.sleep(1)
    subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
    print(f"installed {PLIST}; logs: {log}")


def setup():
    from . import slack_bot
    print("1. Create the app: https://api.slack.com/apps -> Create New App -> From a manifest -> paste:\n")
    print(json.dumps(slack_bot.manifest(), indent=2))
    print("\n2. Basic Information -> App-Level Tokens -> generate one with scope connections:write (xapp-...).")
    print("3. Install to workspace, then copy the Bot token (xoxb-...) and User token (xoxp-...).")
    print("4. Your Slack member ID: Slack profile -> ... -> Copy member ID (U...).\n")
    prompts = [("app-token", "App token (xapp-)", "xapp-"), ("bot-token", "Bot token (xoxb-)", "xoxb-"),
               ("user-token", "User token (xoxp-, optional, Enter to skip)", "xoxp-"), ("owner-id", "Your member ID", "U")]
    for name, label, prefix in prompts:
        current = vault.get("slackbot-" + name)
        value = (getpass.getpass if "token" in name else input)(f"{label}{' [keep existing]' if current else ''}: ").strip()
        if not value:
            continue
        if not value.startswith(prefix):
            sys.exit(f"{label} should start with {prefix}")
        vault.put("slackbot-" + name, value)
    print("Saved to Keychain. Start it with: mn slackbot install")


def status():
    from . import slack_bot
    creds = slack_bot.credentials()
    print("credentials:", {k: bool(v) for k, v in creds.items()})
    print("reply on behalf:", bool(config.load().get("slackbot_reply_on_behalf")), "(config slackbot_reply_on_behalf)")
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True)
    state = next((l.strip() for l in r.stdout.splitlines() if l.strip().startswith("state =")), "not installed")
    print("launchd:", state)
    log = config.DATA_DIR / "slackbot.log"
    if log.exists():
        print("last log lines:\n" + "\n".join(log.read_text(errors="replace").splitlines()[-5:]))


def run(a):
    if a.cmd == "backup":
        from . import backup
        name, kept = backup.run()
        return print(f"uploaded {name}; {kept} snapshot(s) on @~/meeting-notes-backup")
    if a.action == "manifest":
        from . import slack_bot
        return print(json.dumps(slack_bot.manifest(), indent=2))
    if a.action == "setup":
        return setup()
    if a.action == "run":
        from . import slack_bot
        return slack_bot.run()
    if a.action == "install":
        return install()
    if a.action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
        PLIST.unlink(missing_ok=True)
        return print("uninstalled")
    return status()
