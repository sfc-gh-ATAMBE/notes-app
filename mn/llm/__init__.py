"""One place every AI feature goes through, so the model behind them can be swapped in Settings.

    from mn import llm
    text = llm.complete(prompt, feature="summaries")
    reply = llm.chat(messages, tools=TOOLS, feature="tasks")
    vecs = llm.embed_texts(texts)

Settings (config.json):
  llm_provider    snowflake | anthropic | openai | gemini | ollama | xai | deepseek | moonshot |
                  zhipu | qwen | mistral | openrouter | groq | together | custom
  llm_model       model ID for that provider
  llm_base_url    optional override (required for "custom"; e.g. an Azure or vLLM gateway)
  llm_features    per-feature overrides: {"chat": {"provider": "anthropic", "model": "..."}}
  embed_provider  "" (same as llm_provider when it has embeddings), "none", or a provider id
  embed_model     optional embeddings model override
API keys live in the macOS Keychain (service meeting-notes-llm-<provider>) or the provider's
usual environment variable; never in config.json.
"""
import json
import threading
import time
from pathlib import Path

from .. import config, vault
from .base import LLMError, NotConfigured, Provider

FEATURES = {
    "summaries": "Meeting summaries, titles and Q&A",
    "chat": "Chat and document drafting",
    "knowledge": "Knowledge graph, workstream overviews and name resolution",
    "todos": "TODO extraction and task planning",
    "prep": "Meeting prep briefs",
    "tasks": "Task execution agent",
    "capture": "Web page navigation during URL capture",
}
ENV_KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY",
            "xai": "XAI_API_KEY", "deepseek": "DEEPSEEK_API_KEY", "moonshot": "MOONSHOT_API_KEY",
            "zhipu": "ZAI_API_KEY", "qwen": "DASHSCOPE_API_KEY", "mistral": "MISTRAL_API_KEY",
            "openrouter": "OPENROUTER_API_KEY", "groq": "GROQ_API_KEY", "together": "TOGETHER_API_KEY",
            "custom": "MN_LLM_API_KEY"}
CATALOG = json.loads((Path(__file__).with_name("catalog.json")).read_text())
_keys, _keys_lock, KEY_TTL = {}, threading.Lock(), 60.0


def provider_ids():
    from .openai_compat import PRESETS
    return ["snowflake", "anthropic", "gemini", "ollama", *PRESETS]


def _key(pid):
    import os
    if pid in ("snowflake", "ollama"):
        return None
    with _keys_lock:
        hit = _keys.get(pid)
        if hit and time.time() - hit[1] < KEY_TTL:
            return hit[0]
    value = vault.get(f"llm-{pid}") or os.environ.get(ENV_KEYS.get(pid, "")) or None
    with _keys_lock:
        _keys[pid] = (value, time.time())
    return value


def set_key(pid, value):
    """Store (or clear, with an empty value) a provider API key in the Keychain."""
    if pid not in provider_ids() or pid in ("snowflake", "ollama"):
        raise ValueError("unknown provider")
    if value:
        vault.put(f"llm-{pid}", value)
    else:
        vault.delete(f"llm-{pid}")
    reset()


def has_key(pid):
    return bool(_key(pid))


def reset():
    with _keys_lock:
        _keys.clear()


def build(pid, model="", base_url="", embed_model=""):
    kw = dict(model=model, base_url=base_url, api_key=_key(pid), embed_model=embed_model)
    if pid == "snowflake":
        from .cortex import Cortex
        return Cortex(**kw)
    if pid == "anthropic":
        from .anthropic import Anthropic
        return Anthropic(**kw)
    if pid == "gemini":
        from .gemini import Gemini
        return Gemini(**kw)
    if pid == "ollama":
        from .ollama import Ollama
        return Ollama(**kw)
    from .openai_compat import PRESETS, OpenAICompatible
    if pid in PRESETS:
        return OpenAICompatible(preset=pid, **kw)
    raise NotConfigured(f"Unknown AI provider '{pid}'")


def settings_for(feature=None, cfg=None):
    cfg = cfg or config.peek()
    base = {"provider": cfg.get("llm_provider") or "snowflake", "model": cfg.get("llm_model") or "",
            "base_url": cfg.get("llm_base_url") or ""}
    override = (cfg.get("llm_features") or {}).get(feature or "") or {}
    if override.get("provider") and override["provider"] != base["provider"]:
        base = {"provider": override["provider"], "model": "", "base_url": ""}
    return {**base, **{k: v for k, v in override.items() if v and k in ("model", "base_url")}}


def provider(feature=None) -> Provider:
    s = settings_for(feature)
    return build(s["provider"], s["model"], s["base_url"])


def ready(feature=None):
    """Can background work call the model now, without asking the user to sign in?"""
    try:
        return provider(feature).ready()
    except LLMError:
        return False


def complete(prompt, model=None, max_tokens=8192, *, feature=None, timeout=None, slot_wait=None,
             priority=False, existing_session_only=True):
    p = provider(feature)
    if model:
        p.model = model
    if getattr(p, "session_based", False):
        return p.complete(prompt, max_tokens=max_tokens, timeout=timeout, slot_wait=slot_wait, priority=priority,
                          existing_session_only=existing_session_only)
    return p.complete(prompt, max_tokens=max_tokens, timeout=timeout)


