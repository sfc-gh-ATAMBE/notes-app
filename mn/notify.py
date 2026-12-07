"""Up/down DMs to the owner: one on startup (with downtime and whether the last stop was clean), one on shutdown.

Sends with the Slack bot token when configured, otherwise through the owner's Nova Slack connection,
restricted to the owner's own DM. A heartbeat file distinguishes clean stops from crashes/sleep.
"""
import json
import logging
import socket
import threading
import time

from . import config, integrations, vault

log = logging.getLogger("mn.notify")
BEAT_SECONDS = 60
_owner = None


def heartbeat_path():
    return config.DATA_DIR / "heartbeat.json"


def _read():
    try:
        return json.loads(heartbeat_path().read_text())
    except (OSError, ValueError):
        return None


def _write(clean):
    path = heartbeat_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ts": time.time(), "clean": clean}))
    tmp.replace(path)


def _ago(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def startup_text(previous, now=None):
    now = now or time.time()
    host = socket.gethostname().split(".")[0]
    if not previous:
        return f":large_green_circle: Meeting Notes is up on {host}."
    when = time.strftime("%a %H:%M", time.localtime(previous["ts"]))
    if previous.get("clean"):
        return f":large_green_circle: Meeting Notes is back up on {host} (stopped cleanly at {when}, down {_ago(now - previous['ts'])})."
    return (f":large_yellow_circle: Meeting Notes is back up on {host} after an unexpected stop "
            f"(crash, sleep or power loss). Last seen alive {when}, down about {_ago(now - previous['ts'])}.")


def _nova_send(text):
    from . import nova
    s = integrations.session("slack")
    global _owner
    if _owner is None:
        from .slack_todos import profile
        _owner = profile(s.call("slack_read_user_profile", {}))["id"]
    # Deliberate, narrow exception to the read-only Nova policy: only the owner's own DM.
    res = s.rpc("tools/call", {"name": "slack_send_message", "arguments": {"channel_id": _owner, "message": text}})
    if res.get("isError"):
        raise RuntimeError("".join(c.get("text", "") for c in res.get("content", []))[:300])


def send(text):
    bot, owner = vault.get("slackbot-bot-token"), vault.get("slackbot-owner-id")
    if bot and owner:
        from slack_sdk import WebClient
        WebClient(token=bot, timeout=15).chat_postMessage(channel=owner, text=text)
    else:
        _nova_send(text)


def _send_logged(text, attempts=5):
    for i in range(attempts):
        try:
            send(text)
            log.info("owner DM sent: %s", text[:80])
            return True
        except Exception as exc:  # network may be coming up after wake/boot
            log.warning("owner DM failed (attempt %d): %s", i + 1, exc)
            time.sleep(min(60, 5 * 2 ** i))
    return False


def _beat(stop):
    while not stop.wait(BEAT_SECONDS):
        try:
            _write(False)
        except OSError:
            pass


_stop = threading.Event()


def startup():
    previous = _read()
    _write(False)
    threading.Thread(target=_beat, args=(_stop,), daemon=True, name="mn-heartbeat").start()
    threading.Thread(target=_send_logged, args=(startup_text(previous),), daemon=True, name="mn-notify").start()


def shutdown():
    _stop.set()
    try:
        _write(True)
    except OSError:
        pass
    _send_logged(":red_circle: Meeting Notes is shutting down on "
                 f"{socket.gethostname().split('.')[0]}. I'll DM you when it's back.", attempts=1)
