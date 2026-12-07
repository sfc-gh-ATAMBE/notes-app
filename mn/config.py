"""Settings, read from ~/MeetingNotes/config.json (created with defaults on first run)."""
import json
from pathlib import Path

DATA_DIR = Path.home() / "MeetingNotes"
CONFIG_PATH = DATA_DIR / "config.json"
PROJECT_DIR = Path(__file__).resolve().parent.parent

DEFAULTS = {
    # Google Calendar > Settings > your calendar > "Secret address in iCal format"
    "ics_url": "",
    # Who "me" is in transcripts, bylines and calendar events. Filled in by bin/setup.
    "my_names": [],
    "my_email": "",
    "my_label": "Me",
    # Workstreams created for a new workspace (an "Other" catch-all is always added).
    "workstreams": [],
    "remind_minutes_before": 1,
    "poll_seconds": 60,
    "port": 8765,
    "snowflake_connection": "default",
    "snowflake_role": "PUBLIC",
    "snowflake_warehouse": "",
    # Optional organization-specific sources. Empty disables the feature.
    "zoom_role": "",
    "zoom_transcript_view": "",     # DB.SCHEMA.VIEW of Zoom transcripts
    "zoom_summary_view": "",        # DB.SCHEMA.VIEW of Zoom AI summaries
    "employee_directory_table": "", # table with employee_email, employee_location, is_employee_active
    "office_location": "",          # your office as named in that table; enables in-room mic detection
    "nova_base_url": "",            # Nova MCP gateway (Snowflake-internal)
    "cortex_binary": "",            # Cortex Code CLI for task execution; empty = `cortex` on PATH
    "cortex_connection": "",        # empty = snowflake_connection
    # AI provider (see mn/llm/__init__.py and the Settings page). Keys live in the Keychain.
    "llm_provider": "snowflake",
    "llm_model": "claude-sonnet-4-5",
    "llm_base_url": "",
    "llm_features": {},
    "embed_provider": "",
    "embed_model": "",
    "task_backend": "native",       # native (any provider) | cortex_acp (Cortex Code CLI)
    "whisper_model": "mlx-community/whisper-large-v3-turbo",
    "whisper_language": "en",  # forced; auto-detect hallucinates foreign "thank you"s on silence
    # Recording safeguards ("silence" = no obvious speech, not absolute silence)
    "chunk_seconds": 300,
    "audio_retention_days": 5,
    "silence_prompt_min": 5,
    "silence_stop_min": 15,
    "stop_when_call_ends": True,  # stop ~45 s after the Zoom/Meet call seen during recording ends
    "speech_active_min": 0.2,   # fraction of 20 ms frames above noise floor
    "speech_var_db_min": 3.0,   # frame-to-frame variation; steady fans/hum stay below this
    # Long meetings: summarize in sections above this transcript size
    "section_chars": 150000,
    "section_minutes": 20,
}


def load() -> dict:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULTS, indent=2))
        CONFIG_PATH.chmod(0o600)
    cfg = {**DEFAULTS, **json.loads(CONFIG_PATH.read_text())}
    return cfg


def peek() -> dict:
    """Settings without creating the data directory or config file."""
    try:
        return {**DEFAULTS, **json.loads(CONFIG_PATH.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def meeting_dir(meeting_id: str) -> Path:
    d = DATA_DIR / "meetings" / meeting_id
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d
