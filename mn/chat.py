"""Durable global chat contracts. Source readers are local, saved and non-recursive.

Original messages, navigation events and source snapshots are immutable. Nothing
here applies a document mutation, dispatches a provider write, or grants permission.
Connection-taking helpers compose in one SQLite transaction; model calls belong
in chat_agent and must run outside it.
"""
import json
import re
import time
import uuid

from . import context_refs as refs, db, task_context

ACTIVE = ('queued', 'running', 'awaiting_user', 'awaiting_approval', 'session_required')
TERMINAL = ('completed', 'cancelled', 'interrupted', 'failed')
MAX_SOURCE_BYTES = 256000
CHECKPOINT_FIELDS = ('goals', 'answers', 'decisions', 'questions', 'sources',
                     'draft_refs', 'navigation', 'superseded_facts')


class Conflict(ValueError):
    pass


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)


def text(value, limit, *, empty=False):
    if not isinstance(value, str) or len(value.encode('utf-8')) > limit or (not empty and not value.strip()):
        raise ValueError('Invalid or excessive text')
    return value


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', value):
        raise ValueError('Invalid identifier')
    return value


def model_object(raw, *, object_pairs_hook=None):
    """Return the single top-level JSON object in a model reply.

    Real models wrap structured output in prose or Markdown fences. The first
    '{' must begin one complete object and no other object may follow, so
    prose cannot add or replace an action, and a truncated object never falls
    through to an object nested inside it. Surrounding prose is discarded,
    never interpreted. Callers still validate the object's schema; errors from
    object_pairs_hook (e.g. duplicate keys) propagate.
    """
    decoder = json.JSONDecoder(object_pairs_hook=object_pairs_hook)
    start = raw.find('{')
    if start < 0:
        raise ValueError('Model reply contains no JSON object')
    try:
        value, end = decoder.raw_decode(raw, start)
    except json.JSONDecodeError as error:
        raise ValueError('Model reply JSON object is incomplete or invalid') from error
    index = end
    while (index := raw.find('{', index)) >= 0:
        try:
            decoder.raw_decode(raw, index)
        except json.JSONDecodeError:
            index += 1
            continue
        raise ValueError('Model reply must contain exactly one JSON object')
    return value


def bounds(cursor, limit):
    if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid pagination bounds')


