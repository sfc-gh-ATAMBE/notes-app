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
    sb.add_argument("action", choices=["manifest", "setup", "run", "install", "uninstall", "status",
                                         "agent-on", "agent-off"])
    sub.add_parser("backup", help="snapshot DB + text files (no audio) to Snowflake stage @~/meeting-notes-backup")
    cc = sub.add_parser("coco", help="Cortex Code tools for the Slack bot's agent")
    cc.add_argument("action", choices=["connect", "status"])
    cc.add_argument("--signin", action="store_true",
                    help="sign in to each tool now (approve each browser page within 2 minutes)")


# Same gateway servers the Cortex Code desktop app uses; Snowflake auth is injected per connection.
GATEWAY = "https://{host}/api/v2/aigateways/snowflake/v1/mcp/gateway/v2/profile/default/{name}/mcp"
AGENT_SERVERS = {"gmail": "n-google-gmail", "google-drive": "n-google-drive", "zoom": "zoom",
                 "slack": "slack", "google-calendar": "n-google-calendar"}
# Nova servers that need their own interactive OAuth and block session start; the gateway versions
# above (Snowflake-authenticated, same as the desktop app) replace them.
REPLACED = ("slack-remote", "google-calendar-natoma")


def _gateway_host():
    import tomllib
    cfg = config.load()
    conn = cfg.get("cortex_connection") or cfg.get("snowflake_connection") or "default"
    path = Path.home() / ".snowflake" / "connections.toml"
    entry = tomllib.loads(path.read_text()).get(conn) or {}
    account = (entry.get("host") or "").split(".snowflakecomputing.com")[0] or entry.get("account", "")
    return account.lower().replace("_", "-") + ".snowflakecomputing.com", conn


def coco(a):
    import shutil
    from . import coco_agent
    cortex = coco_agent.binary()
    mcp_path = Path.home() / ".snowflake" / "cortex" / "mcp.json"
    if a.action == "connect":
        host, conn = _gateway_host()
        existing = json.loads(mcp_path.read_text()).get("mcpServers", {}) if mcp_path.exists() else {}
        backup = mcp_path.with_suffix(time.strftime(".json.bak-%Y%m%d%H%M%S"))
        if mcp_path.exists():
            shutil.copy2(mcp_path, backup)
            print(f"backed up {mcp_path} -> {backup}")
        for old in REPLACED:
            if old in existing:
                r = subprocess.run([cortex, "mcp", "remove", old], capture_output=True, text=True, timeout=60)
                print(f"{old}: {'removed (replaced by gateway server)' if r.returncode == 0 else 'remove FAILED'}")
        for local, remote in AGENT_SERVERS.items():
            if local in existing:
                print(f"{local}: already configured")
                continue
            if not a.signin:
                # An unsigned server stalls every new agent session on its OAuth page; add it only while signing in.
                print(f"{local}: not added (run `mn coco connect --signin` and approve its browser page)")
                continue
            url = GATEWAY.format(host=host, name=remote)
            # No --snowflake-connection: the gateway rejects Snowflake session tokens and advertises its
            # own MCP OAuth (www-authenticate resource_metadata), which the CLI completes once per server.
            r = subprocess.run([cortex, "mcp", "add", local, url, "--type", "http"],
                               capture_output=True, text=True, timeout=120)
            print(f"{local}: {'added' if r.returncode == 0 else 'FAILED ' + (r.stderr or r.stdout)[-300:]}")
        if a.signin:
            for local in AGENT_SERVERS:
                print(f"\n{local}: approve the sign-in page that opens in your browser (2 minute window)...", flush=True)
                r = subprocess.run([cortex, "mcp", "reconnect", local], text=True, timeout=200)
                if r.returncode == 0:
                    print(f"{local}: connected")
                else:
                    subprocess.run([cortex, "mcp", "remove", local], capture_output=True, timeout=60)
                    print(f"{local}: not signed in; removed so it can't stall sessions (rerun with --signin)")
    r = subprocess.run([cortex, "mcp", "list"], capture_output=True, text=True, timeout=180)
    print(r.stdout[-3000:])
    print("First use of a server that needs sign-in opens a browser page once; tokens are then kept in the Keychain.")


def set_agent(on):
    cfg_path = config.CONFIG_PATH
    cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    cfg["slackbot_agent"] = bool(on)
    cfg_path.write_text(json.dumps(cfg, indent=2))
    print(f"Slack bot CoCo agent {'ON' if on else 'OFF (notes-only answers)'}; restart with: mn slackbot install")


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
    if a.cmd == "coco":
        return coco(a)
    if a.cmd == "slackbot" and a.action in ("agent-on", "agent-off"):
        return set_agent(a.action == "agent-on")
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
