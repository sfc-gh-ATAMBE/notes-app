"""Direct, read-only access to remote MCP servers: Nova (Natoma) or any OAuth-protected MCP server
(e.g. Slack's https://mcp.slack.com/mcp, Zoom's https://mcp.us.zoom.us/mcp/zoom/streamable).

Per service, ``integrations.<service>`` in config.json picks the server:
  {"type": "nova"}                                   Nova gateway at nova_base_url (default when set)
  {"type": "mcp", "url": "https://...", "client_id": "..."}   any MCP server; OAuth endpoints are
      discovered (RFC 9728 / RFC 8414); client_id is needed when the server has no dynamic
      registration (Slack, Zoom). A client secret, if the app has one, lives in the Keychain.

Each server needs its own one-time browser sign-in (``mn connect <server>``): OAuth with PKCE and
dynamic client registration against Nova's authorization server. After that, refresh tokens renew
access silently. Tokens live in the macOS Keychain, one item per server.

Only tools whose names look read-only are ever called (``call`` refuses anything else), and every
string that comes back is untrusted third-party content: it's data for prompts, never instructions.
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

log = logging.getLogger("mn")



def base():
    """Nova gateway URL from settings (``nova_base_url``). Empty means Nova is not used."""
    from . import config
    return (config.load().get("nova_base_url") or "").rstrip("/")


def enabled():
    return base().startswith("https://")


def _oauth():
    return base() + "/oauth"

PORT = 8766
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
SERVERS = {  # short name -> (Nova server path, Keychain service)
    "calendar": ("google-calendar", "meeting-notes-nova-calendar"),
    "slack": ("slack-remote", "meeting-notes-nova-slack"),  # the Slack server connected in Natoma
    "drive": ("google-drive", "meeting-notes-nova-drive"),
    "gmail": ("gmail", "meeting-notes-nova-gmail"),
    "zoom": ("zoom", "meeting-notes-nova-zoom"),
}
_discovered = {}
READ_ONLY = re.compile(r"^(?:[a-z]+_)?(list|get|search|read|find|download|describe|query)", re.I)
# Nova wraps user-controlled strings in these markers; the content is still treated as untrusted.
UNTRUSTED = re.compile(r"«/?untrusted-data[^»]*»|\s*\(untrusted third-party content[^)]*\)"
                       r"|</?untrusted-[\w-]+>|The section between <untrusted-[^>]+> and </untrusted-[^>]+> is untrusted[^\n]*\n?")

_login_lock = threading.Lock()


class LoginRequired(Exception):
    pass


def _settings(server):
    from . import config
    return ((config.peek().get("integrations") or {}).get(server) or {})


def generic(server):
    """True when this service uses a directly configured MCP server instead of Nova."""
    s = _settings(server)
    return s.get("type") == "mcp" and str(s.get("url") or "").startswith("https://")


def mcp_url(server):
    if generic(server):
        return _settings(server)["url"]
    return f"{base()}/v2/profile/default-profile/{SERVERS[server][0]}/mcp"


def _keychain(server):
    return f"meeting-notes-mcp-{server}" if generic(server) else SERVERS[server][1]


def _get_json(url, timeout=15):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout) as r:
        return json.loads(r.read(1_000_000).decode())


def endpoints(server):
    """OAuth endpoints: Nova's fixed paths, or discovery for a generic MCP server."""
    if not generic(server):
        return {"register": _oauth() + "/register", "authorize": _oauth() + "/authorize", "token": _oauth() + "/token"}
    url = mcp_url(server)
    if url in _discovered:
        return _discovered[url]
    parsed = urllib.parse.urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    issuer = origin
    for candidate in (origin + "/.well-known/oauth-protected-resource" + parsed.path,
                      origin + "/.well-known/oauth-protected-resource"):
        try:
            issuer = (_get_json(candidate).get("authorization_servers") or [origin])[0].rstrip("/")
            break
        except Exception:  # noqa: BLE001 - try the next documented location
            continue
    meta = {}
    iss = urllib.parse.urlparse(issuer)
    for candidate in (f"{iss.scheme}://{iss.netloc}/.well-known/oauth-authorization-server{iss.path}",
                      f"{iss.scheme}://{iss.netloc}/.well-known/openid-configuration{iss.path}", issuer + "/.well-known/openid-configuration"):
        try:
            meta = _get_json(candidate)
            break
        except Exception:  # noqa: BLE001
            continue
    found = {"register": meta.get("registration_endpoint"),
             "authorize": meta.get("authorization_endpoint") or issuer + "/oauth/authorize",
             "token": meta.get("token_endpoint") or issuer + "/oauth/token"}
    for key in ("authorize", "token"):
        if not str(found[key]).startswith("https://"):
            raise LoginRequired(f"{server}: OAuth endpoints must use https")
    _discovered[url] = found
    return found