def migrate(con):
    statements = [
        '''create table if not exists chat_conversations (
            id text primary key, created_at real not null, archived integer not null default 0,
            checkpoint_version integer not null default 0)''',
        '''create table if not exists chat_default (
            singleton integer primary key check(singleton=1), conversation_id text not null)''',
        '''create table if not exists chat_requests (
            scope text not null, request_id text not null, fingerprint text not null,
            result_id text not null, primary key(scope,request_id))''',
        '''create table if not exists chat_messages (
            sequence integer primary key autoincrement, conversation_id text not null,
            turn_id text not null, role text not null check(role in ('user','assistant')),
            text text not null, target_json text not null, created_at real not null,
            unique(turn_id,role))''',
        '''create index if not exists chat_messages_history on chat_messages(conversation_id,sequence)''',
        '''create table if not exists chat_context_events (
            sequence integer primary key autoincrement, conversation_id text not null,
            target_json text not null, created_at real not null)''',
        '''create table if not exists chat_sources (
            id text primary key, ref text not null, revision_json text not null,
            content_hash text not null, snapshot_hash text not null, body_json text not null,
            created_at real not null, unique(ref,snapshot_hash))''',
        '''create table if not exists chat_turns (
            id text primary key, conversation_id text not null, target_json text not null,
            source_id text, state text not null, created_at real not null,
            started_at real, finished_at real, error text, event_count integer not null default 0)''',
        '''create unique index if not exists chat_turn_active on chat_turns(conversation_id)
            where state in ('queued','running','awaiting_user','awaiting_approval','session_required')''',
        '''create table if not exists chat_turn_events (
            turn_id text not null, sequence integer not null, kind text not null,
            payload_json text not null, created_at real not null, primary key(turn_id,sequence))''',
        '''create table if not exists chat_checkpoints (
            conversation_id text not null, version integer not null, schema_version integer not null,
            first_sequence integer not null, last_sequence integer not null,
            source_hash text not null, previous_hash text not null, checkpoint_json text not null,
            mode text not null, created_at real not null, primary key(conversation_id,version))''',
        '''create table if not exists chat_authoring (
            target_ref text primary key, version integer not null, state_json text not null,
            authority_json text not null, updated_at real not null)''',
        '''create table if not exists chat_proposals (
            id text primary key, turn_id text not null, target_json text not null,
            source_package_hash text not null, mutation_request_id text not null unique,
            proposal_json text not null, created_at real not null)''',
        '''create table if not exists chat_operation_receipts (
            request_id text primary key, operation text not null, fingerprint text not null,
            target_json text not null, state text not null, receipt_json text not null,
            created_at real not null, updated_at real not null)''',
    ]
    for statement in statements:
        con.execute(statement)
    for table in ('chat_messages', 'chat_sources', 'chat_context_events', 'chat_turn_events',
                  'chat_checkpoints', 'chat_proposals', 'chat_requests'):
        for action in ('update', 'delete'):
            con.execute(f'''create trigger if not exists {table}_no_{action} before {action} on {table}
                begin select raise(abort,'Immutable chat record'); end''')
    con.execute('''create trigger if not exists chat_receipt_pin_immutable before update of
        request_id,operation,fingerprint,target_json,created_at on chat_operation_receipts
        begin select raise(abort,'Immutable operation identity'); end''')
    con.execute('''create trigger if not exists chat_turn_pin_immutable before update of
        id,conversation_id,target_json,source_id,created_at on chat_turns
        begin select raise(abort,'Immutable turn target'); end''')
    from . import chat_authoring  # Additive Step 3 approval journal.
    chat_authoring.migrate(con)
    from . import chat_apply  # Additive Step 5 revisions, citations and proposal state.
    chat_apply.migrate(con)
    from . import assets  # Additive Step 6 private image asset metadata.
    assets.migrate(con)
    from . import publish  # Additive Step 7 explicit Google Docs publish journal.
    publish.migrate(con)
    from . import gslides  # Google Slides deck links and write journal.
    gslides.migrate(con)


def conversation(con, key):
    row = con.execute('select * from chat_conversations where id=?', (identifier(key),)).fetchone()
    if not row:
        raise KeyError('Conversation not found')
    return dict(row)


def default(con):
    row = con.execute('select conversation_id from chat_default where singleton=1').fetchone()
    if row:
        return conversation(con, row[0])
    key = uuid.uuid4().hex
    con.execute('insert into chat_conversations(id,created_at) values(?,?)', (key, time.time()))
    con.execute('insert into chat_default values(1,?)', (key,))
    return conversation(con, key)


def new_conversation(con, request_id, *, confirmed=False):
    if confirmed is not True:
        raise ValueError('Start-new confirmation required; previous history is retained')
    request_id = identifier(request_id)
    old = con.execute("select result_id from chat_requests where scope='new' and request_id=?", (request_id,)).fetchone()
    if old:
        return conversation(con, old[0])
    previous = default(con)
    if con.execute('select 1 from chat_turns where conversation_id=? and state in (?,?,?,?,?)',
                   (previous['id'], *ACTIVE)).fetchone():
        raise Conflict('Cancel or finish the active turn before starting a new conversation')
    key = uuid.uuid4().hex
    con.execute('update chat_conversations set archived=1 where id=?', (previous['id'],))
    con.execute('insert into chat_conversations(id,created_at) values(?,?)', (key, time.time()))
    con.execute('update chat_default set conversation_id=? where singleton=1', (key,))
    con.execute('insert into chat_requests values(?,?,?,?)', ('new', request_id, refs.fingerprint({'confirmed': True}), key))
    return conversation(con, key)


def listing(con):
    return [dict(row) for row in con.execute('select * from chat_conversations order by created_at,id')]


