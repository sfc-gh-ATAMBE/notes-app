"""Integrations registry, native Google adapter shapes and MCP OAuth discovery.

Synthetic only: requests, Keychain (vault) and OAuth metadata fetches are patched.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mn import config, google, integrations, nova


class Response:
    def __init__(self, payload, status=200, text=None):
        self.payload, self.status_code = payload, status
        self.text = text if text is not None else json.dumps(payload)
        self.content = self.text.encode()

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault = {}
        for p in (mock.patch.object(config, "DATA_DIR", root), mock.patch.object(config, "CONFIG_PATH", root / "config.json"),
                  mock.patch.object(google.vault, "get", side_effect=self.vault.get),
                  mock.patch.object(google.vault, "put", side_effect=self.vault.__setitem__),
                  mock.patch.object(nova, "_load_tokens", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        nova._discovered.clear()

    def configure(self, **values):
        # tests/__init__ pins services to Nova for the other suites; start from a clean slate here.
        config.CONFIG_PATH.write_text(json.dumps({"integrations": {}, **values}))

    def grant(self, *services):
        self.vault["google-tokens"] = json.dumps({"access_token": "a", "refresh_token": "r", "expires_at": 9e12,
                                                  "scope": " ".join(google.SCOPES[s] for s in services)})


class RegistryTest(Base):
    def test_defaults_without_any_setup(self):
        self.configure()
        self.assertEqual({s: integrations.kind(s) for s in integrations.SERVICES}, dict.fromkeys(integrations.SERVICES, "none"))
        with self.assertRaises(integrations.LoginRequired):
            integrations.session("drive")

    def test_ics_then_google_then_nova_precedence(self):
        self.configure(ics_url="https://example.com/cal.ics")
        self.assertEqual(integrations.kind("calendar"), "ics")
        self.assertTrue(integrations.connected("calendar"))
        self.grant("calendar", "drive")
        self.assertEqual(integrations.kind("calendar"), "google")
        self.assertEqual(integrations.kind("gmail"), "none")  # not granted
        self.configure(ics_url="x", nova_base_url="https://nova.example.com")
        self.assertEqual(integrations.kind("drive"), "nova")
        self.assertEqual(integrations.kind("gmail"), "none")  # Nova default covers calendar, drive, slack only

    def test_explicit_choice_wins_and_routes_session(self):
        self.grant("drive")
        self.configure(integrations={"drive": {"type": "google"}, "slack": {"type": "mcp", "url": "https://mcp.slack.com/mcp"}})
        self.assertIsInstance(integrations.session("drive"), google.Session)
        with mock.patch.object(nova, "Session") as session:
            integrations.session("slack", timeout=5)
        session.assert_called_once_with("slack", timeout=5)
        self.assertTrue(nova.generic("slack"))
        self.assertEqual(nova._keychain("slack"), "meeting-notes-mcp-slack")

    def test_status_is_local_and_has_no_tokens(self):
        self.grant("calendar")
        with mock.patch.object(google, "access_token", side_effect=AssertionError("no network")):
            dumped = json.dumps(integrations.status())
        self.assertNotIn('"r"', dumped)
        self.assertIn('"calendar": {"label": "Calendar"', dumped)


class GoogleShapeTest(Base):
    def session(self, service, payload):
        self.grant(service)
        self.calls = []

        def get(url, params=None, headers=None, timeout=None):
            self.calls.append((url, params, headers))
            return Response(payload)
        patcher = mock.patch("requests.get", side_effect=get)
        patcher.start()
        self.addCleanup(patcher.stop)
        return google.Session(service)

    def test_calendar_list_events_matches_mcp_shape(self):
        s = self.session("calendar", {"items": [{"id": "e1", "summary": "Sync"}]})
        page = s.call_json("list_events", {"calendarId": "primary", "singleEvents": True, "maxResults": 250})
        self.assertEqual(page["items"][0]["id"], "e1")
        url, params, headers = self.calls[0]
        self.assertTrue(url.endswith("/calendars/primary/events"))
        self.assertNotIn("calendarId", params)
        self.assertEqual(headers["Authorization"], "Bearer a")

    def test_drive_search_and_doc_text(self):
        s = self.session("drive", {"documentId": "d1", "title": "T", "tabs": [{"tabProperties": {"tabId": "t.0"},
            "documentTab": {"body": {"content": [{"paragraph": {"elements": [{"textRun": {"content": "Hello\n"}}]}}]}}}]})
        self.assertEqual(s.call_json("get_doc_content", {"documentId": "d1"})["content"], "Hello\n")
        self.assertEqual(s.call_json("list_doc_tabs", {"documentId": "d1"})["tabs"][0]["tabProperties"]["tabId"], "t.0")

    def test_rejects_unknown_tools_and_bad_ids(self):
        s = self.session("drive", {})
        with self.assertRaises(PermissionError):
            s.call_json("delete_file", {"fileId": "x"})
        with self.assertRaises(ValueError):
            s.call_json("get_file", {"fileId": "../../etc"})

    def test_scope_not_granted(self):
        self.grant("calendar")
        with self.assertRaises(nova.LoginRequired):
            google.Session("gmail")

    def test_client_id_validation(self):
        with self.assertRaises(ValueError):
            google.set_client("not-a-client")
        google.set_client("123-abc.apps.googleusercontent.com", "s")
        self.assertEqual(google.client()["client_id"], "123-abc.apps.googleusercontent.com")


class McpDiscoveryTest(Base):
    def test_rfc9728_then_rfc8414(self):
        self.configure(integrations={"zoom": {"type": "mcp", "url": "https://mcp.zoom.us/mcp/zoom/streamable", "client_id": "cid"}})
        docs = {"https://mcp.zoom.us/.well-known/oauth-protected-resource/mcp/zoom/streamable": {"authorization_servers": ["https://zoom.us"]},
                "https://zoom.us/.well-known/oauth-authorization-server": {"authorization_endpoint": "https://zoom.us/oauth/authorize",
                                                                          "token_endpoint": "https://zoom.us/oauth/token"}}

        def fetch(url, timeout=15):
            if url not in docs:
                raise OSError(url)
            return docs[url]
        with mock.patch.object(nova, "_get_json", side_effect=fetch):
            ep = nova.endpoints("zoom")
        self.assertEqual(ep, {"register": None, "authorize": "https://zoom.us/oauth/authorize", "token": "https://zoom.us/oauth/token"})

    def test_login_without_registration_needs_client_id(self):
        self.configure(integrations={"slack": {"type": "mcp", "url": "https://mcp.slack.com/mcp"}})
        with mock.patch.object(nova, "endpoints", return_value={"register": None, "authorize": "https://a", "token": "https://t"}), \
                self.assertRaises(nova.LoginRequired):
            nova.login("slack", open_browser=False, wait=0)

    def test_insecure_endpoints_rejected(self):
        self.configure(integrations={"zoom": {"type": "mcp", "url": "https://mcp.example.com/mcp"}})
        with mock.patch.object(nova, "_get_json", return_value={"authorization_servers": ["https://as.example.com"],
                                                                "authorization_endpoint": "http://as.example.com/a",
                                                                "token_endpoint": "https://as.example.com/t"}), \
                self.assertRaises(nova.LoginRequired):
            nova.endpoints("zoom")


if __name__ == "__main__":
    unittest.main()
