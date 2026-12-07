"""OpenAI Chat Completions API: OpenAI plus every compatible host (xAI Grok, DeepSeek,
Moonshot Kimi, Z.ai GLM, Alibaba Qwen, Mistral, OpenRouter, Groq, Together, LM Studio,
vLLM, Azure-style gateways...)."""
import json

from .base import Provider, http_json, parse_args

# id -> (label, base URL, embeddings model or "")
PRESETS = {
    "openai": ("OpenAI", "https://api.openai.com/v1", "text-embedding-3-large"),
    "xai": ("xAI Grok", "https://api.x.ai/v1", ""),
    "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", ""),
    "moonshot": ("Moonshot Kimi", "https://api.moonshot.ai/v1", ""),
    "zhipu": ("Z.ai GLM", "https://api.z.ai/api/paas/v4", "embedding-3"),
    "qwen": ("Alibaba Qwen", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "text-embedding-v4"),
    "mistral": ("Mistral", "https://api.mistral.ai/v1", "mistral-embed"),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", ""),
    "groq": ("Groq", "https://api.groq.com/openai/v1", ""),
    "together": ("Together AI", "https://api.together.xyz/v1", ""),
    "custom": ("OpenAI-compatible (custom URL)", "", ""),
}


class OpenAICompatible(Provider):
    def __init__(self, preset="openai", **kw):
        label, base, embed = PRESETS.get(preset, PRESETS["custom"])
        self.id, self.label, self.default_base_url = preset, label, base
        super().__init__(**kw)
        self.embed_model = self.embed_model or embed
        self.supports_embeddings = bool(self.embed_model)
        # Local OpenAI-compatible servers (LM Studio, vLLM) usually need no key.
        self.needs_key = not self.base_url.startswith(("http://127.0.0.1", "http://localhost"))

    def _headers(self):
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        if self.id == "openrouter":
            h.update({"X-Title": "Meeting Notes"})
        return h

    @staticmethod
    def _messages(messages):
        out = []
        for m in messages:
            if m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            elif m.get("tool_calls"):
                out.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}} for c in m["tool_calls"]]})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def chat(self, messages, *, tools=None, max_tokens=8192, temperature=0.2, timeout=None):
        self.require()
        body = {"model": self.model, "messages": self._messages(messages)}
        if self.id == "openai":
            # Current OpenAI models (incl. reasoning ones) take max_completion_tokens and fixed temperature.
            body["max_completion_tokens"] = max_tokens
        else:
            body.update(max_tokens=max_tokens, temperature=temperature)
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        data = http_json("POST", f"{self.base_url}/chat/completions", headers=self._headers(), body=body,
                         timeout=timeout, label=self.label)
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        calls = [{"id": c.get("id") or f"call_{i}", "name": c["function"]["name"],
                  "arguments": parse_args(c["function"].get("arguments"))}
                 for i, c in enumerate(msg.get("tool_calls") or []) if c.get("function")]
        return {"text": msg.get("content") or "", "tool_calls": calls}

    def embed(self, texts, *, timeout=60):
        self.require()
        data = http_json("POST", f"{self.base_url}/embeddings", headers=self._headers(),
                         body={"model": self.embed_model, "input": list(texts)}, timeout=timeout, label=self.label)
        rows = sorted(data.get("data") or [], key=lambda r: r.get("index", 0))
        return [r["embedding"] for r in rows]

    def list_models(self):
        data = http_json("GET", f"{self.base_url}/models", headers=self._headers(), timeout=20, label=self.label)
        return sorted(m["id"] for m in data.get("data") or [] if m.get("id"))
