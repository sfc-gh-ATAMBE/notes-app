"""Native Google integration: Calendar, Drive (Docs/Sheets/Slides) and Gmail, read-only.

For colleagues without Nova. One browser sign-in (OAuth desktop flow with PKCE on a
loopback port) using a Google Cloud OAuth client of type "Desktop app" that the user
creates (README: "Connect Google"). Client ID/secret and tokens live in the Keychain.

GoogleSession offers the same tool names and JSON shapes as the Google MCP servers
behind Nova, so calendar sync, meeting prep and task sources work unchanged.
"""
import base64
import hashlib
import http.server
import json
import re
import secrets
import subprocess
import threading
import time
import urllib.parse

from . import nova, vault

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
PORT = 8767
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
SCOPES = {
    "calendar": "https://www.googleapis.com/auth/calendar.readonly",
    "drive": "https://www.googleapis.com/auth/drive.readonly",
    "gmail": "https://www.googleapis.com/auth/gmail.readonly",
}
_lock = threading.Lock()


class LoginRequired(nova.LoginRequired):
    pass


def client():
    raw = vault.get("google-oauth-client")
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = {}
    return value if value.get("client_id") else None


def set_client(client_id, client_secret=""):
    if not re.fullmatch(r"[\w.-]+\.apps\.googleusercontent\.com", client_id or ""):
        raise ValueError("Expected a Google OAuth client ID ending in .apps.googleusercontent.com")
    vault.put("google-oauth-client", json.dumps({"client_id": client_id, "client_secret": client_secret or ""}))


def _tokens():
    raw = vault.get("google-tokens")
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def granted(service):
    tok = _tokens()
    return bool(tok and tok.get("refresh_token") and SCOPES[service] in (tok.get("scope") or "").split())


def disconnect():
    vault.delete("google-tokens")


