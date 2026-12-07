"""Secret lookup that works on the laptop (macOS Keychain) and in SPCS (env vars / mounted files).

Order: env MN_SECRET_<NAME> -> file $MN_SECRETS_DIR/<name> -> Keychain service meeting-notes-<name>.
"""
import os
import subprocess
from pathlib import Path

SERVICE = "meeting-notes-{}"


def _env_name(name):
    return "MN_SECRET_" + name.upper().replace("-", "_")


def get(name):
    value = os.environ.get(_env_name(name))
    if value:
        return value.strip()
    root = os.environ.get("MN_SECRETS_DIR")
    if root and (Path(root) / name).is_file():
        return (Path(root) / name).read_text().strip()
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE.format(name), "-a", "default", "-w"],
                           capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def put(name, value):
    # -U updates in place. The secret is an argument, visible only to this user's processes (as in nova.py).
    subprocess.run(["security", "add-generic-password", "-U", "-s", SERVICE.format(name), "-a", "default",
                    "-w", value], check=True, capture_output=True, timeout=5)


def delete(name):
    subprocess.run(["security", "delete-generic-password", "-s", SERVICE.format(name), "-a", "default"],
                   capture_output=True, timeout=5)
