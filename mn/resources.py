"""Canonical local metadata and user-authored edges; never fetch or infer content.

Connection-taking writes allow an atomic parent seed. IDs may be supplied for
idempotent seeds; replay returns the existing record without overwriting edits.
Private access URLs/passwords belong exclusively in resource_secrets.
"""
import hashlib
import json
import re
import time
import uuid
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from . import context_refs as refs, db, workspace

KINDS = ('document', 'spreadsheet', 'presentation', 'web', 'repository', 'demo', 'recording')
RELATIONS = ('supports', 'about', 'explains', 'discusses', 'demo_of', 'learned_in', 'related_to', 'client_of')
TABLES = {'resource': 'local_resources', 'client': 'local_clients', 'concept': 'local_concepts', 'edge': 'manual_edges'}
LOCATOR_KEYS = {'tab', 'heading', 'gid', 'slide'}


def migrate(con):
    con.execute('''create table if not exists local_resources (
        id text primary key, title text not null, kind text not null,
        url text not null, identity text not null unique, locators_json text not null,
        description text not null, attribution text not null, unresolved_names_json text not null,
        private_access_required integer not null default 0,
        archived integer not null default 0, revision integer not null default 0,
        created_at real not null, updated_at real not null)''')
    if 'private_access_required' not in {row['name'] for row in con.execute('pragma table_info(local_resources)')}:
        con.execute('alter table local_resources add column private_access_required integer not null default 0')
    for table in ('local_clients', 'local_concepts'):
        con.execute(f'''create table if not exists {table} (
            id text primary key, title text not null, description text not null,
            attribution text not null, archived integer not null default 0,
            revision integer not null default 0, created_at real not null, updated_at real not null)''')
    con.execute('''create table if not exists manual_edges (
        id text primary key, source_ref text not null, target_ref text not null,
        relation text not null, description text not null, evidence_locator text not null,
        attribution text not null, archived integer not null default 0,
        revision integer not null default 0, created_at real not null, updated_at real not null,
        unique(source_ref,target_ref,relation))''')
    con.execute('create index if not exists manual_edges_target on manual_edges(target_ref)')
    con.execute('''create table if not exists resource_secret_refs (
        resource_id text primary key, secret_ref text not null unique,
        revision integer not null default 0, updated_at real not null)''')


def identifier(value):
    refs.parse('resource:' + value if isinstance(value, str) else value)
    return value


def revision(value):
    if type(value) is not int or value < 0:
        raise ValueError('Invalid revision')
    return value


def text(value, limit=4000, required=False):
    result = workspace.checked_text(value, limit, required)
    # Do not accept access links embedded in labels/provenance/evidence. Free text
    # cannot reliably detect a bare password; credentials have no schema field.
    for candidate in re.findall(r'https?://[^\s<>]+', result):
        public, _, private = safe_url(candidate)
        if private or public != candidate:
            raise ValueError('Use a credential-free URL in metadata')
    return result


def safe_url(value):
    """Return credential-free URL, provider-object identity and private-access flag.

    Query parameters are allowlisted locators, not a denylist of password names.
    Recording share paths are private capabilities, never graph/model metadata.
    """
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or re.search(r'[\s\x00-\x1f\x7f\\]', value):
        raise ValueError('Invalid resource URL')
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        if parsed.scheme not in ('http', 'https') or not host or parsed.username is not None or parsed.password is not None:
            raise ValueError('Invalid resource URL')
        decoded = unquote(parsed.path)
        if re.search(r'[\x00-\x1f\x7f\\]', decoded) or any(part in ('.', '..') for part in decoded.split('/')):
            raise ValueError('Unsafe resource path')
        if re.search(r'%2f|%5c|%25', parsed.path, re.I):
            raise ValueError('Unsafe encoded path')
        host = host.lower().encode('idna').decode('ascii')
        if not re.fullmatch(r'[A-Za-z0-9.:-]+', host):
            raise ValueError('Invalid resource host')
    except (ValueError, UnicodeError) as exc:
        raise ValueError('Invalid resource URL') from exc
    authority = ('[' + host + ']' if ':' in host else host) + (':' + str(port) if port else '')
    query = []
    private = False
    for key, val in parse_qsl(parsed.query, keep_blank_values=True):
        if key in LOCATOR_KEYS and re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', val):
            query.append((key, val))
        else:
            private = True
    fragment = parsed.fragment
    if fragment and not re.fullmatch(r'(?:heading=|slide=|gid=|tab=)[A-Za-z0-9_.-]{1,200}', fragment):
        fragment = ''
        private = True
    path = parsed.path or '/'
    provider = re.fullmatch(r'/(document|spreadsheets|presentation)/d/([A-Za-z0-9_-]+)(?:/.*)?', path) if host == 'docs.google.com' else None
    if provider:
        identity = 'google:' + provider[1] + ':' + provider[2]
    elif host in ('github.com', 'www.github.com'):
        pieces = path.strip('/').split('/')
        if len(pieces) < 2 or not all(re.fullmatch(r'[A-Za-z0-9_.-]+', piece) for piece in pieces[:2]):
            raise ValueError('Invalid repository URL')
        identity = 'github:' + '/'.join(pieces[:2]).removesuffix('.git').lower()
    elif (host == 'zoom.us' or host.endswith('.zoom.us')) and path.startswith(('/rec/share/', '/rec/play/', '/j/')):
        identity = 'recording:' + hashlib.sha256((host + path).encode()).hexdigest()
        path = '/' + '/'.join(path.strip('/').split('/')[:2])
        query, fragment, private = [], '', True
    else:
        identity = 'web:' + urlunsplit((parsed.scheme, authority, path, '', ''))
    public = urlunsplit((parsed.scheme, authority, path, urlencode(query), fragment))
    return public, identity, private


