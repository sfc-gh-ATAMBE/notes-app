"""Settings API: validation, write-only secrets, provider keys, integrations and Snowflake-optional sign-in.

Synthetic only: temp config, patched Keychain and provider calls.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from mn import config, google, llm, server, vault


class SettingsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.secrets = {}
        for p in (mock.patch.object(config, "DATA_DIR", root), mock.patch.object(config, "CONFIG_PATH", root / "config.json"),
                  mock.patch.object(vault, "get", side_effect=self.secrets.get),
                  mock.patch.object(vault, "put", side_effect=self.secrets.__setitem__),
                  mock.patch.object(vault, "delete", side_effect=lambda n: self.secrets.pop(n, None))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        llm.reset()
        self.client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")

    def put(self, **values):
        return self.client.put("/api/settings", json={"values": values})

    def test_round_trip_and_partial_update(self):
        r = self.put(llm_provider="anthropic", llm_model="claude-opus-5-5", my_names=["Alex", " Alex Rivera ", ""])
        self.assertEqual(r.status_code, 200)
        values = r.json()["values"]
        self.assertEqual((values["llm_provider"], values["my_names"]), ("anthropic", ["Alex", "Alex Rivera"]))
        self.put(my_label="Alex")
        self.assertEqual(json.loads(config.CONFIG_PATH.read_text())["llm_model"], "claude-opus-5-5")
        self.assertEqual(config.CONFIG_PATH.stat().st_mode & 0o777, 0o600)

    def test_validation_rejects_unsafe_values(self):
        for bad in ({"llm_base_url": "http://evil.example.com"}, {"nova_base_url": "http://x"}, {"llm_provider": "nope"},
                    {"zoom_transcript_view": "x; drop table y"}, {"ics_url": "file:///etc/passwd"},
                    {"llm_features": {"not_a_feature": {"provider": "openai"}}}, {"unknown_key": 1}, {"audio_retention_days": -1}):
            with self.subTest(bad=bad):
                self.assertEqual(self.put(**bad).status_code, 422)
        self.assertEqual(self.put(llm_base_url="http://127.0.0.1:11434").status_code, 200)

    def test_secrets_are_write_only(self):
        self.put(ics_url="webcal://calendar.example.com/private-abc/basic.ics")
        body = self.client.get("/api/settings").json()
        self.assertNotIn("private-abc", json.dumps(body))
        self.assertTrue(body["secrets"]["ics_url"])
        self.assertTrue(config.load()["ics_url"].startswith("https://"))
        r = self.client.put("/api/settings/ai-key", json={"provider": "openai", "key": "sk-secret-value"})
        self.assertEqual(r.json(), {"provider": "openai", "has_key": True})
        self.assertEqual(self.secrets["llm-openai"], "sk-secret-value")
        self.assertNotIn("sk-secret-value", json.dumps(self.client.get("/api/settings").json()))
        self.client.put("/api/settings/ai-key", json={"provider": "openai", "key": ""})
        self.assertNotIn("llm-openai", self.secrets)
        self.assertEqual(self.client.put("/api/settings/ai-key", json={"provider": "snowflake", "key": "x"}).status_code, 400)

    def test_provider_test_reports_errors_without_details(self):
        with mock.patch.object(llm, "test", side_effect=llm.LLMError("OpenAI error HTTP 404")):
            r = self.client.post("/api/settings/ai-test", json={"provider": "openai", "model": "m"})
        self.assertEqual(r.json(), {"ok": False, "error": "OpenAI error HTTP 404"})
        with mock.patch.object(llm, "test", side_effect=RuntimeError("PRIVATE connector text")):
            r = self.client.post("/api/settings/ai-test", json={"provider": "openai", "model": "m"})
        self.assertNotIn("PRIVATE", r.text)

    def test_integrations_and_presets(self):
        r = self.client.put("/api/settings/integrations/slack", json={"type": "mcp", "client_id": "A1.B2", "client_secret": "shh"})
        self.assertEqual(r.json()["slack"]["url"], "https://mcp.slack.com/mcp")
        self.assertEqual(self.secrets["mcp-slack-client-secret"], "shh")
        self.assertNotIn("shh", r.text)
        self.assertEqual(self.client.put("/api/settings/integrations/slack", json={"type": "google"}).status_code, 400)
        self.assertEqual(self.client.put("/api/settings/integrations/zoom", json={"type": "mcp", "url": "http://x"}).status_code, 400)
        self.assertEqual(self.client.put("/api/settings/integrations/fax", json={"type": "none"}).status_code, 404)
        r = self.client.put("/api/settings/google-client", json={"client_id": "1-a.apps.googleusercontent.com", "client_secret": "gs"})
        self.assertTrue(r.json()["google_client"])
        self.assertEqual(google.client()["client_secret"], "gs")

    def test_snowflake_sign_in_only_when_needed(self):
        self.put(llm_provider="snowflake")
        self.assertNotIn("not_needed", self.client.get("/api/signin/status").json()["snowflake"])
        self.put(llm_provider="ollama", llm_model="qwen3:32b", embed_provider="none")
        self.assertTrue(self.client.get("/api/signin/status").json()["snowflake"]["not_needed"])
        self.put(zoom_transcript_view="DB.S.V")
        self.assertNotIn("not_needed", self.client.get("/api/signin/status").json()["snowflake"])

    def test_cross_origin_writes_blocked(self):
        r = self.client.put("/api/settings", json={"values": {"my_label": "x"}}, headers={"Origin": "https://evil.test"})
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
