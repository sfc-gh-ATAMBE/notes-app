"""Ollama: open-weight models (Qwen, DeepSeek, GLM, Llama, gpt-oss...) running locally, no key."""
from .base import Provider, http_json, parse_args


class Ollama(Provider):
    id, label = "ollama", "Ollama (local)"
    default_base_url = "http://127.0.0.1:11434"
    needs_key = False
    supports_embeddings = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self.embed_model = self.embed_model or "nomic-embed-text"

    @staticmethod
    def _messages(messages):
        out = []
        for m in messages:
            if m["role"] == "tool":
                out.append({"role": "tool", "content": m["content"], "tool_name": m.get("name", "")})
            elif m.get("tool_calls"):
                out.append({"role": "assistant", "content": m.get("content") or "",
                            "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}}
                                           for c in m["tool_calls"]]})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def chat(self, messages, *, tools=None, max_tokens=8192, temperature=0.2, timeout=None):
        self.require()
        body = {"model": self.model, "messages": self._messages(messages), "stream": False,
                "options": {"temperature": temperature, "num_predict": max_tokens}}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        data = http_json("POST", f"{self.base_url}/api/chat", body=body, timeout=timeout, label=self.label)
        msg = data.get("message") or {}
        calls = [{"id": f"call_{i}", "name": c["function"]["name"], "arguments": parse_args(c["function"].get("arguments"))}
                 for i, c in enumerate(msg.get("tool_calls") or []) if c.get("function")]
        return {"text": msg.get("content") or "", "tool_calls": calls}

    def embed(self, texts, *, timeout=60):
        data = http_json("POST", f"{self.base_url}/api/embed", body={"model": self.embed_model, "input": list(texts)},
                         timeout=timeout, label=self.label)
        return data.get("embeddings") or []

    def list_models(self):
        data = http_json("GET", f"{self.base_url}/api/tags", timeout=10, label=self.label)
        return sorted(m["name"] for m in data.get("models") or [] if m.get("name"))
