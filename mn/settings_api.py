"""Settings page API: AI provider, integrations, identity, recording and advanced options.

Secrets (API keys, OAuth client secrets, the private calendar address) are write-only:
reads return whether they are set, never their values. Everything is validated before it
reaches config.json, which is written atomically (0600).
"""
import json
import re
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import config, google, integrations, llm, snow

router = APIRouter()
SECRET_FIELDS = {"ics_url"}
URL_LOCAL = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d{1,5})?(/.*)?$")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


def _https_or_local(value):
    if value and not (value.startswith("https://") or URL_LOCAL.match(value)):
        raise ValueError("must be an https:// URL (or http://127.0.0.1 / localhost for local servers)")
    return value


class FeatureOverride(Strict):
    provider: str = Field(default="", max_length=40)
    model: str = Field(default="", max_length=200)


class Values(Strict):
    """Every user-editable setting; omitted fields are left unchanged."""
    my_names: list[str] | None = Field(default=None, max_length=10)
    my_email: str | None = Field(default=None, max_length=320)
    my_label: str | None = Field(default=None, max_length=80)
    workstreams: list[str] | None = Field(default=None, max_length=50)
    ics_url: str | None = Field(default=None, max_length=2000)
    office_location: str | None = Field(default=None, max_length=200)
    llm_provider: str | None = Field(default=None, max_length=40)
    llm_model: str | None = Field(default=None, max_length=200)
    llm_base_url: str | None = Field(default=None, max_length=500)
    llm_features: dict[str, FeatureOverride] | None = None
    embed_provider: str | None = Field(default=None, max_length=40)
    embed_model: str | None = Field(default=None, max_length=200)
    task_backend: Literal["native", "cortex_acp"] | None = None
    whisper_model: str | None = Field(default=None, max_length=200)
    whisper_language: str | None = Field(default=None, max_length=10)
    live_transcription: bool | None = None
    remind_minutes_before: int | None = Field(default=None, ge=0, le=60)
    audio_retention_days: int | None = Field(default=None, ge=0, le=365)
    stop_when_call_ends: bool | None = None
    snowflake_connection: str | None = Field(default=None, max_length=200)
    snowflake_role: str | None = Field(default=None, max_length=255)
    snowflake_warehouse: str | None = Field(default=None, max_length=255)
    zoom_role: str | None = Field(default=None, max_length=255)
    zoom_transcript_view: str | None = Field(default=None, max_length=255)
    zoom_summary_view: str | None = Field(default=None, max_length=255)
    employee_directory_table: str | None = Field(default=None, max_length=255)
    nova_base_url: str | None = Field(default=None, max_length=500)
    cortex_binary: str | None = Field(default=None, max_length=500)
    cortex_connection: str | None = Field(default=None, max_length=200)

    @field_validator("my_names", "workstreams")
    @classmethod
    def _names(cls, value):
        if value is not None and any(len(v) > 120 for v in value):
            raise ValueError("each entry must be 120 characters or fewer")
        return None if value is None else [v.strip() for v in value if v.strip()]

    @field_validator("llm_base_url")
    @classmethod
    def _base_url(cls, value):
        return _https_or_local((value or "").strip())

    @field_validator("nova_base_url")
    @classmethod
    def _nova(cls, value):
        value = (value or "").strip().rstrip("/")
        if value and not value.startswith("https://"):
            raise ValueError("must be an https:// URL")
        return value

    @field_validator("ics_url")
    @classmethod
    def _ics(cls, value):
        value = (value or "").strip()
        if value and not value.startswith(("https://", "webcal://")):
            raise ValueError("must be an https:// or webcal:// calendar address")
        return value.replace("webcal://", "https://", 1)

    @field_validator("zoom_transcript_view", "zoom_summary_view", "employee_directory_table")
    @classmethod
    def _object(cls, value):
        if value and not snow._object_name(value):
            raise ValueError("must be a Snowflake object name like DB.SCHEMA.NAME")
        return value or ""

    @field_validator("llm_provider", "embed_provider")
    @classmethod
    def _provider(cls, value):
        if value and value not in llm.provider_ids() and value != "none":
            raise ValueError("unknown provider")
        return value

    @field_validator("llm_features")
    @classmethod
    def _features(cls, value):
        if value is None:
            return None
        unknown = set(value) - set(llm.FEATURES)
        if unknown:
            raise ValueError(f"unknown features: {sorted(unknown)}")
        for override in value.values():
            if override.provider and override.provider not in llm.provider_ids():
                raise ValueError("unknown provider in feature override")
        return {k: v for k, v in value.items() if v.provider or v.model}


def _write(changes):
    stored = json.loads(config.CONFIG_PATH.read_text()) if config.CONFIG_PATH.exists() else {}
    stored.update(changes)
    config.DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = config.CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(stored, indent=2))
    tmp.chmod(0o600)
    tmp.replace(config.CONFIG_PATH)
    llm.reset()


