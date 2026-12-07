"""Anthropic Messages API (Claude) with native tool use."""
from .base import Provider, http_json

VERSION = "2023-06-01"


class Anthropic(Provider):
    id, label = "anthropic", "Anthropic Claude"
    default_base_url = "https://api.anthropic.com/v1"

    def _headers(self):
        return {"x-api-key": self.api_key or "", "anthropic-version": VERSION, "content-type": "application/json"}

    @staticmethod
    def _convert(messages):
        system, out = [], []
        for m in messages:
            if m["role"] == "system":
                system.append(m["content"])
            elif m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            elif m.get("tool_calls"):
                blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]}
                           for c in m["tool_calls"]]
                out.append({"role": "assistant", "content": blocks})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return "\n\n".join(system), out

    def chat(self, messages, *, tools=None, max_tokens=8192, temperature=0.2, timeout=None):
        self.require()
        system, msgs = self._convert(messages)
        body = {"model": self.model, "max_tokens": max_tokens, "temperature": temperature, "messages": msgs}
        if system:
            body["system"] = system
        if tools:
            body["tools"] = [{"name": t["name"], "description": t.get("description", ""),
                              "input_schema": t.get("parameters") or {"type": "object", "properties": {}}}
                             for t in tools]
        data = http_json("POST", f"{self.base_url}/messages", headers=self._headers(), body=body,
                         timeout=timeout, label=self.label)
        blocks = data.get("content") or []
        return {"text": "".join(b.get("text", "") for b in blocks if b.get("type") == "text"),
                "tool_calls": [{"id": b["id"], "name": b["name"], "arguments": b.get("input") or {}}
                               for b in blocks if b.get("type") == "tool_use"]}

    def list_models(self):
        data = http_json("GET", f"{self.base_url}/models?limit=100", headers=self._headers(), timeout=20,
                         label=self.label)
        return sorted(m["id"] for m in data.get("data") or [] if m.get("id"))
