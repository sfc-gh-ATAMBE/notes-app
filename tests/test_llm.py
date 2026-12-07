"""Provider layer: routing, request/response shapes per adapter (mocked HTTP), key handling.

No network, Keychain or Snowflake access: requests and vault are patched.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mn import config, llm, snow
from mn.llm import base
from mn.llm.anthropic import Anthropic
from mn.llm.gemini import Gemini
from mn.llm.ollama import Ollama
from mn.llm.openai_compat import OpenAICompatible

TOOL = {"name": "lookup", "description": "Find a thing.",
        "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}
CONVO = [{"role": "system", "content": "Be brief."},
         {"role": "user", "content": "Find x"},
         {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "lookup", "arguments": {"q": "x"}}]},
         {"role": "tool", "tool_call_id": "c1", "name": "lookup", "content": "{\"found\": true}"}]


class Response:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload


class Recorder:
    def __init__(self, payload, status=200):
        self.calls, self.payload, self.status = [], payload, status

    def __call__(self, method, url, headers=None, json=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        return Response(self.payload, self.status)


class ConfigCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        patches = [mock.patch.object(config, "DATA_DIR", root), mock.patch.object(config, "CONFIG_PATH", root / "config.json"),
                   mock.patch.object(llm.vault, "get", return_value=None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        llm.reset()

    def configure(self, **values):
        config.CONFIG_PATH.write_text(json.dumps(values))


class RoutingTest(ConfigCase):
    def test_default_is_snowflake_and_uses_existing_session_contract(self):
        with mock.patch.object(snow, "complete_existing", return_value="hi") as existing:
            self.assertEqual(llm.feature("summaries").complete_existing("p", max_tokens=5), "hi")
        existing.assert_called_once_with("p", max_tokens=5)
        with mock.patch.object(snow, "has_session", return_value=False):
            self.assertFalse(llm.ready("summaries"))

    def test_feature_override_switches_provider_and_model(self):
        self.configure(llm_provider="snowflake", llm_model="claude-sonnet-4-5",
                       llm_features={"chat": {"provider": "anthropic", "model": "claude-opus-5-5"}})
        self.assertEqual(llm.settings_for("chat"), {"provider": "anthropic", "model": "claude-opus-5-5", "base_url": ""})
        self.assertEqual(llm.settings_for("summaries")["provider"], "snowflake")

    def test_missing_key_waits_like_signed_out(self):
        self.configure(llm_provider="openai", llm_model="gpt-6.2")
        self.assertFalse(llm.ready("summaries"))
        with self.assertRaises(snow.SessionRequired):  # background jobs already wait on this
            llm.complete_existing("p", feature="summaries")

    def test_key_from_environment(self):
        self.configure(llm_provider="xai", llm_model="grok-4.7")
        with mock.patch.dict("os.environ", {"XAI_API_KEY": "k"}):
            llm.reset()
            self.assertTrue(llm.ready())

    def test_set_key_rejects_unknown_provider(self):
        with self.assertRaises(ValueError):
            llm.set_key("not-a-provider", "k")

    def test_catalog_never_contains_keys(self):
        with mock.patch.object(llm.vault, "get", return_value="secret-value"):
            llm.reset()
            dumped = json.dumps(llm.catalog())
        self.assertNotIn("secret-value", dumped)
        self.assertIn('"has_key": true', dumped)

    def test_embeddings_follow_provider_or_off(self):
        self.configure(llm_provider="anthropic", llm_model="m")
        self.assertEqual(llm.embed_model_id(), "")  # Claude has no embeddings: keyword search only
        self.configure(llm_provider="anthropic", llm_model="m", embed_provider="openai")
        self.assertEqual(llm.embed_model_id(), "openai:text-embedding-3-large")
        self.configure()
        self.assertEqual(llm.embed_model_id(), "snowflake-arctic-embed-l-v2.0")  # unchanged vector space


class AdapterShapeTest(unittest.TestCase):
    def run_chat(self, provider, payload):
        rec = Recorder(payload)
        with mock.patch("requests.request", rec):
            out = provider.chat(CONVO, tools=[TOOL], max_tokens=50)
        return rec.calls[0], out

    def test_openai_compatible(self):
        call, out = self.run_chat(OpenAICompatible(preset="deepseek", model="deepseek-chat", api_key="k"), {
            "choices": [{"message": {"content": None, "tool_calls": [
                {"id": "t1", "function": {"name": "lookup", "arguments": "{\"q\": \"y\"}"}}]}}]})
        self.assertEqual(call["url"], "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(call["headers"]["Authorization"], "Bearer k")
        self.assertEqual(call["json"]["messages"][2]["tool_calls"][0]["function"]["arguments"], "{\"q\": \"x\"}")
        self.assertEqual(call["json"]["messages"][3], {"role": "tool", "tool_call_id": "c1", "content": "{\"found\": true}"})
        self.assertEqual(out["tool_calls"], [{"id": "t1", "name": "lookup", "arguments": {"q": "y"}}])

    def test_openai_uses_completion_tokens(self):
        call, _ = self.run_chat(OpenAICompatible(preset="openai", model="gpt-6.2", api_key="k"),
                                {"choices": [{"message": {"content": "ok"}}]})
        self.assertEqual(call["json"]["max_completion_tokens"], 50)
        self.assertNotIn("temperature", call["json"])

    def test_local_openai_compatible_needs_no_key(self):
        p = OpenAICompatible(preset="custom", model="m", base_url="http://127.0.0.1:1234/v1")
        self.assertTrue(p.ready())

    def test_anthropic(self):
        call, out = self.run_chat(Anthropic(model="claude-opus-5-5", api_key="k"), {"content": [
            {"type": "text", "text": "Done"}, {"type": "tool_use", "id": "u1", "name": "lookup", "input": {"q": "z"}}]})
        body = call["json"]
        self.assertEqual(call["headers"]["x-api-key"], "k")
        self.assertEqual(body["system"], "Be brief.")
        self.assertEqual(body["tools"][0]["input_schema"], TOOL["parameters"])
        self.assertEqual(body["messages"][1]["content"][0]["type"], "tool_use")
        self.assertEqual(body["messages"][2]["content"][0], {"type": "tool_result", "tool_use_id": "c1",
                                                            "content": "{\"found\": true}"})
        self.assertEqual(out, {"text": "Done", "tool_calls": [{"id": "u1", "name": "lookup", "arguments": {"q": "z"}}]})

    def test_gemini(self):
        call, out = self.run_chat(Gemini(model="gemini-4-neon", api_key="k"), {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "lookup", "args": {"q": "g"}}}]}}]})
        self.assertTrue(call["url"].endswith("/models/gemini-4-neon:generateContent"))
        self.assertEqual(call["headers"]["x-goog-api-key"], "k")
        self.assertEqual(call["json"]["contents"][1]["parts"][0]["functionCall"]["name"], "lookup")
        self.assertEqual(call["json"]["contents"][2]["parts"][0]["functionResponse"]["response"], {"result": {"found": True}})
        self.assertEqual(out["tool_calls"][0]["arguments"], {"q": "g"})

    def test_ollama(self):
        call, out = self.run_chat(Ollama(model="qwen3:32b"), {"message": {"content": "", "tool_calls": [
            {"function": {"name": "lookup", "arguments": {"q": "o"}}}]}})
        self.assertEqual(call["url"], "http://127.0.0.1:11434/api/chat")
        self.assertFalse(call["json"]["stream"])
        self.assertEqual(out["tool_calls"][0]["arguments"], {"q": "o"})

    def test_errors_never_include_response_body(self):
        rec = Recorder({"error": {"type": "invalid_request", "message": "PRIVATE PROMPT ECHO"}}, status=400)
        with mock.patch("requests.request", rec), self.assertRaises(base.LLMError) as ctx:
            OpenAICompatible(preset="openai", model="m", api_key="k").chat(CONVO)
        self.assertNotIn("PRIVATE", str(ctx.exception))
        rec = Recorder({}, status=401)
        with mock.patch("requests.request", rec), self.assertRaises(base.NotConfigured):
            Anthropic(model="m", api_key="bad").chat(CONVO)

    def test_embeddings_order(self):
        rec = Recorder({"data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]})
        with mock.patch("requests.request", rec):
            self.assertEqual(OpenAICompatible(preset="openai", model="m", api_key="k").embed(["a", "b"]), [[1, 0], [0, 1]])


if __name__ == "__main__":
    unittest.main()
