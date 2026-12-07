"""Google Gemini API (generateContent) with function calling and embeddings."""
import json

from .base import Provider, http_json


class Gemini(Provider):
    id, label = "gemini", "Google Gemini"
    default_base_url = "https://generativelanguage.googleapis.com/v1beta"
    supports_embeddings = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self.embed_model = self.embed_model or "gemini-embedding-001"

    def _headers(self):
        return {"x-goog-api-key": self.api_key or "", "Content-Type": "application/json"}

    @staticmethod
    def _convert(messages):
        system, contents = [], []
        for m in messages:
            if m["role"] == "system":
                system.append(m["content"])
            elif m["role"] == "tool":
                try:
                    payload = json.loads(m["content"])
                except ValueError:
                    payload = m["content"]
                part = {"functionResponse": {"name": m["name"], "response": {"result": payload}}}
                if contents and contents[-1]["role"] == "user" and "functionResponse" in contents[-1]["parts"][-1]:
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
            elif m.get("tool_calls"):
                parts = [{"text": m["content"]}] if m.get("content") else []
                parts += [{"functionCall": {"name": c["name"], "args": c["arguments"]}} for c in m["tool_calls"]]
                contents.append({"role": "model", "parts": parts})
            else:
                contents.append({"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]})
        return "\n\n".join(system), contents

    def chat(self, messages, *, tools=None, max_tokens=8192, temperature=0.2, timeout=None):
        self.require()
        system, contents = self._convert(messages)
        body = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens, "temperature": temperature}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [{"functionDeclarations": [
                {"name": t["name"], "description": t.get("description", ""), "parameters": t.get("parameters")}
                for t in tools]}]
        data = http_json("POST", f"{self.base_url}/models/{self.model}:generateContent", headers=self._headers(),
                         body=body, timeout=timeout, label=self.label)
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        calls = [{"id": f"call_{i}", "name": p["functionCall"]["name"], "arguments": p["functionCall"].get("args") or {}}
                 for i, p in enumerate(parts) if "functionCall" in p]
        return {"text": "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought")),
                "tool_calls": calls}

    def embed(self, texts, *, timeout=60):
        self.require()
        model = f"models/{self.embed_model}"
        data = http_json("POST", f"{self.base_url}/{model}:batchEmbedContents", headers=self._headers(),
                         body={"requests": [{"model": model, "content": {"parts": [{"text": t}]}} for t in texts]},
                         timeout=timeout, label=self.label)
        return [e["values"] for e in data.get("embeddings") or []]

    def list_models(self):
        data = http_json("GET", f"{self.base_url}/models?pageSize=200", headers=self._headers(), timeout=20,
                         label=self.label)
        return sorted(m["name"].removeprefix("models/") for m in data.get("models") or []
                      if "generateContent" in (m.get("supportedGenerationMethods") or []))