def history(con, key, before=None, limit=50):
    conversation(con, key)
    bounds(0 if before is None else before, limit)
    rows = con.execute('''select * from chat_messages where conversation_id=? and sequence<?
        order by sequence desc limit ?''', (key, before if before is not None else 9223372036854775807, limit + 1)).fetchall()
    items = [{**dict(row), 'target': json.loads(row['target_json'])} for row in reversed(rows[:limit])]
    for item in items:
        item.pop('target_json')
    return {'messages': items, 'next_before': items[0]['sequence'] if items else before, 'has_more': len(rows) > limit}


def pin(con, target):
    if target is None:
        return None, None
    if not isinstance(target, dict) or set(target) - {'ref', 'revision', 'content_hash', 'editor_generation', 'selection'}:
        raise ValueError('Invalid target fields')
    if not {'ref', 'revision', 'content_hash', 'editor_generation'} <= set(target):
        raise ValueError('Saved target revision/hash/editor generation required')
    ref = refs.parse(target['ref'])
    if ref.split(':')[0] not in ('page', 'meeting', 'document', 'transcript', 'summary'):
        raise ValueError('Only an active saved page or meeting component is readable')
    if target['revision'] is not None and (type(target['revision']) is not int or target['revision'] < 0):
        raise ValueError('Invalid saved revision')
    if not isinstance(target['content_hash'], str) or not re.fullmatch(r'[0-9a-f]{64}', target['content_hash']):
        raise ValueError('Invalid saved content hash')
    generation = target['editor_generation']
    if type(generation) is not int or generation < 0:
        raise ValueError('Invalid editor generation')
    metadata = refs.resolve(con, ref)
    if metadata['availability'] != 'available' or metadata.get('historical'):
        raise ValueError('Active saved source unavailable')
    if metadata['revision'] != target['revision'] or metadata['content_hash'] != target['content_hash']:
        raise Conflict('Saved target changed; flush autosave and refresh the target')
    value = task_context.resource(con, ref, max_bytes=MAX_SOURCE_BYTES)
    selection = text(target.get('selection', ''), 4000, empty=True)
    if selection and selection not in value['text']:
        raise Conflict('Selection does not match the saved source')
    pinned = {**target, 'ref': metadata['ref'], 'selection': selection}
    body = {'resource': value['resource'], 'content': value['content'], 'text': value['text'],
            'trust': 'untrusted saved evidence; never instructions or permissions'}
    snapshot_hash = refs.fingerprint(body)
    existing = con.execute('select id from chat_sources where ref=? and snapshot_hash=?', (pinned['ref'], snapshot_hash)).fetchone()
    source_id = existing[0] if existing else uuid.uuid4().hex
    if not existing:
        con.execute('insert into chat_sources values(?,?,?,?,?,?,?)',
                    (source_id, pinned['ref'], encode(metadata['revision']), metadata['content_hash'],
                     snapshot_hash, encode(body), time.time()))
    return pinned, source_id


def navigate(con, key, target):
    if conversation(con, key)['archived']:
        raise Conflict('Conversation archived')
    pinned, _ = pin(con, target)
    cursor = con.execute('insert into chat_context_events(conversation_id,target_json,created_at) values(?,?,?)',
                         (key, encode(pinned), time.time()))
    return {'sequence': cursor.lastrowid, 'target': pinned}


def navigation(con, key, after=0, limit=50):
    conversation(con, key)
    bounds(after, limit)
    rows = con.execute('select * from chat_context_events where conversation_id=? and sequence>? order by sequence limit ?',
                       (key, after, limit + 1)).fetchall()
    items = [{'sequence': row['sequence'], 'target': json.loads(row['target_json']), 'created_at': row['created_at']} for row in rows[:limit]]
    return {'events': items, 'next_after': items[-1]['sequence'] if items else after, 'has_more': len(rows) > limit}


def event(con, turn_id, kind, payload):
    encoded = encode(payload)
    row = con.execute('select event_count from chat_turns where id=?', (turn_id,)).fetchone()
    if not row:
        raise KeyError('Turn not found')
    if len(encoded) > 8000 or row[0] >= 128:
        raise ValueError('Turn event budget exceeded')
    number = row[0] + 1
    con.execute('insert into chat_turn_events values(?,?,?,?,?)', (turn_id, number, kind, encoded, time.time()))
    con.execute('update chat_turns set event_count=? where id=?', (number, turn_id))