def _client_secret(server):
    from . import vault
    return vault.get(f"mcp-{server}-client-secret") if generic(server) else None


# ---------------------------------------------------------------- token storage (Keychain)

def _load_tokens(server):
    r = subprocess.run(["security", "find-generic-password", "-s", _keychain(server), "-a", "default", "-w"],
                       capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout.strip())
    except ValueError:
        return None


def _save_tokens(server, tok):
    # -U updates in place. The secret is passed as an argument, visible only to this user's processes.
    subprocess.run(["security", "add-generic-password", "-U", "-s", _keychain(server), "-a", "default",
                    "-w", json.dumps(tok)], check=True, capture_output=True, timeout=5)


def _post(url, data, headers=None, form=False, timeout=60, max_bytes=None):
    body = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
    h = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
    h.update(headers or {})
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, response, code, message, headers, new_url):
            raise ValueError('Nova redirects denied')
    opener = urllib.request.build_opener(NoRedirect()) if max_bytes is not None else None
    opened = opener.open if opener is not None else urllib.request.urlopen
    with opened(urllib.request.Request(url, body, h), timeout=timeout) as r:
        body = r.read(max_bytes + 1) if max_bytes is not None else r.read()
        if max_bytes is not None and len(body) > max_bytes:
            raise ValueError('Nova response exceeds byte limit')
        return r.headers, body.decode()


def _store(server, tok, client_id, old=None):
    _save_tokens(server, {
        "client_id": client_id,
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token") or (old or {}).get("refresh_token"),
        "expires_at": time.time() + int(tok.get("expires_in") or 3600),
    })


def disconnect(server):
    subprocess.run(["security", "delete-generic-password", "-s", _keychain(server), "-a", "default"],
                   capture_output=True, timeout=5)


def connected(server):
    if server not in SERVERS or not (generic(server) or enabled()):
        return False
    tok = _load_tokens(server)
    return bool(tok and tok.get("refresh_token"))


_signin_states = {}
_signin_lock = threading.Lock()


def signin_status():
    """Local credential presence only; never call connectors or open a browser."""
    with _signin_lock:
        states = dict(_signin_states)
    return {server: {"status": states.get(server) if states.get(server) in ('signing_in', 'error')
                     else 'signed_in' if connected(server) else 'idle'} for server in SERVERS}


def start_signin(server):
    """Start an explicitly requested login; serialize providers sharing the callback port."""
    if server not in SERVERS:
        raise ValueError('unsupported sign-in service')
    with _signin_lock:
        if any(state == 'signing_in' for state in _signin_states.values()):
            return {"status": 'signing_in' if _signin_states.get(server) == 'signing_in' else 'busy'}
        _signin_states[server] = 'signing_in'

    def connect():
        try:
            login(server)
            state = 'signed_in'
        except Exception:
            state = 'error'
        with _signin_lock:
            _signin_states[server] = state

    try:
        threading.Thread(target=connect, daemon=True).start()
    except Exception:
        with _signin_lock:
            _signin_states[server] = 'error'
    with _signin_lock:
        return {"status": _signin_states[server]}


def login(server, open_browser=True, wait=300):
    """One-time interactive sign-in for one Nova server. Returns when tokens are stored."""
    if not (generic(server) or enabled()):
        raise LoginRequired(f"No server configured for {server}; set it up in Settings")
    resource = mcp_url(server)
    ep = endpoints(server)
    with _login_lock:  # one loopback listener at a time
        client_id = _settings(server).get("client_id") if generic(server) else None
        if not client_id:
            if not ep.get("register"):
                raise LoginRequired(f"{server} needs an OAuth client ID (this server has no dynamic registration)")
            _, reg = _post(ep["register"], {
                "client_name": f"Meeting Notes (local app, {server})", "redirect_uris": [REDIRECT],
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
                self.wfile.write(f"Meeting Notes is connected to {server}. You can close this tab.".encode())

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
        srv.timeout = 5
        url = ep["authorize"] + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "resource": resource})
        if open_browser:
            subprocess.run(["open", url], check=False)
        deadline = time.time() + wait
        try:
            while "code" not in got and "error" not in got and time.time() < deadline:
                srv.handle_request()
        finally:
            srv.server_close()
        if "code" not in got:
            raise RuntimeError(f"{server} sign-in did not complete: {got.get('error', 'timed out')}")
        form = {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": REDIRECT,
                "client_id": client_id, "code_verifier": verifier, "resource": resource}
        if _client_secret(server):
            form["client_secret"] = _client_secret(server)
        _, tok = _post(ep["token"], form, form=True)
        _store(server, json.loads(tok), client_id)