def login(services=("calendar", "drive", "gmail"), open_browser=True, wait=300):
    """Browser consent for the given services (adds to any already granted)."""
    import requests
    c = client()
    if not c:
        raise LoginRequired("Add your Google OAuth client ID in Settings first")
    old = _tokens() or {}
    scopes = sorted(set((old.get("scope") or "").split()) | {SCOPES[s] for s in services})
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state, got = secrets.token_urlsafe(16), {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Meeting Notes is connected to Google. You can close this tab.")

        def log_message(self, *a):
            pass

    with _lock:
        srv = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
        srv.timeout = 5
        url = AUTH + "?" + urllib.parse.urlencode({
            "client_id": c["client_id"], "redirect_uri": REDIRECT, "response_type": "code", "scope": " ".join(scopes),
            "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        if open_browser:
            subprocess.run(["open", url], check=False)
        deadline = time.time() + wait
        try:
            while "code" not in got and "error" not in got and time.time() < deadline:
                srv.handle_request()
        finally:
            srv.server_close()
    if "code" not in got:
        raise LoginRequired(f"Google sign-in did not complete: {got.get('error', 'timed out')}")
    r = requests.post(TOKEN, data={"code": got["code"], "client_id": c["client_id"],
                                   "client_secret": c.get("client_secret", ""), "redirect_uri": REDIRECT,
                                   "grant_type": "authorization_code", "code_verifier": verifier}, timeout=30)
    if r.status_code != 200:
        raise LoginRequired(f"Google token exchange failed (HTTP {r.status_code})")
    _save(r.json(), old)


def _save(tok, old=None):
    old = old or {}
    vault.put("google-tokens", json.dumps({
        "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token") or old.get("refresh_token"),
        "scope": tok.get("scope") or old.get("scope", ""), "expires_at": time.time() + int(tok.get("expires_in") or 3600)}))


def access_token(timeout=30):
    import requests
    tok = _tokens()
    if not tok or not tok.get("refresh_token"):
        raise LoginRequired("Connect Google in Settings")
    if time.time() < tok["expires_at"] - 300:
        return tok["access_token"]
    c = client() or {}
    r = requests.post(TOKEN, data={"client_id": c.get("client_id", ""), "client_secret": c.get("client_secret", ""),
                                   "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}, timeout=timeout)
    if r.status_code in (400, 401):
        raise LoginRequired("Google sign-in expired; reconnect in Settings")
    r.raise_for_status()
    _save(r.json(), tok)
    return r.json()["access_token"]


class Session:
    """Read-only Google APIs behind the same tool names the Google MCP servers use."""

    TOOLS = {
        "calendar": {"list_events"},
        "drive": {"search_drive_files", "get_file", "get_doc_content", "list_doc_tabs", "get_presentation", "get_page",
                  "get_page_thumbnail", "get_spreadsheet_info", "read_sheet_full", "download_file"},
        "gmail": {"search_gmail_messages", "get_gmail_message"},
    }

    def __init__(self, service, *, timeout=60, max_bytes=None, deadline=None):
        if not granted(service):
            raise LoginRequired(f"Connect Google {service} in Settings")
        self.service, self.timeout, self.deadline, self.max_bytes = service, timeout, deadline, max_bytes
        self.token = access_token()

    def tools(self):
        return {name: {"name": name, "annotations": {"readOnlyHint": True}} for name in self.TOOLS[self.service]}

    def read_only(self, name):
        return name in self.TOOLS[self.service]

    def _get(self, url, params=None, raw=False):
        import requests
        timeout = self.timeout
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("Google deadline exceeded")
        r = requests.get(url, params=params, headers={"Authorization": "Bearer " + self.token}, timeout=timeout)
        if r.status_code in (401, 403):
            raise LoginRequired(f"Google {self.service} access denied (HTTP {r.status_code})")
        r.raise_for_status()
        if self.max_bytes is not None and len(r.content) > self.max_bytes:
            raise ValueError("Google response exceeds byte limit")
        return r.text if raw else r.json()

    def call_json(self, name, args, timeout=60):
        if not self.read_only(name):
            raise PermissionError(f"refusing unsupported or non-read-only tool {name}")
        a = dict(args or {})
        if name == "list_events":
            cal = urllib.parse.quote(a.pop("calendarId", "primary"), safe="")
            return self._get(f"https://www.googleapis.com/calendar/v3/calendars/{cal}/events", a)
        if name == "search_drive_files":
            return self._get("https://www.googleapis.com/drive/v3/files", {
                "q": a.get("q", ""), "pageSize": a.get("maxResults", 10), "orderBy": a.get("orderBy", "modifiedTime desc"),
                "fields": "files(id,name,mimeType,modifiedTime,webViewLink,owners(emailAddress))",
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
        if name == "get_file":
            return self._get(f"https://www.googleapis.com/drive/v3/files/{_id(a['fileId'])}", {
                "fields": "id,name,mimeType,size,modifiedTime,webViewLink", "supportsAllDrives": "true"})
        if name == "download_file":
            return {"content": self._get(f"https://www.googleapis.com/drive/v3/files/{_id(a['fileId'])}",
                                         {"alt": "media", "supportsAllDrives": "true"}, raw=True)}
        if name in ("get_doc_content", "list_doc_tabs"):
            doc = self._get(f"https://docs.googleapis.com/v1/documents/{_id(a['documentId'])}", {"includeTabsContent": "true"})
            if name == "list_doc_tabs":
                return {"tabs": [_tab_props(t) for t in doc.get("tabs") or []]}
            tabs = doc.get("tabs") or []
            tab = next((t for t in _walk(tabs) if t["tabProperties"]["tabId"] == a.get("tabId")), tabs[0] if tabs else None)
            body = ((tab or {}).get("documentTab") or {}).get("body") or doc.get("body") or {}
            return {"documentId": doc.get("documentId"), "title": doc.get("title"), "content": _doc_text(body)}
        if name == "get_presentation":
            return self._get(f"https://slides.googleapis.com/v1/presentations/{_id(a['presentationId'])}")
        if name == "get_page":
            return self._get(f"https://slides.googleapis.com/v1/presentations/{_id(a['presentationId'])}/pages/"
                             f"{_id(a['pageObjectId'])}")
        if name == "get_page_thumbnail":
            return self._get(f"https://slides.googleapis.com/v1/presentations/{_id(a['presentationId'])}/pages/"
                             f"{_id(a['pageObjectId'])}/thumbnail")
        if name == "get_spreadsheet_info":
            return self._get(f"https://sheets.googleapis.com/v4/spreadsheets/{_id(a['spreadsheetId'])}",
                             {"fields": "spreadsheetId,properties.title,sheets.properties"})
        if name == "read_sheet_full":
            return self._get(f"https://sheets.googleapis.com/v4/spreadsheets/{_id(a['spreadsheetId'])}/values/"
                             f"{urllib.parse.quote(a['range'], safe='')}", {"valueRenderOption": "FORMATTED_VALUE"})
        if name == "search_gmail_messages":
            listing = self._get("https://gmail.googleapis.com/gmail/v1/users/me/messages",
                                {"q": a.get("q", ""), "maxResults": min(int(a.get("maxResults", 10)), 25)})
            return {"messages": [self._message(m["id"], full=False) for m in listing.get("messages") or []]}
        if name == "get_gmail_message":
            return self._message(a["messageId"], full=True)
        raise PermissionError(name)

    def call(self, name, args, timeout=60):
        return json.dumps(self.call_json(name, args, timeout))

    def _message(self, mid, full):
        m = self._get(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{_id(mid)}",
                      {"format": "full" if full else "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
        headers = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}
        out = {"id": m.get("id"), "threadId": m.get("threadId"), "snippet": m.get("snippet", ""),
               "from": headers.get("from", ""), "to": headers.get("to", ""), "subject": headers.get("subject", ""),
               "date": headers.get("date", "")}
        if full:
            out["body"] = _mail_text(m.get("payload") or {})[:20000]
        return out


def _id(value):
    value = str(value)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", value):
        raise ValueError("Invalid Google identifier")
    return value


def _walk(tabs):
    for t in tabs:
        yield t
        yield from _walk(t.get("childTabs") or [])


def _tab_props(tab):
    return {"tabProperties": tab.get("tabProperties") or {}, "childTabs": [_tab_props(c) for c in tab.get("childTabs") or []]}


def _doc_text(body):
    out = []
    for el in body.get("content") or []:
        for run in (el.get("paragraph") or {}).get("elements") or []:
            out.append((run.get("textRun") or {}).get("content", ""))
        for row in (el.get("table") or {}).get("tableRows") or []:
            out.append(" | ".join(_doc_text(cell).strip() for cell in row.get("tableCells") or []) + "\n")
    return "".join(out)


def _mail_text(part):
    if part.get("mimeType") == "text/plain" and (part.get("body") or {}).get("data"):
        return base64.urlsafe_b64decode(part["body"]["data"] + "==").decode("utf-8", "replace")
    return "\n".join(t for t in (_mail_text(p) for p in part.get("parts") or []) if t)