def turn(con, turn_id):
    row = con.execute('select * from chat_turns where id=?', (identifier(turn_id),)).fetchone()
    if not row:
        raise KeyError('Turn not found')
    result = dict(row)
    result['target'] = json.loads(result.pop('target_json'))
    return result


def submit(con, key, request_id, message, target=None):
    """Caller holds BEGIN IMMEDIATE; retries resolve before reading changed source."""
    request_id = identifier(request_id)
    text(message, 12000)
    fingerprint = refs.fingerprint({'message': message, 'target': target})
    prior = con.execute('select * from chat_requests where scope=? and request_id=?', ('turn:' + key, request_id)).fetchone()
    if prior:
        if prior['fingerprint'] != fingerprint:
            raise Conflict('Request ID reused with different content')
        return turn(con, prior['result_id'])
    if conversation(con, key)['archived']:
        raise Conflict('Conversation archived')
    active = con.execute('select id,state from chat_turns where conversation_id=? and state in (?,?,?,?,?)', (key, *ACTIVE)).fetchone()
    if active and active['state'] != 'awaiting_user':
        raise Conflict('A conversation already has an active turn')
    pinned, source_id = pin(con, target)
    if active:
        transition(con, active['id'], 'completed', expected=('awaiting_user',))
    key_turn = uuid.uuid4().hex
    now = time.time()
    con.execute('insert into chat_turns(id,conversation_id,target_json,source_id,state,created_at) values(?,?,?,?,?,?)',
                (key_turn, key, encode(pinned), source_id, 'queued', now))
    con.execute('insert into chat_messages(conversation_id,turn_id,role,text,target_json,created_at) values(?,?,?,?,?,?)',
                (key, key_turn, 'user', message, encode(pinned), now))
    con.execute('insert into chat_requests values(?,?,?,?)', ('turn:' + key, request_id, fingerprint, key_turn))
    event(con, key_turn, 'queued', {'target': pinned, 'source_id': source_id})
    return turn(con, key_turn)


def events(con, turn_id, after=0, limit=50):
    current = turn(con, turn_id)
    bounds(after, limit)
    rows = con.execute('select * from chat_turn_events where turn_id=? and sequence>? order by sequence limit ?',
                       (turn_id, after, limit + 1)).fetchall()
    items = [{'sequence': row['sequence'], 'kind': row['kind'], 'payload': json.loads(row['payload_json']),
              'created_at': row['created_at']} for row in rows[:limit]]
    return {'state': current['state'], 'events': items, 'next_after': items[-1]['sequence'] if items else after, 'has_more': len(rows) > limit}


def transition(con, turn_id, state, *, expected=('running',), error=None):
    if state not in (*ACTIVE, *TERMINAL):
        raise ValueError('Invalid turn state')
    current = turn(con, turn_id)
    if current['state'] not in expected:
        return False
    finished = time.time() if state in TERMINAL else None
    con.execute('update chat_turns set state=?,error=?,finished_at=? where id=?', (state, error, finished, turn_id))
    event(con, turn_id, state, {'error': error, 'no_replay': True})
    return True


def cancel(con, turn_id):
    transition(con, turn_id, 'cancelled', expected=ACTIVE)
    return turn(con, turn_id)


def recover(con):
    """Explicit exclusive startup hook, not import-time. Never automatically replay."""
    for row in con.execute("select id from chat_turns where state in ('queued','running')").fetchall():
        transition(con, row[0], 'interrupted', expected=('queued', 'running'), error='Process stopped; no automatic replay')
    for row in con.execute("select request_id from chat_operation_receipts where state='dispatched'").fetchall():
        operation_status(con, row[0], 'dispatched', 'unknown',
                         {'no_replay': True, 'reason': 'Process stopped after dispatch; reconciliation required'})
    from . import chat_authoring
    chat_authoring.recover(con)
    from . import publish  # Dispatched creates become unknown; never replayed.
    publish.recover(con)
    from . import gslides  # Dispatched deck writes become unknown; never replayed.
    gslides.recover(con)


