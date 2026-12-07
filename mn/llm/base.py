"""Provider-neutral interface shared by every LLM adapter."""
import json


from ..snow import SessionRequired


class LLMError(RuntimeError):
    """A provider call failed. Messages never include prompts, keys or response bodies."""


class NotConfigured(LLMError, SessionRequired):
    """The chosen provider is missing an API key, base URL or model.

    Subclasses SessionRequired so background jobs wait for the user exactly as they do
    when signed out of Snowflake, instead of failing."""


class Provider:
    id = ""
    label = ""
    needs_key = True
    supports_tools = True
    supports_embeddings = False
    default_base_url = ""

    def __init__(self, model="", base_url="", api_key=None, embed_model=""):
        self.model = model
        self.base_url = (base_url or self.default_base_url).rstrip("/")
        self.api_key = api_key
        self.embed_model = embed_model

    # Subclasses implement these.
    def chat(self, messages, *, tools=None, max_tokens=8192, temperature=0.2, timeout=None):
        """messages: [{'role': 'system'|'user'|'assistant'|'tool', 'content': str, ...}].
        Assistant turns may carry 'tool_calls'; tool turns carry 'tool_call_id' and 'name'.
        Returns {'text': str, 'tool_calls': [{'id', 'name', 'arguments': dict}]}."""
        raise NotImplementedError

    def embed(self, texts, *, timeout=60):
        raise LLMError(f"{self.label} does not provide embeddings")

    def list_models(self):
        return []

    # Shared behaviour.
    def ready(self):
        return bool(self.model) and (bool(self.api_key) or not self.needs_key)

    def require(self):
        if not self.model:
            raise NotConfigured(f"Choose a model for {self.label} in Settings")
        if self.needs_key and not self.api_key:
            raise NotConfigured(f"Add your {self.label} API key in Settings")

    def complete(self, prompt, *, max_tokens=8192, timeout=None, **_):
        self.require()
        return self.chat([{"role": "user", "content": prompt}], max_tokens=max_tokens, timeout=timeout)["text"]


def http_json(method, url, *, headers=None, body=None, timeout=None, label="provider"):
    """One JSON request; errors carry only status codes, never bodies (they can echo prompts)."""
    import requests
    try:
        r = requests.request(method, url, headers=headers or {}, json=body, timeout=timeout or 300)
    except requests.RequestException as exc:
        raise LLMError(f"{label} unreachable ({type(exc).__name__})") from None
    if r.status_code in (401, 403):
        raise NotConfigured(f"{label} rejected the API key (HTTP {r.status_code})")
    if r.status_code >= 400:
        code = ""
        try:
            err = r.json().get("error")
            code = (err.get("type") or err.get("code") or "") if isinstance(err, dict) else ""
        except ValueError:
            pass
        raise LLMError(f"{label} error HTTP {r.status_code}{' ' + str(code) if code else ''}")
    try:
        return r.json()
    except ValueError:
        raise LLMError(f"{label} returned a non-JSON response") from None


def parse_args(raw):
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {"_raw": raw}
    return value if isinstance(value, dict) else {"_value": value}
