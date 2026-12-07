"""Where each external service comes from: native Google, an ICS feed, Nova, any MCP server, or off.

Consumers ask for a capability, not a vendor:
    if integrations.connected("drive"):
        s = integrations.session("drive")
        s.call_json("search_drive_files", {...})

Every session exposes the same read-only interface (call / call_json / tools / read_only)
and the same tool names and JSON shapes as the Google and Slack MCP servers, so callers do
not care which provider is behind it.

config.json ``integrations``: {"<service>": {"type": "google"|"ics"|"nova"|"mcp"|"none", "url": ..., "client_id": ...}}
With no explicit choice, a service uses Nova when nova_base_url is set (Snowflake-internal),
then native Google when connected, then (calendar only) the ICS feed.
"""
import threading

from . import config, google, nova

LoginRequired = nova.LoginRequired
SERVICES = {
    "calendar": {"label": "Calendar", "types": ["google", "ics", "nova", "mcp", "none"],
                 "help": "Upcoming meetings, attendees and join links (Google Meet, Zoom, Teams)."},
    "drive": {"label": "Google Drive", "types": ["google", "nova", "mcp", "none"],
              "help": "Docs, Sheets and Slides for meeting prep, search and task context."},
    "gmail": {"label": "Gmail", "types": ["google", "mcp", "none"],
              "help": "Recent email threads with attendees, for meeting prep."},
    "slack": {"label": "Slack", "types": ["mcp", "nova", "none"],
              "help": "Slack threads for prep and TODO suggestions (Slack's official MCP server)."},
    "zoom": {"label": "Zoom", "types": ["mcp", "none"],
             "help": "Zoom meeting details via Zoom's MCP server. Recording never needs it: notes come from local capture."},
}
MCP_PRESETS = {
    "slack": "https://mcp.slack.com/mcp",
    "zoom": "https://mcp.zoom.us/mcp/zoom/streamable",
}
NOVA_DEFAULT = {"calendar", "drive", "slack"}
_states, _lock = {}, threading.Lock()


def settings(service):
    return ((config.peek().get("integrations") or {}).get(service) or {})


def kind(service):
    """The provider type in effect for a service."""
    if service not in SERVICES:
        raise ValueError("unknown service")
    chosen = settings(service).get("type")
    if chosen in SERVICES[service]["types"]:
        return chosen
    if service in NOVA_DEFAULT and nova.enabled():
        return "nova"
    if service in google.SCOPES and google.granted(service):
        return "google"
    if service == "calendar" and config.peek().get("ics_url"):
        return "ics"
    return "none"


def connected(service):
    k = kind(service)
    if k == "google":
        return google.granted(service)
    if k in ("nova", "mcp"):
        return nova.connected(service)
    if k == "ics":
        return bool(config.peek().get("ics_url"))
    return False


def session(service, **kw):
    """A read-only session for the service; raises LoginRequired when not connected."""
    k = kind(service)
    if k == "google":
        return google.Session(service, **kw)
    if k in ("nova", "mcp"):
        return nova.Session(service, **kw)
    raise LoginRequired(f"{SERVICES[service]['label']} is not connected; set it up in Settings")


def status():
    """For the Settings page: never calls a provider or opens a browser."""
    out = {}
    with _lock:
        states = dict(_states)
    for name, meta in SERVICES.items():
        k = kind(name)
        out[name] = {"label": meta["label"], "help": meta["help"], "types": meta["types"], "type": k,
                     "connected": connected(name), "state": states.get(name, ""),
                     "url": settings(name).get("url") or MCP_PRESETS.get(name, ""),
                     "client_id": settings(name).get("client_id", "")}
    out["google_client"] = bool(google.client())
    out["nova_available"] = nova.enabled()
    return out


def signin_status():
    """Legacy shape used by the Home sign-in panel: {service: {"status": ...}}."""
    with _lock:
        states = dict(_states)
    return {name: {"status": states[name] if states.get(name) in ("signing_in", "error")
                   else "signed_in" if connected(name) else "idle"}
            for name in SERVICES if kind(name) in ("google", "nova", "mcp")}


def _login(service):
    k = kind(service)
    if k == "google":
        google.login([s for s in ("calendar", "drive", "gmail") if s == service or google.granted(s)])
    elif k in ("nova", "mcp"):
        nova.login(service)
    else:
        raise LoginRequired(f"Choose how to connect {SERVICES[service]['label']} first")


def start_signin(service):
    """Explicit user action: one browser sign-in at a time, in the background."""
    if service not in SERVICES:
        raise ValueError("unsupported sign-in service")
    with _lock:
        if any(v == "signing_in" for v in _states.values()):
            return {"status": "signing_in" if _states.get(service) == "signing_in" else "busy"}
        _states[service] = "signing_in"

    def run():
        try:
            _login(service)
            state = "signed_in"
        except Exception:  # noqa: BLE001 - provider errors can echo request details
            state = "error"
        with _lock:
            _states[service] = state

    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:  # noqa: BLE001 - never surface thread/provider diagnostics
        with _lock:
            _states[service] = "error"
    with _lock:
        return {"status": _states[service]}


def disconnect(service):
    k = kind(service)
    if k in ("nova", "mcp"):
        nova.disconnect(service)
    elif k == "google" and not any(google.granted(s) for s in ("calendar", "drive", "gmail") if s != service):
        google.disconnect()
    with _lock:
        _states.pop(service, None)