def decode(row, kind):
    if row is None:
        raise KeyError('Local record not found')
    result = dict(row)
    if kind == 'resource':
        result['locators'] = json.loads(result.pop('locators_json'))
        result['private_access_required'] = bool(result['private_access_required'])
        result['unresolved_names'] = json.loads(result.pop('unresolved_names_json'))
        result.update(content_availability='metadata_only', coverage='user-supplied metadata; external content not retrieved')
    result['archived'] = bool(result['archived'])
    result.update(provenance='manual', independently_verified=False, trust='user assertion; untrusted context; not execution authorization')
    if kind != 'edge':
        result['ref'] = kind + ':' + result['id']
    return result


def read(con, kind, key):
    identifier(key)
    if not isinstance(kind, str) or kind not in TABLES:
        raise ValueError('Invalid local entity kind')
    return decode(con.execute(f'select * from {TABLES[kind]} where id=?', (key,)).fetchone(), kind)


def list_records(con, kind, after='', limit=50, include_archived=False):
    if not isinstance(kind, str) or kind not in TABLES or type(limit) is not int or not 1 <= limit <= 100 or type(include_archived) is not bool:
        raise ValueError('Invalid list bounds')
    if after:
        identifier(after)
    rows = con.execute(f'select * from {TABLES[kind]} where id>? and (? or archived=0) order by id limit ?',
                       (after, include_archived, limit + 1)).fetchall()
    return {'items': [decode(row, kind) for row in rows[:limit]],
            'next_cursor': rows[limit - 1]['id'] if len(rows) > limit else None}


def checked(kind, fields, current=None):
    if not isinstance(fields, dict):
        raise ValueError('Expected fields object')
    allowed = {'title', 'description', 'attribution', 'archived'}
    if kind == 'resource':
        allowed |= {'kind', 'url', 'locators', 'unresolved_names'}
    elif kind == 'edge':
        allowed = {'source_ref', 'target_ref', 'relation', 'description', 'evidence_locator', 'attribution', 'archived'}
    if set(fields) - allowed:
        raise ValueError('Unsupported metadata fields; credentials are not ordinary metadata')
    result = dict(fields)
    for key in ('title', 'description', 'attribution', 'evidence_locator'):
        if key in result:
            result[key] = text(result[key], 500 if key == 'title' else 4000, key in ('title', 'attribution'))
    if 'archived' in result and type(result['archived']) is not bool:
        raise ValueError('Invalid archive state')
    if kind == 'resource':
        if 'kind' in result and (not isinstance(result['kind'], str) or result['kind'] not in KINDS):
            raise ValueError('Invalid resource kind')
        if 'url' in result:
            if current and result['url'] == current['url']:
                # Recording metadata carries a redacted capability path; parsing
                # it again cannot recover the original provider-object identity.
                result['identity'] = current['identity']
                result['private_access_required'] = current['private_access_required']
            else:
                result['url'], result['identity'], private = safe_url(result['url'])
                result['private_access_required'] = bool(private or (current or {}).get('private_access_required'))
        if 'locators' in result:
            locators = result.pop('locators')
            if not isinstance(locators, list) or len(locators) > 50:
                raise ValueError('Invalid resource locators')
            clean = []
            for locator in locators:
                if not isinstance(locator, dict) or set(locator) - {'url', 'label'} or 'url' not in locator:
                    raise ValueError('Locators require url and optional label')
                url, identity, private = safe_url(locator['url'])
                if private:
                    result['private_access_required'] = True
                if identity != result.get('identity', (current or {}).get('identity')):
                    raise ValueError('Locator belongs to another resource')
                item = {'url': url, 'label': text(locator.get('label', ''), 500)}
                if item not in clean:
                    clean.append(item)
            result['locators_json'] = json.dumps(clean)
        if 'unresolved_names' in result:
            names = result.pop('unresolved_names')
            if not isinstance(names, list) or len(names) > 30:
                raise ValueError('Invalid unresolved names')
            result['unresolved_names_json'] = json.dumps([text(name, 200, True) for name in names])
    if kind == 'edge':
        for key in ('source_ref', 'target_ref'):
            if key in result:
                refs.parse(result[key])
                if result[key].startswith(('summary:', 'transcript:', 'slack:', 'note:')) or len(result[key].split(':')) != 2:
                    raise ValueError('Manual endpoints require canonical local authority refs')
        if 'relation' in result and (not isinstance(result['relation'], str) or result['relation'] not in RELATIONS):
            raise ValueError('Invalid manual relation; responsibility uses the existing claim review')
    return result


