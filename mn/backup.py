"""Durability: snapshot the DB plus text artifacts (no audio) to the Snowflake user stage @~.

Uses SQLite's online backup API, so it is safe while the server is writing. Keeps the newest KEEP
snapshots on the stage. Restore: GET @~/meeting-notes-backup/<file> then untar into ~/MeetingNotes.
"""
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path

from . import config, db, snow

STAGE = "@~/meeting-notes-backup"
KEEP = 14
SKIP_SUFFIXES = {'.wav', '.m4a', '.mp3', '.mp4', '.caf', '.aac', '.webm', '.npy', '.pcm'}


def build(out_dir):
    out_dir = Path(out_dir)
    snap = out_dir / 'meetings.db'
    src = sqlite3.connect(db.DB_PATH)
    dst = sqlite3.connect(snap)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    archive = out_dir / time.strftime('mn-backup-%Y%m%d-%H%M%S.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(snap, arcname='meetings.db')
        if config.CONFIG_PATH.exists():
            tar.add(config.CONFIG_PATH, arcname='config.json')
        meetings = config.DATA_DIR / 'meetings'
        for f in sorted(meetings.rglob('*')) if meetings.exists() else []:
            if f.is_file() and f.suffix.lower() not in SKIP_SUFFIXES:
                tar.add(f, arcname=str(f.relative_to(config.DATA_DIR)))
    return archive


def run():
    role = config.load()['snowflake_role']
    with tempfile.TemporaryDirectory() as tmp:
        archive = build(tmp)
        snow._query(role, f"PUT 'file://{archive}' {STAGE} AUTO_COMPRESS=FALSE OVERWRITE=TRUE")
    files = sorted(r[0] for r in snow._query(role, f"LIST {STAGE}"))
    for old in files[:-KEEP]:
        snow._query(role, f"REMOVE @~/{old}")
    return archive.name, len(files[-KEEP:])


def restore():
    """First start in SPCS: pull the newest snapshot into an empty ~/MeetingNotes. Never overwrites."""
    if db.DB_PATH.exists():
        return None
    role = config.load()['snowflake_role']
    files = sorted(r[0] for r in snow._query(role, f"LIST {STAGE}"))
    if not files:
        return None
    config.DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        snow._query(role, f"GET @~/{files[-1]} 'file://{tmp}/'")
        with tarfile.open(Path(tmp) / Path(files[-1]).name) as tar:
            tar.extractall(config.DATA_DIR, filter='data')
    return files[-1]
