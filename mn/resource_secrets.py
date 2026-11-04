"""Explicit local secret registration only. No secret HTTP GET or automatic reads.

The native helper uses Security.framework, stdin (not CLI password arguments),
and captured output. Callers must explicitly authorize store/reveal. Build the
helper locally before use; neither migration nor ordinary CRUD invokes it.
"""
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import time
import uuid

from . import config, db, resources, workspace


def keychain(operation, key, value=None):
    if operation not in ('set', 'get') or not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
        raise ValueError('Invalid Keychain operation')
    helper = config.DATA_DIR / 'resource-secrets-helper'
    if not helper.exists():
        helper = config.PROJECT_DIR / 'bin' / 'resource-secrets-helper'
    if not helper.is_file() or helper.is_symlink() or helper.stat().st_uid != os.getuid() or stat.S_IMODE(helper.stat().st_mode) != 0o700:
        raise ValueError('Secure native Keychain helper unavailable')
    request = {'operation': operation, 'key': key}
    if value is not None:
        request['value'] = value
    try:
        result = subprocess.run([str(helper)], input=json.dumps(request), text=True,
                                capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('Keychain operation unavailable') from None
    if result.returncode:
        raise ValueError('Keychain operation unavailable')
    return result.stdout if operation == 'get' else None


def payload(value):
    if not isinstance(value, dict) or not value or set(value) - {'password', 'access_url'}:
        raise ValueError('Invalid private credential payload')
    for key, item in value.items():
        if not isinstance(item, str) or not item or len(item) > 4096 or '\x00' in item:
            raise ValueError('Invalid private credential value')
        if key == 'access_url':
            resources.safe_url(item)
    return json.dumps(value)


def store(resource_id, base_revision, value, *, authorized=False):
    if authorized is not True:
        raise ValueError('Explicit credential storage authorization required')
    resources.revision(base_revision)
    encoded = payload(value)
    with db.connect(timeout=2) as con:
        con.execute('begin immediate')
        resource = resources.read(con, 'resource', resource_id)
        if 'access_url' in value and resources.safe_url(value['access_url'])[1] != resource['identity']:
            raise ValueError('Private access URL belongs to another resource')
        current = con.execute('select * from resource_secret_refs where resource_id=?', (resource_id,)).fetchone()
        revision = current['revision'] if current else 0
        if revision != base_revision:
            raise workspace.Conflict({'revision': revision})
        # A new opaque key per revision avoids overwriting a previously mapped
        # credential if SQLite commit fails. An orphan is private, never exposed.
        key = uuid.uuid4().hex
        keychain('set', key, encoded)
        con.execute('''insert into resource_secret_refs values(?,?,?,?) on conflict(resource_id)
            do update set secret_ref=excluded.secret_ref,revision=excluded.revision,updated_at=excluded.updated_at''',
                    (resource_id, key, revision + 1, time.time()))
        return {'stored': True, 'revision': revision + 1}


def import_file(resource_id, base_revision, path, *, authorized=False):
    if authorized is not True:
        raise ValueError('Explicit credential storage authorization required')
    # O_NOFOLLOW + fstat checks protect against symlink/race substitution. No
    # path-taking HTTP endpoint; this helper is for a caller-owned local file.
    try:
        descriptor = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'r') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 16384:
                raise ValueError('Credential file must be owner-only 0600 regular file')
            value = json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError('Secure credential file unavailable') from None
    return store(resource_id, base_revision, value, authorized=authorized)


def reveal(resource_id, *, authorized=False):
    if authorized is not True:
        raise ValueError('Explicit credential reveal authorization required')
    with db.connect(timeout=2) as con:
        resources.read(con, 'resource', resource_id)
        row = con.execute('select secret_ref from resource_secret_refs where resource_id=?', (resource_id,)).fetchone()
        if row is None:
            raise KeyError('No private credential registered')
        key = row['secret_ref']
    value = json.loads(keychain('get', key))
    payload(value)
    return value


def access(resource_id, action, *, authorized=False):
    if authorized is not True or action not in ('status', 'reveal', 'copy', 'access'):
        raise ValueError('Explicit private access authorization required')
    with db.connect(timeout=2) as con:
        record = resources.read(con, 'resource', resource_id)
        if record['archived']:
            raise ValueError('Archived resource')
        mapping = con.execute('select revision from resource_secret_refs where resource_id=?', (resource_id,)).fetchone()
    if action == 'status':
        return {'registered': mapping is not None, 'revision': mapping['revision'] if mapping else 0}
    value = reveal(resource_id, authorized=True)
    if action in ('reveal', 'copy'):
        if 'password' not in value:
            raise KeyError('No password registered')
        return {'password': value['password']}
    if 'access_url' not in value:
        raise KeyError('No private access URL registered')
    if resources.safe_url(value['access_url'])[1] != record['identity']:
        raise ValueError('Private access identity mismatch')
    return {'access_url': value['access_url']}
