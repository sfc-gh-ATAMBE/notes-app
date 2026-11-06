"""Delete only known capture audio, never follow directory or file symlinks."""
import json
import logging
import os
import re
import stat
import time
from contextlib import contextmanager

from . import config, db

log = logging.getLogger("mn")
SESSION = re.compile(r"rec_\d+")
ROOT_AUDIO = re.compile(r"(?:mic|system)\.(?:m4a|live\.pcm)")
SESSION_AUDIO = re.compile(r"(?:mic|system)(?:_\d+\.m4a|\.live\.pcm)")
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def audio_dirs(mid):
    """Open each component relative to its verified parent; keep descriptors until unlink."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", mid):
        raise ValueError("Invalid meeting id")
    handles = []
    try:
        # Open from / rather than resolving paths, which would follow symlink ancestors.
        root = config.DATA_DIR.absolute()
        fd = os.open("/", FLAGS)
        handles.append(fd)
        for component in (*root.parts[1:], "meetings", mid):
            fd = os.open(component, FLAGS, dir_fd=fd)
            handles.append(fd)
        dirs = [(fd, ROOT_AUDIO)]
        for name in os.listdir(fd):
            if SESSION.fullmatch(name):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    continue
                child = os.open(name, FLAGS, dir_fd=fd)
                handles.append(child)
                dirs.append((child, SESSION_AUDIO))
        yield dirs
    finally:
        for fd in reversed(handles):
            os.close(fd)


def audio_available(meeting):
    if meeting.get("audio_deleted_at"):
        return False
    try:
        with audio_dirs(meeting["id"]) as dirs:
            files = []
            for fd, pattern in dirs:
                # Manifests survive retention. A partially deleted recording must not replace
                # the complete transcript with only its remaining chunks.
                if pattern is SESSION_AUDIO and "chunks.jsonl" in os.listdir(fd):
                    manifest_fd = os.open("chunks.jsonl", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                    with os.fdopen(manifest_fd) as manifest:
                        chunks = [json.loads(line) for line in manifest if line.strip()]
                    for chunk in chunks:
                        name = chunk["file"]
                        if not isinstance(name, str) or not SESSION_AUDIO.fullmatch(name):
                            return False
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            return False
                        # Retention unlinks chunks; a zero-byte chunk is an aborted
                        # capture and contributes no audio rather than signalling loss.
                for name in os.listdir(fd):
                    if not pattern.fullmatch(name):
                        continue
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_size > 0 and name.endswith(".m4a"):
                        files.append(name)
            return bool(files)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def sweep(recorder, now=None):
    """Called only by the serial pipeline worker, after startup recovery. Retry failures hourly."""
    now = time.time() if now is None else now
    days = config.load()["audio_retention_days"]
    if not isinstance(days, (int, float)) or days <= 0:
        return 0
    deleted = 0
    # Hold the same lock used by start() across selection, unlink and the deletion marker.
    with recorder.lock:
        if recorder.active or recorder.meeting_id:
            return 0
        with db.connect() as con:
            rows = con.execute("select * from meetings where status='done' and error is null "
                               "and audio_deleted_at is null and rec_stopped_at < ?",
                               (now - days * 86400,)).fetchall()
        for row in rows:
            meeting = dict(row)
            try:
                with audio_dirs(meeting["id"]) as dirs:
                    for fd, pattern in dirs:
                        for name in os.listdir(fd):
                            if not pattern.fullmatch(name):
                                continue
                            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode):
                                os.unlink(name, dir_fd=fd)
                db.update_meeting(meeting["id"], audio_deleted_at=now)
                deleted += 1
            except OSError:
                # No success marker on partial deletion: preserve metadata and retry next sweep.
                log.warning("Audio retention failed for %s; will retry", meeting["id"])
    return deleted
