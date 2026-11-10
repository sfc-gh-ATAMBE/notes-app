"""Settings, read from ~/MeetingNotes/config.json (created with defaults on first run)."""
import json
from pathlib import Path

DATA_DIR = Path.home() / "MeetingNotes"
CONFIG_PATH = DATA_DIR / "config.json"
PROJECT_DIR = Path(__file__).resolve().parent.parent

DEFAULTS = {
    # Google Calendar > Settings > your calendar > "Secret address in iCal format"
    "ics_url": "",
    "my_names": ["Arjun", "Arjun Tambe"],
    "my_email": "arjun.tambe@example.com",
    "my_label": "Arjun",
    "remind_minutes_before": 1,
    "poll_seconds": 60,
    "port": 8765,
    "snowflake_connection": "snowhouse",
    "snowflake_role": "PUBLIC",
    "snowflake_warehouse": "COMPUTE_WH",
    "zoom_role": "ZOOM_READER",
    "llm_model": "claude-sonnet-4-5",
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


def meeting_dir(meeting_id: str) -> Path:
    d = DATA_DIR / "meetings" / meeting_id
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d