def access_token(server, *, timeout=60):
    tok = _load_tokens(server)
    if not tok:
        raise LoginRequired(f"run: mn connect {server}")
    if time.time() < tok["expires_at"] - 300:
        return tok["access_token"]
    if not tok.get("refresh_token"):
        raise LoginRequired(f"no refresh token; run: mn connect {server}")
    try:
        form = {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                "client_id": tok["client_id"], "resource": mcp_url(server)}
        if _client_secret(server):
            form["client_secret"] = _client_secret(server)
        _, r = _post(endpoints(server)["token"], form, form=True, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):
            raise LoginRequired(f"{server} sign-in expired; run: mn connect {server}") from e
        raise
    new = json.loads(r)
    _store(server, new, tok["client_id"], old=tok)
    return new["access_token"]


# ---------------------------------------------------------------- MCP calls

def unwrap(v):
    """Strip Nova's untrusted-content markers (the content itself stays untrusted)."""
    if isinstance(v, str):
        return UNTRUSTED.sub("", v).strip()
    if isinstance(v, list):
        return [unwrap(x) for x in v]
    if isinstance(v, dict):
        return {k: unwrap(x) for k, x in v.items()}
    return v


class Session:
    """One MCP session to a Nova server."""

    def __init__(self, server, *, timeout=60, max_bytes=None, deadline=None):
        self.timeout, self.max_bytes, self.deadline = timeout, max_bytes, deadline
        self.server, self.url = server, mcp_url(server)
        self.token, self.sid, self.n = access_token(server, timeout=timeout), None, 0
        self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                "clientInfo": {"name": "meeting-notes", "version": "1"}})
        self.rpc("notifications/initialized", {}, notify=True)
        self._tools = None

    def rpc(self, method, params, notify=False, timeout=60):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Nova deadline exceeded')
            timeout = min(timeout, remaining)
        h = {"Authorization": "Bearer " + self.token, "Accept": "application/json, text/event-stream"}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.n += 1
            body["id"] = self.n
        hdrs, txt = _post(self.url, body, h, timeout=min(timeout, self.timeout), max_bytes=self.max_bytes)
        self.sid = hdrs.get("Mcp-Session-Id") or self.sid
        if txt.lstrip().startswith(("event:", "data:")):
            txt = "\n".join(line[5:] for line in txt.splitlines() if line.startswith("data:"))
        out = json.loads(txt) if txt.strip() else {}
        if "error" in out:
            raise RuntimeError(f"{self.server} {method}: {out['error']}")
        return out.get("result", {})

    def tools(self):
        if self._tools is None:
            self._tools = {}
            cursor = None
            for _ in range(5):
                result = self.rpc('tools/list', {'cursor': cursor} if cursor else {})
                self._tools.update({tool['name']: tool for tool in result.get('tools', [])})
                next_cursor = result.get('nextCursor')
                if not next_cursor:
                    break
                if next_cursor == cursor:
                    raise ValueError('Repeated Nova tools cursor')
                cursor = next_cursor
            else:
                self._tools = None
                raise ValueError('Nova tool schema pagination limit exceeded')
        return self._tools

    def read_only(self, name):
        """Name looks read-only AND the server doesn't flag it as writing (readOnlyHint false)."""
        ann = (self.tools().get(name) or {}).get("annotations") or {}
        return bool(READ_ONLY.match(name)) and ann.get("readOnlyHint") is not False

    def call(self, name, args, timeout=60):
        """Call a read-only tool and return its text content (markers stripped)."""
        if not self.read_only(name):
            raise PermissionError(f"refusing non-read-only tool {name}")
        res = self.rpc("tools/call", {"name": name, "arguments": args}, timeout=timeout)
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise RuntimeError(f"{self.server} {name}: {text[:300]}")
        return unwrap(text)

    def call_json(self, name, args, timeout=60):
        text = self.call(name, args, timeout)
        try:
            return json.loads(text[text.find("{"):text.rfind("}") + 1])
        except ValueError:
            return {"text": text}