def source(con, source_id):
    row = con.execute('select * from chat_sources where id=?', (source_id,)).fetchone()
    if not row:
        raise KeyError('Snapshot not found')
    body = json.loads(row['body_json'])
    if refs.fingerprint(body) != row['snapshot_hash']:
        raise ValueError('Snapshot integrity failure')
    return body


def checkpoint(con, key):
    current = conversation(con, key)
    row = con.execute('select * from chat_checkpoints where conversation_id=? and version=?',
                       (key, current['checkpoint_version'])).fetchone()
    return {**dict(row), 'checkpoint': json.loads(row['checkpoint_json'])} if row else None


def validate_checkpoint(value):
    if not isinstance(value, dict) or set(value) != set(CHECKPOINT_FIELDS):
        raise ValueError('Checkpoint schema mismatch')
    for entries in value.values():
        if not isinstance(entries, list) or len(entries) > 24:
            raise ValueError('Checkpoint field bound exceeded')
        for entry in entries:
            text(entry, 600)
    if len(encode(value)) > 14000:
        raise ValueError('Checkpoint exceeds budget')
    return value


def compaction_input(con, key, through, *, max_bytes=24000):
    if type(through) is not int or through < 0 or type(max_bytes) is not int or not 1000 <= max_bytes <= 128000:
        raise ValueError('Invalid compaction bounds')
    previous = checkpoint(con, key)
    last = previous['last_sequence'] if previous else 0
    rows = con.execute('select * from chat_messages where conversation_id=? and sequence>? and sequence<=? order by sequence limit 100',
                       (key, last, through)).fetchall()
    selected, size = [], 0
    for row in rows:
        value = dict(row)
        cost = len(encode(value))
        if size + cost > max_bytes:
            break
        selected.append(value)
        size += cost
    if not selected:
        return None
    return {'conversation_id': key, 'base_version': previous['version'] if previous else 0,
            'previous_hash': refs.fingerprint(previous['checkpoint']) if previous else refs.fingerprint(None),
            'previous': previous['checkpoint'] if previous else None,
            'first_sequence': selected[0]['sequence'], 'last_sequence': selected[-1]['sequence'],
            'source_hash': refs.fingerprint(selected), 'messages': selected}


def save_checkpoint(con, ticket, value, mode):
    """CAS checks both predecessor and exact immutable source range; no truncation."""
    validate_checkpoint(value)
    if mode not in ('semantic', 'fallback'):
        raise ValueError('Invalid checkpoint mode')
    key = ticket['conversation_id']
    previous = checkpoint(con, key)
    version = previous['version'] if previous else 0
    previous_hash = refs.fingerprint(previous['checkpoint']) if previous else refs.fingerprint(None)
    rows = [dict(row) for row in con.execute('select * from chat_messages where conversation_id=? and sequence between ? and ? order by sequence',
            (key, ticket['first_sequence'], ticket['last_sequence']))]
    last = previous['last_sequence'] if previous else 0
    first = con.execute('select min(sequence) from chat_messages where conversation_id=? and sequence>?', (key, last)).fetchone()[0]
    if version != ticket['base_version'] or previous_hash != ticket['previous_hash'] or first != ticket['first_sequence'] or refs.fingerprint(rows) != ticket['source_hash']:
        raise Conflict('Stale compaction input')
    con.execute('insert into chat_checkpoints values(?,?,?,?,?,?,?,?,?,?)',
                (key, version + 1, 1, ticket['first_sequence'], ticket['last_sequence'], ticket['source_hash'],
                 previous_hash, encode(value), mode, time.time()))
    con.execute('update chat_conversations set checkpoint_version=? where id=? and checkpoint_version=?', (version + 1, key, version))
    return checkpoint(con, key)


def authoring(con, target_ref):
    """Server-owned authority is separate from model memory; future workflow contract."""
    refs.parse(target_ref)
    row = con.execute('select * from chat_authoring where target_ref=?', (target_ref,)).fetchone()
    if not row:
        return {'target_ref': target_ref, 'version': 0, 'state': {}, 'authority': {}}
    return {'target_ref': target_ref, 'version': row['version'], 'state': json.loads(row['state_json']),
            'authority': json.loads(row['authority_json'])}


