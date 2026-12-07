"""`mn doctor`: check that this Mac can run Meeting Notes and say how to fix what's missing.
`mn init`: fill in who you are (used for transcripts, TODOs and bylines).

Checks only read state; nothing here signs in, records, or calls a model.
"""
import getpass
import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, integrations

OK, WARN, FAIL = "ok", "warn", "fail"


def _check(name, status, detail, fix=""):
    return {"check": name, "status": status, "detail": detail, "fix": fix}


def checks():
    cfg = config.load()
    root = config.PROJECT_DIR
    out = []
    arm = platform.machine() == "arm64" and sys.platform == "darwin"
    out.append(_check("Apple Silicon Mac", OK if arm else FAIL, f"{sys.platform}/{platform.machine()}",
                      "" if arm else "Meeting Notes needs an Apple Silicon Mac (local Whisper uses MLX)."))
    mac = tuple(int(p) for p in (platform.mac_ver()[0] or "0").split(".")[:1])
    out.append(_check("macOS 15 or later", OK if mac >= (15,) else FAIL, platform.mac_ver()[0] or "unknown",
                      "Audio capture uses ScreenCaptureKit audio, which needs macOS 15+."))
    py = sys.version_info >= (3, 11)
    out.append(_check("Python 3.11+", OK if py else FAIL, platform.python_version(), "Install Python 3.11+ and rerun bin/setup."))
    for name, path, fix in (("Audio capture helper", root / "bin" / "mn-capture", "Run bin/setup (builds it with swiftc)."),
                            ("Meeting Notes.app", Path.home() / "Applications/Meeting Notes.app", "Run bin/build-app."),
                            ("Editor bundle", root / "mn/static/editor.js", "Run npm ci && npm run build.")):
        out.append(_check(name, OK if path.exists() else FAIL, str(path), fix))
    names = [n for n in cfg.get("my_names") or [] if n.strip()]
    out.append(_check("Your identity", OK if names and cfg.get("my_email") else WARN,
                      f"{', '.join(names) or 'not set'} <{cfg.get('my_email') or 'no email'}>", "Run: bin/mn init"))
    ffmpeg = shutil.which("ffmpeg")
    try:
        import imageio_ffmpeg
        ffmpeg = ffmpeg or imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    out.append(_check("ffmpeg", OK if ffmpeg else WARN, ffmpeg or "missing", "pip install imageio-ffmpeg (in requirements.txt)."))
    try:
        from huggingface_hub import try_to_load_from_cache
        cached = isinstance(try_to_load_from_cache(cfg["whisper_model"], "config.json"), str)
    except Exception:
        cached = False
    out.append(_check("Whisper model", OK if cached else WARN, cfg["whisper_model"],
                      "Downloads automatically on the first transcription (about 1.5 GB)."))
    out.append(_ai_check(cfg))
    cal = "ICS feed set" if cfg.get("ics_url") else ""
    try:
        from . import nova
        cal = cal or ("Nova calendar connected" if integrations.connected("calendar") else "")
    except Exception:
        pass
    out.append(_check("Calendar", OK if cal else WARN, cal or "no calendar connected",
                      "Add your calendar's secret iCal address in Settings (or config.json ics_url)."))
    return out


def _ai_check(cfg):
    try:
        from . import llm
        return _check("AI provider", OK, llm.describe())
    except ImportError:
        conns = Path.home() / ".snowflake" / "connections.toml"
        has = conns.exists() and f"[{cfg['snowflake_connection']}]" in conns.read_text()
        return _check("AI provider", OK if has else WARN, f"Snowflake connection '{cfg['snowflake_connection']}'",
                      "Add the connection to ~/.snowflake/connections.toml or set snowflake_connection.")


def doctor(as_json=False):
    rows = checks()
    if as_json:
        print(json.dumps(rows, indent=1))
    else:
        mark = {OK: "  ok ", WARN: " warn", FAIL: " FAIL"}
        for r in rows:
            print(f"{mark[r['status']]}  {r['check']}: {r['detail']}")
            if r["status"] != OK and r["fix"]:
                print(f"        -> {r['fix']}")
    return 1 if any(r["status"] == FAIL for r in rows) else 0


def _default_identity():
    full = ""
    try:
        full = subprocess.run(["id", "-F"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        pass
    full = full or getpass.getuser()
    email = ""
    try:
        email = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        pass
    return full, email


def init(name=None, email=None, interactive=True):
    """Write my_names/my_label/my_email to config.json, asking with sensible defaults."""
    cfg = config.load()
    full, mail = _default_identity()
    full = (cfg.get("my_names") or [full])[-1] if not name else name
    mail = cfg.get("my_email") or mail if not email else email
    if interactive and sys.stdin.isatty():
        full = input(f"Your full name [{full}]: ").strip() or full
        mail = input(f"Your work email [{mail}]: ").strip() or mail
    first = full.split()[0] if full.split() else full
    stored = json.loads(config.CONFIG_PATH.read_text())
    stored.update(my_names=list(dict.fromkeys([first, full])), my_label=first, my_email=mail)
    tmp = config.CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(stored, indent=2))
    tmp.chmod(0o600)
    tmp.replace(config.CONFIG_PATH)
    print(f"saved identity: {full} <{mail}> in {config.CONFIG_PATH}")
    return 0