def create(con, kind, fields, key=None):
    if not isinstance(kind, str) or kind not in TABLES:
        raise ValueError('Invalid local entity kind')
    key = identifier(key) if key is not None else uuid.uuid4().hex
    required = {'title', 'attribution'}
    if kind == 'resource':
        required |= {'kind', 'url'}
    elif kind == 'edge':
        required = {'source_ref', 'target_ref', 'relation', 'attribution'}
    if not isinstance(fields, dict) or not required <= set(fields) or 'archived' in fields:
        raise ValueError('Missing required creation fields')
    values = checked(kind, fields)
    existing = con.execute(f'select * from {TABLES[kind]} where id=?', (key,)).fetchone()
    if kind == 'resource':
        duplicate = con.execute('select * from local_resources where identity=?', (values['identity'],)).fetchone()
    elif kind == 'edge':
        duplicate = con.execute('select * from manual_edges where source_ref=? and target_ref=? and relation=?',
                                (values['source_ref'], values['target_ref'], values['relation'])).fetchone()
    else:
        duplicate = None
    if existing or duplicate:
        record = decode(existing or duplicate, kind)
        identity_fields = ('identity',) if kind == 'resource' else ('source_ref', 'target_ref', 'relation') if kind == 'edge' else ()
        if existing and any(record[field] != values[field] for field in identity_fields):
            raise workspace.Conflict(record)
        return {'record': record, 'created': False}
    if kind == 'edge':
        for field in ('source_ref', 'target_ref'):
            target = refs.resolve(con, values[field])
            if target['availability'] == 'missing' or target['archived']:
                raise ValueError('Manual edge requires an existing active endpoint')
        if values['source_ref'] == values['target_ref']:
            raise ValueError('Manual self-edge is not supported')
        values.setdefault('evidence_locator', '')
    if kind == 'resource':
        values.setdefault('locators_json', json.dumps([{'url': values['url'], 'label': ''}]))
        values.setdefault('unresolved_names_json', '[]')
    values.setdefault('description', '')
    now = time.time()
    values.update(id=key, created_at=now, updated_at=now)
    con.execute(f'insert into {TABLES[kind]} (' + ','.join(values) + ') values(' + ','.join('?' for _ in values) + ')', tuple(values.values()))
    return {'record': read(con, kind, key), 'created': True}


def update(con, kind, key, base_revision, fields):
    revision(base_revision)
    current = read(con, kind, key)
    if current['revision'] != base_revision:
        raise workspace.Conflict(current)
    values = checked(kind, fields, current)
    if not values:
        raise ValueError('Empty edit')
    # Resource object identity and edge endpoints are immutable. Add locators via
    # an explicit revisioned edit; duplicate registration never overwrites them.
    if kind == 'resource' and 'identity' in values and values['identity'] != current['identity']:
        raise ValueError('Cannot change resource object identity')
    if kind == 'resource' and 'url' in values and 'locators_json' not in values:
        values['locators_json'] = json.dumps(current['locators'] + ([{'url': values['url'], 'label': ''}] if values['url'] not in {item['url'] for item in current['locators']} else []))
        if len(json.loads(values['locators_json'])) > 50:
            raise ValueError('Too many locators')
    if kind == 'edge' and any(field in values and values[field] != current[field] for field in ('source_ref', 'target_ref', 'relation')):
        raise ValueError('Manual edge identity is immutable')
    values.update(revision=base_revision + 1, updated_at=time.time())
    con.execute(f'update {TABLES[kind]} set ' + ','.join(field + '=?' for field in values) + ' where id=?', (*values.values(), key))
    return read(con, kind, key)


def mutate(call, *args):
    with db.connect(timeout=2) as con:
        con.execute('begin immediate')
        return call(con, *args)


def manual_edges(con, ref=None, include_archived=False):
    sql = 'select * from manual_edges where (? or archived=0)'
    values = [include_archived]
    if ref is not None:
        refs.parse(ref)
        sql += ' and (source_ref=? or target_ref=?)'
        values += [ref, ref]
    return [decode(row, 'edge') for row in con.execute(sql + ' order by id', values)]