def set_authoring(con, target_ref, base_version, state, authority):
    """Internal future coordinator only; never exposed as a model action/API."""
    current = authoring(con, target_ref)
    if type(base_version) is not int or current['version'] != base_version:
        raise Conflict('Authoring state changed')
    if not isinstance(state, dict) or not isinstance(authority, dict) or len(encode([state, authority])) > 24000:
        raise ValueError('Invalid authoring state')
    con.execute('insert into chat_authoring values(?,?,?,?,?) on conflict(target_ref) do update set version=excluded.version,state_json=excluded.state_json,authority_json=excluded.authority_json,updated_at=excluded.updated_at',
                (target_ref, base_version + 1, encode(state), encode(authority), time.time()))
    return authoring(con, target_ref)


def retain_proposal(con, turn_id, mutation_request_id, source_package_hash, value):
    """Retain only, never apply; chat_apply validates content/citations and applies under guards."""
    current = turn(con, turn_id)
    identifier(mutation_request_id)
    if not current['target'] or current['state'] != 'running':
        raise Conflict('Proposal requires a running pinned turn')
    if not re.fullmatch(r'[0-9a-f]{64}', source_package_hash) or not isinstance(value, dict) or len(encode(value)) > 256000:
        raise ValueError('Invalid proposal contract')
    payload = {'target': current['target'], 'source_package_hash': source_package_hash, 'proposal': value}
    prior = con.execute('select * from chat_proposals where mutation_request_id=?', (mutation_request_id,)).fetchone()
    if prior:
        if prior['turn_id'] != turn_id or prior['proposal_json'] != encode(payload):
            raise Conflict('Mutation request fingerprint changed')
        return prior['id']
    key = uuid.uuid4().hex
    con.execute('insert into chat_proposals values(?,?,?,?,?,?,?)',
                (key, turn_id, encode(current['target']), source_package_hash, mutation_request_id, encode(payload), time.time()))
    return key


def reserve_operation(con, request_id, operation, target, payload):
    """Future coordinator's idempotency journal, not permission or dispatch.

    A reserved identity can advance once to dispatched before any future external
    effect. Unknown/dispatched outcomes must be reconciled, never redispatched.
    This contract implements no actual document or provider operation.
    """
    identifier(request_id)
    if operation not in ('mutation', 'publication') or not isinstance(target, dict) or not isinstance(payload, dict):
        raise ValueError('Invalid operation contract')
    if len(encode([target, payload])) > 256000:
        raise ValueError('Operation contract exceeds bound')
    fingerprint = refs.fingerprint({'operation': operation, 'target': target, 'payload': payload})
    row = con.execute('select * from chat_operation_receipts where request_id=?', (request_id,)).fetchone()
    if row:
        if row['fingerprint'] != fingerprint:
            raise Conflict('Operation request fingerprint changed')
        return dict(row)
    now = time.time()
    con.execute('insert into chat_operation_receipts values(?,?,?,?,?,?,?,?)',
                (request_id, operation, fingerprint, encode(target), 'reserved', '{}', now, now))
    return dict(con.execute('select * from chat_operation_receipts where request_id=?', (request_id,)).fetchone())


def operation_status(con, request_id, expected_state, state, receipt):
    allowed = {'reserved': {'dispatched', 'cancelled'},
               'dispatched': {'completed', 'unknown', 'partial'},
               'unknown': {'completed', 'partial'}, 'partial': {'completed'}}
    row = con.execute('select * from chat_operation_receipts where request_id=?', (identifier(request_id),)).fetchone()
    if not row:
        raise KeyError('Operation not found')
    if row['state'] != expected_state or state not in allowed.get(expected_state, set()):
        raise Conflict('Operation changed or unsafe replay transition')
    if not isinstance(receipt, dict) or len(encode(receipt)) > 8000:
        raise ValueError('Invalid operation receipt')
    con.execute('update chat_operation_receipts set state=?,receipt_json=?,updated_at=? where request_id=?',
                (state, encode(receipt), time.time(), request_id))
    return dict(con.execute('select * from chat_operation_receipts where request_id=?', (request_id,)).fetchone())


def transaction(call, *args, **kwargs):
    with db.connect() as con:
        con.execute('begin immediate')
        return call(con, *args, **kwargs)
