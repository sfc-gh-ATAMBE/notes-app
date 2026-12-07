"""Snowflake Cortex through the signed-in Snowflake session (AI_COMPLETE / AI_EMBED).

Keeps the app's original behaviour: background work only uses an already-open session
(never opens an SSO browser) and shares one query slot in which chat has priority.
The snow functions are looked up at call time so tests can patch them.
"""
import json

from .base import Provider


class Cortex(Provider):
    id, label = "snowflake", "Snowflake Cortex"
    needs_key = False
    supports_tools = False   # AI_COMPLETE has no tool schema; the agent uses the JSON-action protocol
    supports_embeddings = True
    session_based = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self.embed_model = self.embed_model or "snowflake-arctic-embed-l-v2.0"

    def ready(self):
        from .. import snow
        return snow.has_session()

    def complete(self, prompt, *, max_tokens=8192, timeout=None, existing_session_only=True,
                 slot_wait=None, priority=False):
        from .. import config, snow
        # Forward only what the caller set, as keywords, exactly like the original snow calls
        # (snow already defaults to llm_model).
        kw = {"max_tokens": max_tokens}
        if self.model and self.model != config.peek().get("llm_model"):
            kw["model"] = self.model
        if existing_session_only:
            kw.update({k: v for k, v in (("timeout", timeout), ("slot_wait", slot_wait)) if v is not None})
            if priority:
                kw["priority"] = True
            return snow.complete_existing(prompt, **kw)
        return snow.complete(prompt, **kw)

    def chat(self, messages, *, tools=None, max_tokens=8192, temperature=0.2, timeout=None, priority=False):
        lines = []
        for m in messages:
            if m["role"] == "tool":
                lines.append(f"TOOL RESULT ({m.get('name', '')}):\n{m['content']}")
            elif m.get("tool_calls"):
                lines.append("ASSISTANT:\n" + json.dumps({"tool_calls": m["tool_calls"]}))
            else:
                lines.append(f"{m['role'].upper()}:\n{m['content']}")
        return {"text": self.complete("\n\n".join(lines), max_tokens=max_tokens, timeout=timeout, priority=priority),
                "tool_calls": []}

    def embed(self, texts, *, timeout=60, slot_wait=5):
        from .. import search_index
        return search_index.snowflake_embed(texts, self.embed_model, timeout=timeout, slot_wait=slot_wait)

    def list_models(self):
        from .. import config, snow
        with snow._lock:
            conn = snow._conns.get(config.peek()["snowflake_role"])
        if conn is None or conn.is_closed():
            return []
        rows = snow._query_existing(conn, "show models in snowflake.models", [], timeout=20)
        return sorted({str(r[1]).lower() for r in rows if len(r) > 1})
