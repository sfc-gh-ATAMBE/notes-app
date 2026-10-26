"""Read Google Calendar directly from the Nova (Natoma) MCP server. Primary calendar source.

No Snowflake login and no CoCo Desktop involved: ``mn calendar-login`` does a one-time browser
sign-in (OAuth with PKCE and dynamic client registration); after that the refresh token renews
access silently. Tokens live in the macOS Keychain. Only the read-only ``list_events`` tool is
ever called.

The CoCo Desktop automation remains a fallback writer; ``calendar_sync.import_snapshot`` keeps
whichever snapshot is newest.
"""
import base64
import hashlib
import http.server
import json
import logging
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import calendar_sync

log = logging.getLogger("mn")

BASE = "https://nova.example.com"
OAUTH = BASE + "/oauth"
MCP = BASE + "/v2/profile/default-profile/google-calendar/mcp"
PORT = 8766
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
KEYCHAIN_SERVICE = "meeting-notes-nova-calendar"
PULL_EVERY = 600   # seconds between pulls
TICK = 30          # loop granularity; a much longer gap between ticks means the laptop slept
ZOOM = re.compile(r"https://[\w.-]*zoom\.us/[^\s\"'<>«]+")
# Nova wraps user-controlled strings in these markers; the content is still treated as untrusted.
UNTRUSTED = re.compile(r"«/?untrusted-data[^»]*»|\s*\(untrusted third-party content[^)]*\)")

_lock = threading.Lock()
_login_needed_logged = False


class LoginRequired(Exception):
    pass


# ---------------------------------------------------------------- token storage (Keychain)

def _load_tokens():
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", "default", "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout.strip())
    except ValueError:
        return None


def _save_tokens(tok):
    # -U updates in place. The secret is passed as an argument, visible only to this user's processes.
    subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", "default",
                    "-w", json.dumps(tok)], check=True, capture_output=True)


# ---------------------------------------------------------------- HTTP helpers

def _post(url, data, headers=None, form=False):
    body = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
    h = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, body, h), timeout=60) as r:
        return r.headers, r.read().decode()


def _store(tok, client_id, old=None):
    _save_tokens({
        "client_id": client_id,
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token") or (old or {}).get("refresh_token"),
        "expires_at": time.time() + int(tok.get("expires_in") or 3600),
    })


def login(open_browser=True, wait=300):
    """One-time interactive sign-in. Returns when tokens are stored."""
    _, reg = _post(OAUTH + "/register", {
        "client_name": "Meeting Notes (local app)", "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none"})
    client_id = json.loads(reg)["client_id"]
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    got = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Meeting Notes is connected to your calendar. You can close this tab.")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    srv.timeout = 5
    url = OAUTH + "/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": MCP})
    if open_browser:
        subprocess.run(["open", url], check=False)
    deadline = time.time() + wait
    try:
        while "code" not in got and "error" not in got and time.time() < deadline:
            srv.handle_request()
    finally:
        srv.server_close()
    if "code" not in got:
        raise RuntimeError(f"calendar sign-in did not complete: {got.get('error', 'timed out')}")
    _, tok = _post(OAUTH + "/token", {"grant_type": "authorization_code", "code": got["code"],
                                      "redirect_uri": REDIRECT, "client_id": client_id,
                                      "code_verifier": verifier, "resource": MCP}, form=True)
    _store(json.loads(tok), client_id)


def _access_token():
    tok = _load_tokens()
    if not tok:
        raise LoginRequired("run: mn calendar-login")
    if time.time() < tok["expires_at"] - 300:
        return tok["access_token"]
    if not tok.get("refresh_token"):
        raise LoginRequired("no refresh token; run: mn calendar-login")
    try:
        _, r = _post(OAUTH + "/token", {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": tok["client_id"], "resource": MCP}, form=True)
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):
            raise LoginRequired("calendar sign-in expired; run: mn calendar-login") from e
        raise
    new = json.loads(r)
    _store(new, tok["client_id"], old=tok)
    return new["access_token"]


# ---------------------------------------------------------------- MCP calls

class _Session:
    def __init__(self, token):
        self.token, self.sid, self.n = token, None, 0

    def rpc(self, method, params, notify=False):
        h = {"Authorization": "Bearer " + self.token, "Accept": "application/json, text/event-stream"}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.n += 1
            body["id"] = self.n
        hdrs, txt = _post(MCP, body, h)
        self.sid = hdrs.get("Mcp-Session-Id") or self.sid
        if txt.lstrip().startswith(("event:", "data:")):
            txt = "\n".join(line[5:] for line in txt.splitlines() if line.startswith("data:"))
        out = json.loads(txt) if txt.strip() else {}
        if "error" in out:
            raise RuntimeError(f"{method}: {out['error']}")
        return out.get("result", {})


def _tool_json(result):
    text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    if result.get("isError"):
        raise RuntimeError(text[:300])
    return json.loads(text[text.find("{"):text.rfind("}") + 1])


def _unwrap(v):
    if isinstance(v, str):
        return UNTRUSTED.sub("", v).strip()
    if isinstance(v, list):
        return [_unwrap(x) for x in v]
    if isinstance(v, dict):
        return {k: _unwrap(x) for k, x in v.items()}
    return v


def _convert(e):
    """Google Calendar event -> the snapshot format calendar_sync.normalize expects."""
    e = _unwrap(e)
    start, end = e.get("start", {}), e.get("end", {})
    me = next((a for a in e.get("attendees", []) if a.get("self")), {})
    blob = " ".join(str(e.get(k) or "") for k in ("location", "description", "hangoutLink"))
    for ep in (e.get("conferenceData") or {}).get("entryPoints", []):
        blob += " " + str(ep.get("uri") or "")
    zoom = ZOOM.search(blob)
    return {
        "id": e.get("id"),
        "title": e.get("summary") or "",
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "all_day": "dateTime" not in start,
        "status": e.get("status", ""),
        "my_response": me.get("responseStatus", ""),
        "attendees": [a.get("displayName") or a.get("email") or "" for a in e.get("attendees", [])][:40],
        "location": zoom.group(0) if zoom else (e.get("location") or e.get("hangoutLink") or ""),
    }


def fetch_raw():
    s = _Session(_access_token())
    s.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                         "clientInfo": {"name": "meeting-notes", "version": "1"}})
    s.rpc("notifications/initialized", {}, notify=True)
    now = datetime.now(timezone.utc)
    args = {"calendarId": "primary", "singleEvents": True, "orderBy": "startTime", "maxResults": 250,
            "timeMin": (now - timedelta(hours=2)).isoformat(), "timeMax": (now + timedelta(hours=48)).isoformat()}
    events, pages = [], 0
    while True:
        page = _tool_json(s.rpc("tools/call", {"name": "list_events", "arguments": args}))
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
    tok = _load_tokens()
    return {"signed_in": bool(tok and tok.get("refresh_token"))}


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