def complete_existing(prompt, model=None, max_tokens=8192, **kw):
    """Background-safe completion: never opens a sign-in prompt (same contract as snow.complete_existing)."""
    return complete(prompt, model, max_tokens, existing_session_only=True, **kw)


def chat(messages, *, tools=None, feature="tasks", max_tokens=8192, timeout=None):
    p = provider(feature)
    return p.chat(messages, tools=tools if p.supports_tools else None, max_tokens=max_tokens, timeout=timeout)


def supports_tools(feature="tasks"):
    try:
        return provider(feature).supports_tools
    except LLMError:
        return False


class _Feature:
    """llm.feature("summaries").complete_existing(prompt, ...) -- call sites name their feature once."""

    def __init__(self, name):
        self.name = name

    def complete(self, prompt, model=None, max_tokens=8192, **kw):
        # Interactive: may open a Snowflake sign-in (like snow.complete).
        kw.setdefault("existing_session_only", False)
        return complete(prompt, model, max_tokens, feature=self.name, **kw)

    def complete_existing(self, prompt, model=None, max_tokens=8192, **kw):
        return complete(prompt, model, max_tokens, feature=self.name, existing_session_only=True, **kw)

    def ready(self):
        return ready(self.name)


def feature(name):
    return _Feature(name)


# ---------------------------------------------------------------- embeddings

def _embedder(cfg=None):
    cfg = cfg or config.peek()
    pid = cfg.get("embed_provider") or ""
    if pid == "none":
        return None
    s = settings_for(None, cfg)
    if not pid:
        pid = s["provider"]
    p = build(pid, s["model"] if pid == s["provider"] else "", s["base_url"] if pid == s["provider"] else "",
              cfg.get("embed_model") or "")
    return p if p.supports_embeddings else None


def embed_model_id():
    """Identifies the vector space; chunks are re-embedded when it changes."""
    p = _embedder()
    if p is None:
        return ""
    return p.embed_model if p.id == "snowflake" else f"{p.id}:{p.embed_model}"


def embed_ready():
    p = _embedder()
    if p is None:
        return False
    return p.ready() if p.id == "snowflake" else (bool(p.api_key) or not p.needs_key)


def embed_texts(texts, *, timeout=60, slot_wait=5):
    p = _embedder()
    if p is None:
        raise NotConfigured("Semantic search is off (no embeddings provider)")
    if p.id == "snowflake":
        return p.embed(texts, timeout=timeout, slot_wait=slot_wait)
    return p.embed(texts, timeout=timeout)


# ---------------------------------------------------------------- settings helpers

def uses_snowflake(cfg=None):
    """Does any configured feature need a Snowflake session?"""
    cfg = cfg or config.peek()
    providers = {settings_for(f, cfg)["provider"] for f in [None, *FEATURES]}
    embed = cfg.get("embed_provider") or settings_for(None, cfg)["provider"]
    return ("snowflake" in providers or embed == "snowflake" or bool(cfg.get("zoom_transcript_view"))
            or bool(cfg.get("employee_directory_table")) or cfg.get("task_backend") == "cortex_acp")


def describe():
    s = settings_for()
    try:
        label = build(s["provider"]).label
    except LLMError:
        label = s["provider"]
    return f"{label} / {s['model'] or 'no model chosen'}"


def catalog():
    out = []
    for pid in provider_ids():
        p = build(pid)
        out.append({"id": pid, "label": p.label, "needs_key": p.needs_key, "has_key": has_key(pid),
                    "default_base_url": p.default_base_url, "supports_tools": p.supports_tools,
                    "supports_embeddings": p.supports_embeddings, "default_embed_model": p.embed_model,
                    "suggested_models": CATALOG.get(pid, [])})
    return out


def list_models(pid, base_url=""):
    return build(pid, base_url=base_url).list_models()


def test(pid, model, base_url=""):
    """One tiny round trip plus a tool-call probe. Returns a dict safe to show in the UI."""
    p = build(pid, model, base_url)
    started = time.time()
    if getattr(p, "session_based", False):
        text = p.complete("Reply with exactly: OK", max_tokens=16, existing_session_only=False)
    else:
        text = p.chat([{"role": "user", "content": "Reply with exactly: OK"}], max_tokens=16)["text"]
    result = {"ok": "ok" in (text or "").lower(), "reply": (text or "")[:40],
              "latency_ms": int((time.time() - started) * 1000), "tools": None}
    if p.supports_tools:
        probe = {"name": "get_time", "description": "Return the current time.",
                 "parameters": {"type": "object", "properties": {}, "required": []}}
        reply = p.chat([{"role": "user", "content": "Call the get_time tool."}], tools=[probe], max_tokens=64)
        result["tools"] = any(c["name"] == "get_time" for c in reply["tool_calls"])
    return result


__all__ = ["LLMError", "NotConfigured", "FEATURES", "complete", "complete_existing", "chat", "embed_texts",
           "ready", "provider", "describe", "catalog", "test", "list_models", "set_key", "reset"]
