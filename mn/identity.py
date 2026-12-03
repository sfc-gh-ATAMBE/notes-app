"""Who runs this copy of the app: names for bylines/Slack and per-user macOS labels.

Everything comes from ~/MeetingNotes/config.json (filled in by bin/setup) or the
login account, so nothing about one particular user is baked into the code.
"""
import getpass
import re

from . import config


def owner_name():
    """Full name for bylines, e.g. 'Alex Rivera'. Falls back to the label or 'Me'."""
    cfg = config.load()
    names = [n for n in cfg.get("my_names") or [] if n.strip()]
    return max(names, key=len) if names else (cfg.get("my_label") or "Me")


def owner_label():
    """Short name used in transcripts and the Slack app, e.g. 'Alex'."""
    return config.load().get("my_label") or owner_name().split()[0]


def bundle_id(suffix=""):
    """Per-user reverse-DNS label, stable across rebuilds so macOS keeps granted permissions."""
    user = re.sub(r"[^a-z0-9]+", "", getpass.getuser().lower()) or "user"
    return f"com.{user}.meetingnotes" + (f".{suffix}" if suffix else "")