def _view():
    cfg = config.load()
    values = {k: cfg.get(k) for k in Values.model_fields if k not in SECRET_FIELDS}
    values["llm_features"] = cfg.get("llm_features") or {}
    return {"values": values, "secrets": {k: bool(cfg.get(k)) for k in SECRET_FIELDS},
            "ai": {"providers": llm.catalog(), "features": llm.FEATURES, "describe": llm.describe(),
                   "embeddings": llm.embed_model_id() or "off (keyword search only)"},
            "integrations": integrations.status(),
            "snowflake": snow.session_status(), "restart_required_for": ["port"]}


@router.get("/api/settings")
def read_settings():
    return _view()


class SettingsUpdate(Strict):
    values: Values


@router.put("/api/settings")
def update_settings(body: SettingsUpdate):
    changes = body.values.model_dump(exclude_unset=True)
    if "llm_features" in changes:
        changes["llm_features"] = {k: {kk: vv for kk, vv in v.items() if vv} for k, v in (changes["llm_features"] or {}).items()}
    _write(changes)
    return _view()


class ProviderKey(Strict):
    provider: str = Field(max_length=40)
    key: str = Field(default="", max_length=500)


@router.put("/api/settings/ai-key")
def set_ai_key(body: ProviderKey):
    try:
        llm.set_key(body.provider, body.key.strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"provider": body.provider, "has_key": llm.has_key(body.provider)}


class ProviderTest(Strict):
    provider: str = Field(max_length=40)
    model: str = Field(min_length=1, max_length=200)
    base_url: str = Field(default="", max_length=500)

    @field_validator("base_url")
    @classmethod
    def _base(cls, value):
        return _https_or_local(value.strip())


@router.post("/api/settings/ai-test")
def test_ai(body: ProviderTest):
    if body.provider not in llm.provider_ids():
        raise HTTPException(400, "unknown provider")
    try:
        return llm.test(body.provider, body.model, body.base_url)
    except llm.LLMError as exc:
        return {"ok": False, "error": str(exc)}
    except snow.SessionRequired:
        return {"ok": False, "error": "Sign in to Snowflake first"}
    except Exception as exc:  # noqa: BLE001 - connector errors can include private details
        return {"ok": False, "error": f"Test failed ({type(exc).__name__})"}


@router.get("/api/settings/ai-models")
def ai_models(provider: str, base_url: str = ""):
    if provider not in llm.provider_ids():
        raise HTTPException(400, "unknown provider")
    try:
        _https_or_local(base_url)
        return {"models": llm.list_models(provider, base_url)[:500]}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        return {"models": [], "error": str(exc) if isinstance(exc, llm.LLMError) else type(exc).__name__}


class GoogleClient(Strict):
    client_id: str = Field(max_length=200)
    client_secret: str = Field(default="", max_length=200)


@router.put("/api/settings/google-client")
def google_client(body: GoogleClient):
    try:
        google.set_client(body.client_id.strip(), body.client_secret.strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return integrations.status()


class Integration(Strict):
    type: Literal["google", "ics", "nova", "mcp", "none"]
    url: str = Field(default="", max_length=500)
    client_id: str = Field(default="", max_length=300)
    client_secret: str | None = Field(default=None, max_length=300)


@router.put("/api/settings/integrations/{service}")
def set_integration(service: str, body: Integration):
    if service not in integrations.SERVICES:
        raise HTTPException(404, "unknown service")
    if body.type not in integrations.SERVICES[service]["types"]:
        raise HTTPException(400, f"{service} cannot use {body.type}")
    entry = {"type": body.type}
    if body.type == "mcp":
        url = body.url.strip() or integrations.MCP_PRESETS.get(service, "")
        if not url.startswith("https://"):
            raise HTTPException(400, "MCP server URL must be https://")
        entry.update(url=url, client_id=body.client_id.strip())
        if body.client_secret is not None:
            from . import vault
            name = f"mcp-{service}-client-secret"
            vault.put(name, body.client_secret.strip()) if body.client_secret.strip() else vault.delete(name)
    current = dict(config.peek().get("integrations") or {})
    current[service] = entry
    _write({"integrations": current})
    return integrations.status()


@router.post("/api/settings/integrations/{service}/connect")
def connect_integration(service: str):
    if service not in integrations.SERVICES:
        raise HTTPException(404, "unknown service")
    return integrations.start_signin(service)


@router.post("/api/settings/integrations/{service}/disconnect")
def disconnect_integration(service: str):
    if service not in integrations.SERVICES:
        raise HTTPException(404, "unknown service")
    integrations.disconnect(service)
    return integrations.status()
