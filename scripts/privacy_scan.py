"""Scan the working tree (default), staged files (--staged) or all git history
(--history) for secrets and personal identifiers that must not be published.

Built-in patterns are generic. Organization- or person-specific terms (internal
hostnames, colleague names, customer names) belong in an untracked local file,
one regex per line: ~/.config/meeting-notes/privacy-patterns.txt (or the path in
MN_PRIVACY_PATTERNS). Exit code 1 when anything matches. Used by the pre-commit
hook and CI.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

PATTERNS = {
    "slack_id": r"\b[UWDCG]0[A-Z0-9]{8,10}\b",
    "google_doc_id": r"docs\.google\.com/(?:document|spreadsheets|presentation)/d/(?!EXAMPLE_)[A-Za-z0-9_-]{25,}",
    "drive_id": r"drive\.google\.com/[^\s\"']*[A-Za-z0-9_-]{25,}",
    "zoom_recording": r"zoom\.us/rec/(?:play|share)/(?!REDACTED)[A-Za-z0-9_.-]{30,}",
    "home_path": r"/Users/(?!me/|you/|<|Shared/)[a-z][a-z0-9._-]+",
    "private_key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "token": r"\b(?:xox[abposr]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35})\b",
}
ALLOW = {"U00000001", "U00000002", "U00000003", "U00000000"}
SKIP_FILES = {"scripts/privacy_scan.py", "package-lock.json", "mn/static/editor.js"}


def _local_patterns():
    path = Path(os.environ.get("MN_PRIVACY_PATTERNS") or Path.home() / ".config/meeting-notes/privacy-patterns.txt")
    if not path.is_file():
        return {}
    rows = [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.startswith("#")]
    return {f"local_{i}": row for i, row in enumerate(rows)}


PATTERNS.update(_local_patterns())


def scan_text(path, text):
    hits = []
    for name, pat in PATTERNS.items():
        for m in re.finditer(pat, text):
            if m.group(0) not in ALLOW:
                line = text.count("\n", 0, m.start()) + 1
                hits.append((path, line, name, m.group(0)))
    return hits


def tracked_files(staged):
    cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"] if staged else ["git", "ls-files"]
    return [p for p in subprocess.check_output(cmd, text=True).splitlines() if p not in SKIP_FILES]


def history_blobs():
    out = subprocess.check_output(["git", "rev-list", "--all", "--objects"], text=True)
    seen = {}
    for row in out.splitlines():
        sha, _, path = row.partition(" ")
        if path and path not in SKIP_FILES:
            seen.setdefault(sha, path)
    return seen


def main(argv):
    hits = []
    if "--history" in argv:
        for sha, path in history_blobs().items():
            if subprocess.run(["git", "cat-file", "-t", sha], capture_output=True, text=True).stdout.strip() != "blob":
                continue
            data = subprocess.run(["git", "cat-file", "-p", sha], capture_output=True).stdout
            hits += scan_text(f"{path}@{sha[:8]}", data.decode("utf-8", "replace"))
        msgs = subprocess.check_output(["git", "log", "--all", "--format=%B"], text=True)
        hits += scan_text("commit-messages", msgs)
    else:
        staged = "--staged" in argv
        for path in tracked_files(staged):
            try:
                if staged:
                    text = subprocess.check_output(["git", "show", f":{path}"]).decode("utf-8", "replace")
                else:
                    text = open(path, encoding="utf-8", errors="replace").read()
            except (OSError, subprocess.CalledProcessError):
                continue
            hits += scan_text(path, text)
    if "--summary" in argv:
        counts = {}
        for _, _, name, val in hits:
            counts[(name, val)] = counts.get((name, val), 0) + 1
        for (name, val), n in sorted(counts.items()):
            print(f"{n:5d}  {name:18s} {val}")
    else:
        for path, line, name, val in hits:
            print(f"{path}:{line}: {name}: {val}")
    if hits:
        print(f"\nprivacy_scan: {len(hits)} finding(s). Replace with placeholders or move to local config.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
