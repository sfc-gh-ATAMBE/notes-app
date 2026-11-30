"""Local files as knowledge-graph resources.

A file is copied (content-addressed) into DATA_DIR/resource-files so the graph
link survives the original being moved or deleted, and is served by the app at
/files/<sha256>.<ext>, an ordinary http URL that resources.safe_url accepts.
Served files are sandboxed (CSP sandbox) so an HTML file cannot run script
against the app's origin or API.
"""
import hashlib
import re
import shutil
from pathlib import Path

from . import config

DIR = config.DATA_DIR / 'resource-files'
MAX_BYTES = 200 * 1024 * 1024
NAME = re.compile(r'[0-9a-f]{64}(\.[a-z0-9]{1,10})?')


def store(path):
    """Copy a file in; return its stored name. Same content -> same name (idempotent)."""
    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise ValueError(f'not a file: {src}')
    if src.stat().st_size > MAX_BYTES:
        raise ValueError('file too large (max 200 MB)')
    digest = hashlib.sha256()
    with src.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            digest.update(chunk)
    ext = src.suffix.lower()
    name = digest.hexdigest() + (ext if re.fullmatch(r'\.[a-z0-9]{1,10}', ext) else '')
    DIR.mkdir(parents=True, exist_ok=True)
    dest = DIR / name
    if not dest.exists():
        tmp = dest.with_name(dest.name + '.tmp')
        shutil.copyfile(src, tmp)
        tmp.replace(dest)
    return name


def url(name, port=None):
    return f"http://127.0.0.1:{port or config.load()['port']}/files/{name}"


def resolve(name):
    """Stored file path for a served name, or None. Names are hashes, never paths."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return None
    p = DIR / name
    return p if p.is_file() else None
