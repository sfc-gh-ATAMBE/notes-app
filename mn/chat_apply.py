"""Step 5: revision-safe agent writes, Undo and evidence citations.

Only server-validated structured actions (draft/edit) reach this module, and only
when the user's own request carries editing intent (decided here, server-side,
conservatively). Writes are local-only. Each mutation:
  * binds the turn's pinned target ref, revision, content hash, editor generation
    and evidence package hash, plus a deterministic mutation request ID;
  * is reserved in the Step 1 operation journal (idempotent on request ID and
    fingerprint), recorded as dispatched and completed in the SAME transaction as
    the write, so restart/cancel can never leave a half-applied or replayable edit;
  * applies only if the target is unchanged (revision + hash) and no unsaved
    editor activity lease is active; otherwise the proposal is retained for
    review/rebase and nothing is written.
Prior page bodies are recorded in immutable note_page_revisions before any apply;
meeting documents reuse meeting_document revisions/provenance. Undo writes a NEW
revision. Citation records live outside prose; the body carries only opaque
citation IDs on an allowlisted mark, and numbering derives from document order.
Mechanical validation proves a quote exists verbatim at the stated locator in the
pinned source; it cannot prove the claim is entailed by that quote.
"""
import copy
import json
import re
import time
import uuid

from . import authorship, chat, context_refs as refs, db, richdoc

LEASE_SECONDS = 120
MAX_SECTIONS = 24
MAX_BLOCKS = 400
MAX_SPANS = 80
MAX_OPS = 40
LIMITATION = ('Citations are checked mechanically: each quote exists verbatim in the pinned source '
              'version at the stated locator. This cannot prove the claim follows from the quote; '
              'review the evidence before relying on it.')
_EDIT = re.compile(r'^\s*(?:(?:please|pls|ok|okay|now|can you|could you|would you|will you|go ahead and)[\s,]+)*'
                   r'(?:draft|write|edit|rewrite|revise|add|insert|append|delete|remove|replace|change|update|'
                   r'fix|shorten|expand|reword|rephrase|reorder|restructure|cite|correct|tighten|condense)\b', re.I)
_DRAFT = re.compile(r'^\s*(?:(?:please|pls|ok|okay|now|can you|could you|would you|go ahead and)[\s,]+)*'
                    r'(?:draft|write)\b', re.I)
_NUMERIC = re.compile(r'[0-9%$\u20ac\u00a3]')
_SEGMENT = re.compile(r'^\[([0-9]+(?:\.[0-9]+)?) - ([0-9]+(?:\.[0-9]+)?)\]')


class Refused(ValueError):
    """Structured action rejected before any write; reported to the user, not retried."""


def migrate(con):
    con.execute('''create table if not exists note_page_revisions (
        page_id text not null, revision integer not null, title text not null, body_json text not null,
        kind text not null, provenance_json text not null, created_at real not null,
        primary key(page_id,revision))''')
    con.execute('''create table if not exists page_editor_activity (
        page_id text primary key, revision integer not null, until real not null)''')
    con.execute('''create table if not exists chat_citations (
        id text primary key, target_ref text not null, source_id text not null, source_ref text not null,
        source_title text not null, source_version_json text not null, snapshot_hash text not null,
        package_hash text, quote text not null, locator_json text not null, timestamp_json text not null,
        retrieved_at real not null, created_at real not null)''')
    con.execute('''create table if not exists chat_document_sources (
        target_ref text not null, revision integer not null, sources_json text not null,
        created_at real not null, primary key(target_ref,revision))''')
    con.execute('''create table if not exists chat_proposal_state (
        proposal_id text primary key, state text not null, detail_json text not null, updated_at real not null)''')
    con.execute('''create table if not exists chat_drafts (
        target_ref text not null, package_hash text not null, request_id text not null,
        revision integer not null, created_at real not null, primary key(target_ref,package_hash))''')
    authorship.migrate(con)
    for table in ('note_page_revisions', 'chat_citations', 'chat_document_sources', 'chat_drafts'):
        for action in ('update', 'delete'):
            con.execute(f'''create trigger if not exists {table}_no_{action} before {action} on {table}
                begin select raise(abort,'Immutable revision/citation record'); end''')


# ---------------------------------------------------------------- intent / targets

def edit_intent(message):
    return bool(_EDIT.match(message or ''))


def draft_intent(message):
    return bool(_DRAFT.match(message or ''))


def editable(ref):
    """Writable chat targets: a Note/Document page or a whole meeting document."""
    return bool(ref) and (re.fullmatch(r'page:[A-Za-z0-9_-]{1,200}', ref) or re.fullmatch(r'document:[A-Za-z0-9_-]{1,200}', ref))


def current_body(con, ref):
    key = ref.split(':')[1]
    if ref.startswith('page:'):
        row = con.execute('select body_json from note_pages where id=?', (key,)).fetchone()
    else:
        row = con.execute('select body_json from meeting_documents where meeting_id=?', (key,)).fetchone()
    if not row:
        raise KeyError('Target not found')
    return json.loads(row[0])


def pinned_body(con, turn):
    """Body exactly as pinned by the turn (verified against its content hash)."""
    target = turn['target']
    if turn['source_id']:
        content = chat.source(con, turn['source_id']).get('content')
        body = content.get('body') if isinstance(content, dict) else None
        if isinstance(body, dict) and refs.fingerprint(body) == target['content_hash']:
            return body
    body = current_body(con, target['ref'])
    return body if refs.fingerprint(body) == target['content_hash'] else None


def blank(body):
    return not richdoc.to_markdown(body, plain=True).strip()


def lease_active(con, ref):
    key = ref.split(':')[1]
    now = time.time()
    if ref.startswith('page:'):
        row = con.execute('select a.until from page_editor_activity a join note_pages p on p.id=a.page_id '
                          'where a.page_id=? and a.revision=p.revision', (key,)).fetchone()
    else:
        row = con.execute('select editor_until from meeting_documents where meeting_id=?', (key,)).fetchone()
    return bool(row and row[0] > now)


def page_activity(con, key, base_revision):
    """Unsaved local editing lease. A save (any revision change) ends it."""
    row = con.execute('select revision from note_pages where id=?', (key,)).fetchone()
    if not row:
        raise KeyError('Page not found')
    if row[0] != base_revision:
        raise chat.Conflict('Page changed; activity lease ignored')
    con.execute('insert into page_editor_activity values(?,?,?) on conflict(page_id) do update set '
                'revision=excluded.revision,until=excluded.until', (key, base_revision, time.time() + LEASE_SECONDS))
    return {'page_id': key, 'revision': base_revision, 'lease_seconds': LEASE_SECONDS}


def clear_activity(con, key):
    con.execute('update page_editor_activity set until=0 where page_id=?', (key,))


# ---------------------------------------------------------------- evidence

def evidence(con, turn):
    """Only sources pinned to this turn: the approved package (if ready) and the active snapshot."""
    from . import chat_authoring
    target = turn['target'] or {}
    ref = target.get('ref')
    items, package = {}, None

    def add(source_id, entry_ref, package_hash, section):
        if source_id in items:
            return
        body = chat.source(con, source_id)  # Integrity-checked snapshot.
        row = con.execute('select * from chat_sources where id=?', (source_id,)).fetchone()
        resource = body.get('resource') or {}
        source_ref = resource.get('ref') if isinstance(resource.get('ref'), str) else entry_ref
        locator = resource.get('locator') if isinstance(resource.get('locator'), (str, dict)) else None
        text = body.get('text') if isinstance(body.get('text'), str) else ''
        items[source_id] = {
            'source_id': source_id, 'ref': source_ref or entry_ref, 'entry_ref': entry_ref,
            'title': str(resource.get('title') or source_ref or entry_ref)[:200],
            'section': str(resource.get('section') or section)[:200], 'locator': locator,
            'provider': resource.get('provider') or 'local', 'text': text,
            'snapshot_hash': row['snapshot_hash'], 'package_hash': package_hash,
            'version': json.loads(row['revision_json']), 'content_hash': row['content_hash'],
            'retrieved_at': body.get('retrieved_at') if isinstance(body.get('retrieved_at'), (int, float)) else row['created_at'],
            'url': resource.get('url') if isinstance(resource.get('url'), str) else None}

    if ref and ref.startswith('page:'):
        state = chat.authoring(con, ref)['state']
        if state.get('state') == 'ready_to_draft':
            package = chat_authoring.evidence_package(con, ref)
            for entry in package['evidence']:
                for section in entry['sections']:
                    add(section['source_id'], entry['ref'], package['package_hash'], section['id'])
    if turn['source_id']:
        add(turn['source_id'], ref, None, 'active')
    return package, items


def summary(items):
    return [{'source_id': item['source_id'], 'ref': item['ref'], 'title': item['title'], 'section': item['section'],
             'locator': item['locator'], 'characters': len(item['text']),
             'timed': item['ref'].startswith('transcript:')} for item in items.values()]


def meeting_date(con, mid):
    row = con.execute('select rec_started_at,start_ts,created_at from meetings where id=?', (mid,)).fetchone()
    stamp = row and (row['rec_started_at'] or row['start_ts'] or row['created_at'])
    return time.strftime('%Y-%m-%d', time.localtime(stamp)) if stamp else None


def cite(con, target_ref, item, value):
    if not isinstance(value, dict) or set(value) - {'source_id', 'quote', 'locator'} or 'quote' not in value:
        raise Refused('Invalid citation fields')
    quote = value['quote']
    if not isinstance(quote, str) or not 8 <= len(quote.strip()) <= 1000:
        raise Refused('Citation quote must be an exact excerpt of 8-1000 characters')
    locator = value.get('locator')
    allowed = {None, item['section'], item['source_id']}
    if isinstance(item['locator'], str):
        allowed.add(item['locator'])
    if locator not in allowed:
        raise Refused('Citation locator is not present in the pinned evidence')
    start = item['text'].find(quote)
    if start < 0:
        raise Refused('Citation quote not found in the pinned source text')
    end = start + len(quote)
    position = {'section': item['section'], 'provider_locator': item['locator'],
                'char_start': start, 'char_end': end}
    timestamp = {'kind': 'none', 'note': 'Untimed source; no timestamp is invented'}
    if item['ref'].startswith('transcript:'):
        first = item['text'].rfind('\n', 0, start) + 1
        last = item['text'].rfind('\n', 0, end) + 1
        head, tail = _SEGMENT.match(item['text'][first:]), _SEGMENT.match(item['text'][last:])
        if not head or not tail:
            raise Refused('Transcript quote must lie within timed segments')
        mid = item['ref'].split(':')[1]
        timestamp = {'kind': 'recording_offset', 'offset_seconds': float(head[1]), 'end_seconds': float(tail[2]),
                     'meeting_id': mid, 'meeting_date': meeting_date(con, mid),
                     'note': 'Offset is relative to the recording start'}
        position['segment_start_line'] = item['text'].count('\n', 0, first) + 1
    key = refs.fingerprint({'target': target_ref, 'source': item['source_id'], 'hash': item['snapshot_hash'],
                            'quote': quote, 'start': start})[:32]
    con.execute('insert or ignore into chat_citations values(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (key, target_ref, item['source_id'], item['ref'], item['title'], chat.encode(item['version']),
                 item['snapshot_hash'], item['package_hash'], quote, chat.encode(position), chat.encode(timestamp),
                 item['retrieved_at'], time.time()))
    return key


# ---------------------------------------------------------------- content construction

class Builder:
    """Turns validated model blocks into rich nodes, creating citation records."""

    def __init__(self, con, target_ref, items):
        self.con, self.target_ref, self.items = con, target_ref, items
        self.citations, self.used = [], []
        self.now = time.time()

    def attrs(self, source_refs):
        timing = {'kind': 'generated', 'authoredAt': self.now}
        clean = []
        for ref in dict.fromkeys(source_refs):
            try:
                refs.parse(ref)
                clean.append(ref)
            except ValueError:
                continue
        if clean:
            timing['sourceRefs'] = clean[:100]
        return {'blockId': str(uuid.uuid4()), 'timing': timing}

    def spans(self, values, heading=False):
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_SPANS:
            raise Refused('Each block needs 1-80 spans')
        nodes, source_refs = [], []
        for span in values:
            if not isinstance(span, dict) or set(span) - {'text', 'citations', 'label'} or not isinstance(span.get('text'), str):
                raise Refused('Invalid span')
            text = chat.text(span['text'], 4000)
            citations, label = span.get('citations'), span.get('label')
            if citations is not None and label is not None:
                raise Refused('A claim is either cited or labeled, not both')
            if citations is not None:
                if not isinstance(citations, list) or not 1 <= len(citations) <= 8:
                    raise Refused('Cited claims need 1-8 citations')
                ids = []
                for value in citations:
                    item = self.items.get(value.get('source_id')) if isinstance(value, dict) else None
                    if not item:
                        raise Refused('Citation source is not in the pinned evidence package')
                    ids.append(cite(self.con, self.target_ref, item, value))
                    source_refs.append(item['ref'])
                    self.used.append(item['source_id'])
                ids = list(dict.fromkeys(ids))
                self.citations += ids
                mark = {'type': 'citation', 'attrs': {'ids': ' '.join(ids), 'status': 'cited'}}
            elif label is not None:
                if label not in ('assumption', 'unverified'):
                    raise Refused('Claim label must be assumption or unverified')
                mark = {'type': 'citation', 'attrs': {'ids': '', 'status': label}}
            else:
                # Mechanical surrogate: unlabeled generated numbers are treated as empirical.
                if not heading and _NUMERIC.search(text):
                    raise Refused('Numeric statements must be cited or labeled assumption/unverified')
                mark = None
            nodes.append({'type': 'text', 'text': text, **({'marks': [mark]} if mark else {})})
        return nodes, source_refs

    def block(self, value):
        if not isinstance(value, dict):
            raise Refused('Invalid block')
        kind = value.get('type')
        if kind == 'heading' and set(value) <= {'type', 'level', 'spans'}:
            level = value.get('level', 2)
            if level not in (1, 2, 3):
                raise Refused('Heading level must be 1-3')
            nodes, sources = self.spans(value.get('spans'), heading=True)
            return [{'type': 'heading', 'attrs': {'level': level, **self.attrs(sources)}, 'content': nodes}]
        if kind == 'paragraph' and set(value) <= {'type', 'spans'}:
            nodes, sources = self.spans(value.get('spans'))
            return [{'type': 'paragraph', 'attrs': self.attrs(sources), 'content': nodes}]
        if kind == 'bullet' and set(value) <= {'type', 'items'}:
            items = value.get('items')
            if not isinstance(items, list) or not 1 <= len(items) <= 50:
                raise Refused('Bullet blocks need 1-50 items')
            content = []
            for spans in items:
                nodes, sources = self.spans(spans)
                content.append({'type': 'listItem', 'content': [{'type': 'paragraph', 'attrs': self.attrs(sources), 'content': nodes}]})
            return [{'type': 'bulletList', 'content': content}]
        if kind == 'image' and set(value) <= {'type', 'asset', 'alt', 'caption'}:
            return [self.image(value)]
        raise Refused('Unsupported block type')

    def image(self, value):
        """Agents may move/caption images already in this document; never invent assets."""
        from . import assets
        asset_id = value.get('asset')
        if asset_id not in assets.image_ids(current_body(self.con, self.target_ref)):
            raise Refused('Image asset is not already in this document')
        meta = assets.metadata(self.con, asset_id)
        alt = chat.text(value.get('alt') or '', 500) if value.get('alt') else ''
        attrs = {'asset': asset_id, 'alt': alt, 'width': meta['width'], 'height': meta['height']}
        if value.get('caption') is not None:
            attrs['caption'] = chat.text(value['caption'], 1000)
        node = {'type': 'image', 'attrs': attrs}
        try:
            richdoc.image_attrs(attrs)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        return node

    def blocks(self, values):
        if not isinstance(values, list) or len(values) > MAX_BLOCKS:
            raise Refused('Invalid block list')
        return [node for value in values for node in self.block(value)]

    def heading(self, text, level=2):
        return {'type': 'heading', 'attrs': {'level': level, **self.attrs([])}, 'content': [{'type': 'text', 'text': text}]}


def validate_section(value):
    if not isinstance(value, dict) or set(value) - {'heading', 'blocks'} or not isinstance(value.get('blocks'), list):
        raise Refused('Invalid draft section')
    if value.get('heading') is not None:
        chat.text(value['heading'], 300)
    return value


def assemble_draft(builder, sections, package):
    """Transactional assembly: all sections validated, then the whole body validated once."""
    if not isinstance(sections, list) or not 1 <= len(sections) <= MAX_SECTIONS:
        raise Refused('A draft needs 1-24 sections')
    content = []
    for section in map(validate_section, sections):
        if section.get('heading'):
            content.append(builder.heading(section['heading']))
        content += builder.blocks(section['blocks'])
    open_items = (package or {}).get('open_items') or []
    if open_items:
        content.append(builder.heading('Open questions (unanswered)'))
        content.append({'type': 'bulletList', 'content': [{'type': 'listItem', 'content': [
            {'type': 'paragraph', 'attrs': builder.attrs([]), 'content': [
                {'type': 'text', 'text': item['text'], 'marks': [{'type': 'citation', 'attrs': {'ids': '', 'status': 'unverified'}}]}]}]}
            for item in open_items[:30]]})
    if sum(1 for _ in blocks(content)) > MAX_BLOCKS:
        raise Refused('Draft exceeds the block limit')
    body = {'type': 'doc', 'content': content or [{'type': 'paragraph'}]}
    richdoc.validate(body)
    return body


def blocks(content):
    for node in content:
        if node['type'] in ('paragraph', 'heading', 'codeBlock'):
            yield node
        else:
            yield from blocks(node.get('content', []))


def plan_edit(builder, top, operations):
    """Bounded top-level operations; untouched blocks (IDs/timing/provenance) are copied verbatim."""
    if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_OPS:
        raise Refused('An edit needs 1-40 operations')
    planned, touched = [], set()
    for op in operations:
        if not isinstance(op, dict) or op.get('op') not in ('replace_block', 'insert_after', 'delete_block'):
            raise Refused('Unsupported edit operation')
        index = op.get('index')
        expected = {'op', 'index'} | ({'blocks'} if op['op'] != 'delete_block' else set())
        if set(op) != expected or type(index) is not int:
            raise Refused('Invalid edit operation fields')
        low = -1 if op['op'] == 'insert_after' else 0
        if not low <= index < len(top):
            raise Refused('Edit operation index out of range')
        if op['op'] != 'insert_after':
            if index in touched:
                raise Refused('One replace/delete per block')
            touched.add(index)
        nodes = builder.blocks(op['blocks']) if op['op'] != 'delete_block' else []
        if op['op'] != 'delete_block' and not nodes:
            raise Refused('Operation needs content')
        planned.append({'op': op['op'], 'index': index,
                        'anchor': refs.fingerprint(top[index]) if index >= 0 else None, 'nodes': nodes})
    return planned


def apply_plan(top, planned):
    replaced = {item['index']: item for item in planned if item['op'] != 'insert_after'}
    inserts = {}
    for item in planned:
        if item['op'] == 'insert_after':
            inserts.setdefault(item['index'], []).extend(item['nodes'])
    result = copy.deepcopy(inserts.get(-1, []))
    for index, node in enumerate(top):
        if index in replaced:
            result += copy.deepcopy(replaced[index]['nodes'])
        else:
            result.append(copy.deepcopy(node))
        result += copy.deepcopy(inserts.get(index, []))
    return {'type': 'doc', 'content': result or [{'type': 'paragraph'}]}


def rebase_plan(top, planned):
    """Re-anchor operations by exact block fingerprint in the latest body, or refuse."""
    prints = [refs.fingerprint(node) for node in top]
    moved = []
    for item in planned:
        if item['anchor'] is None:
            moved.append(item)
            continue
        found = [index for index, value in enumerate(prints) if value == item['anchor']]
        if len(found) != 1:
            raise chat.Conflict('A block this edit targets changed or is ambiguous; review and edit manually')
        moved.append({**item, 'index': found[0]})
    return moved


# ---------------------------------------------------------------- sources consulted

def sources_at(con, ref, revision):
    row = con.execute('select sources_json from chat_document_sources where target_ref=? and revision<=? '
                      'order by revision desc limit 1', (ref, revision if revision is not None else 0)).fetchone()
    return json.loads(row[0]) if row else []


def consulted(con, ref, items, package, prior):
    result = {entry['ref']: entry for entry in prior}
    coverage = {entry['ref']: entry for entry in (package or {}).get('evidence', [])}
    for item in items.values():
        if item['entry_ref'] == ref:
            continue  # The document itself is not a consulted source.
        meta = refs.resolve(con, item['entry_ref'])
        entry = result.setdefault(item['entry_ref'], {
            'ref': item['entry_ref'], 'title': str(meta.get('title') or item['title'])[:200],
            'kind': item['entry_ref'].split(':')[0], 'href': refs.href(item['entry_ref']),
            'versions': [], 'coverage': (coverage.get(item['entry_ref']) or {}).get('coverage'),
            'retrieved_at': item['retrieved_at']})
        version = {'section': item['section'], 'version': item['version'], 'snapshot_hash': item['snapshot_hash'],
                   'retrieved_at': item['retrieved_at']}
        if version not in entry['versions'] and len(entry['versions']) < 12:
            entry['versions'].append(version)
    return list(result.values())[:40]


# ---------------------------------------------------------------- apply / undo

def write(con, ref, body, kind, provenance):
    """Caller holds BEGIN IMMEDIATE with guards checked. Returns (before, after) revisions."""
    from . import meeting_document
    key = ref.split(':')[1]
    richdoc.validate(body)
    if ref.startswith('page:'):
        row = con.execute('select * from note_pages where id=?', (key,)).fetchone()
        previous = json.loads(row['body_json'])
        refs.validate_links(con, body, previous)
        now = time.time()
        # Immutable history: prior body is recorded BEFORE the agent write.
        con.execute('insert or ignore into note_page_revisions values(?,?,?,?,?,?,?)',
                    (key, row['revision'], row['title'], row['body_json'], 'prior', '{}', row['updated_at']))
        con.execute('update note_pages set body_json=?,revision=revision+1,updated_at=? where id=? and revision=?',
                    (json.dumps(body), now, key, row['revision']))
        con.execute('insert into note_page_revisions values(?,?,?,?,?,?,?)',
                    (key, row['revision'] + 1, row['title'], json.dumps(body), kind, chat.encode(provenance), now))
        refs.replace_index(con, ref, body)
        clear_activity(con, key)
        return row['revision'], row['revision'] + 1
    current = meeting_document.ensure(con, key)
    result = meeting_document.save(con, key, body, kind, provenance)
    return current['revision'], result['revision']


def set_state(con, proposal_id, state, detail):
    con.execute('insert into chat_proposal_state values(?,?,?,?) on conflict(proposal_id) do update set '
                'state=excluded.state,detail_json=excluded.detail_json,updated_at=excluded.updated_at',
                (proposal_id, state, chat.encode(detail), time.time()))


def commit(con, proposal_id, request_id, target, body, sources, kind, provenance, *, check_lease=True):
    ref = target['ref']
    pin = {'ref': ref, 'revision': target['revision'], 'content_hash': target['content_hash'],
           'editor_generation': target['editor_generation']}
    receipt = chat.reserve_operation(con, request_id, 'mutation', pin,
                                     {'proposal_id': proposal_id, 'body_hash': refs.fingerprint(body), 'kind': kind})
    if receipt['state'] != 'reserved':
        # Duplicate request: report the recorded outcome; never apply twice.
        return {'state': 'duplicate', 'request_id': request_id, 'receipt': json.loads(receipt['receipt_json']),
                'operation_state': receipt['state']}
    meta = refs.resolve(con, ref)
    reason = None
    if meta['availability'] != 'available' or meta.get('historical'):
        reason = 'Target unavailable'
    elif meta['revision'] != target['revision'] or meta['content_hash'] != target['content_hash']:
        reason = 'Target changed since the agent read it'
    elif check_lease and lease_active(con, ref):
        reason = 'Unsaved editor activity on the target'
    if reason:
        detail = {'conflict': True, 'reason': reason, 'ref': ref, 'pinned_revision': target['revision'],
                  'current_revision': meta['revision'], 'request_id': request_id}
        chat.operation_status(con, request_id, 'reserved', 'cancelled', detail)
        if proposal_id:
            set_state(con, proposal_id, 'conflict', detail)
        return {'state': 'conflict', **detail}
    chat.operation_status(con, request_id, 'reserved', 'dispatched', {'proposal_id': proposal_id, 'ref': ref})
    before, after = write(con, ref, body, kind, provenance)
    con.execute('insert or ignore into chat_document_sources values(?,?,?,?)', (ref, after, chat.encode(sources), time.time()))
    detail = {'ref': ref, 'revision_before': before, 'revision_after': after, 'proposal_id': proposal_id,
              'editor_generation': target['editor_generation'], 'request_id': request_id, 'kind': kind}
    chat.operation_status(con, request_id, 'dispatched', 'completed', detail)
    if proposal_id:
        set_state(con, proposal_id, 'applied', detail)
    return {'state': 'applied', **detail}


def execute(con, turn_id, action, message):
    """Inside BEGIN IMMEDIATE for a running turn. Returns (assistant_text, event_kind, payload)."""
    current = chat.turn(con, turn_id)
    target = current['target']
    kind = action['action']
    if not target or not editable(target['ref']):
        raise Refused('Only a Note/Document page or a meeting document can be edited from chat')
    if kind == 'draft' and not draft_intent(message):
        raise Refused('Drafting needs an explicit draft request; nothing was written')
    if kind == 'edit' and not edit_intent(message):
        raise Refused('Your message did not ask for an edit; nothing was written')
    package, items = evidence(con, current)
    base = pinned_body(con, current)
    if base is None:
        raise Refused('Pinned target snapshot unavailable; refresh and retry')
    builder = Builder(con, target['ref'], items)
    if kind == 'draft':
        if not package:
            raise Refused('Drafting requires an authoring workflow that is ready to draft')
        if not blank(base):
            raise Refused('The page already has content; ask for specific edits instead')
        if con.execute('select 1 from chat_drafts where target_ref=? and package_hash=?',
                       (target['ref'], package['package_hash'])).fetchone():
            raise Refused('A draft from this evidence package was already applied; use Undo or ask for edits')
        body = assemble_draft(builder, action['sections'], package)
        title = action.get('title') if isinstance(action.get('title'), str) else refs.resolve(con, target['ref']).get('title')
        evidence_count = len(package.get('evidence') or [])
        body['content'] = authorship.header(builder, title, evidence_count) + body['content']
        richdoc.validate(body)
        credit = {'origin': 'coco', 'evidence': evidence_count, 'edits': 0}
        plan = None
    else:
        plan = plan_edit(builder, base['content'], action['operations'])
        body = apply_plan(base['content'], plan)
        credit = authorship.state(con, target['ref'])
        credit['edits'] += 1
        line = authorship.byline(credit['origin'], credit['evidence'], credit['edits'])
        body['content'] = authorship.apply_byline(builder, body['content'], line)
        richdoc.validate(body)
    request_id = 'mut-' + turn_id
    package_hash = package['package_hash'] if package else refs.fingerprint(None)
    sources = consulted(con, target['ref'], {key: items[key] for key in dict.fromkeys(builder.used)} if kind == 'edit' else items,
                        package, sources_at(con, target['ref'], target['revision']))
    proposal = {'operation': kind, 'body': body, 'plan': plan, 'base_hash': target['content_hash'],
                'citations': builder.citations, 'sources': sources, 'package_hash': package_hash,
                'summary': (action.get('summary') or '')[:500]}
    proposal_id = chat.retain_proposal(con, turn_id, request_id, package_hash, proposal)
    set_state(con, proposal_id, 'proposed', {'request_id': request_id})
    provenance = {'turn_id': turn_id, 'proposal_id': proposal_id, 'package_hash': package_hash,
                  'request_id': request_id, 'generated': True}
    result = commit(con, proposal_id, request_id, target, body, sources,
                    'chat_agent', provenance)
    if result['state'] == 'applied':
        authorship.record(con, target['ref'], credit)
    if result['state'] == 'applied' and kind == 'draft':
        con.execute('insert into chat_drafts values(?,?,?,?,?)', (target['ref'], package_hash, request_id,
                                                               result['revision_after'], time.time()))
    payload = {'proposal_id': proposal_id, 'request_id': request_id, 'ref': target['ref'],
               'operation': kind, 'state': result['state'],
               'revision_before': result.get('revision_before', target['revision']),
               'revision_after': result.get('revision_after'), 'editor_generation': target['editor_generation'],
               'citations': len(builder.citations), 'reason': result.get('reason')}
    label = 'Draft' if kind == 'draft' else 'Edit'
    if result['state'] == 'applied':
        text = (label + ' applied to ' + target['ref'] + ' (revision ' + str(result['revision_after']) + ', '
                + str(len(set(builder.citations))) + ' citations). Undo is available. ' + LIMITATION)
        return text, 'applied', payload
    text = (label + ' not applied: ' + str(result.get('reason') or 'duplicate request') +
            '. The proposal is retained for review; your newer text was not overwritten.')
    return text, 'mutation_conflict', payload


def proposal(con, proposal_id):
    row = con.execute('select * from chat_proposals where id=?', (chat.identifier(proposal_id),)).fetchone()
    if not row:
        raise KeyError('Proposal not found')
    payload = json.loads(row['proposal_json'])
    state = con.execute('select * from chat_proposal_state where proposal_id=?', (proposal_id,)).fetchone()
    return {'id': proposal_id, 'turn_id': row['turn_id'], 'mutation_request_id': row['mutation_request_id'],
            'target': payload['target'], 'proposal': payload['proposal'],
            'state': state['state'] if state else 'proposed',
            'detail': json.loads(state['detail_json']) if state else {}}


def review(con, proposal_id):
    value = proposal(con, proposal_id)
    ref = value['target']['ref']
    meta = refs.resolve(con, ref)
    body = value['proposal']['body']
    return {'id': proposal_id, 'state': value['state'], 'detail': value['detail'], 'target': value['target'],
            'operation': value['proposal']['operation'], 'proposed_markdown': richdoc.to_markdown(body),
            'current_revision': meta['revision'], 'current_content_hash': meta['content_hash'],
            'current_markdown': richdoc.to_markdown(current_body(con, ref)), 'limitation': LIMITATION}


def guard_target(target, ref):
    if not isinstance(target, dict) or target.get('ref') != ref:
        raise chat.Conflict('Rebase/Undo target must be the same page')
    if type(target.get('revision')) is not int or type(target.get('editor_generation')) is not int:
        raise ValueError('Pinned revision and editor generation required')
    return target


def rebase(con, proposal_id, request_id, target):
    """Explicit Apply-on-latest: a NEW guarded proposal against the latest saved revision."""
    chat.identifier(request_id)
    value = proposal(con, proposal_id)
    ref = value['target']['ref']
    guard_target(target, ref)
    prior = con.execute('select receipt_json,state from chat_operation_receipts where request_id=?', (request_id,)).fetchone()
    if prior:
        # Duplicate click/retry: report the recorded outcome, never re-apply.
        return {'state': 'duplicate', 'operation_state': prior['state'], 'receipt': json.loads(prior['receipt_json']),
                'request_id': request_id, 'proposal_id': proposal_id}
    if value['state'] not in ('conflict',):
        raise chat.Conflict('Only a conflicting proposal can be applied on the latest revision')
    latest = current_body(con, ref)
    if refs.fingerprint(latest) != target['content_hash']:
        raise chat.Conflict('Pinned target is not the latest saved revision; refresh and retry')
    if value['proposal']['operation'] == 'draft':
        if not blank(latest):
            raise chat.Conflict('The page now has content; a draft cannot be rebased onto it')
        body = value['proposal']['body']
    else:
        body = apply_plan(latest['content'], rebase_plan(latest['content'], value['proposal']['plan']))
    richdoc.validate(body)
    sources = consulted(con, ref, {}, None, sources_at(con, ref, target['revision']))
    known = {entry['ref'] for entry in sources}
    sources += [entry for entry in value['proposal']['sources'] if entry['ref'] not in known]
    result = commit(con, None, request_id, target, body, sources, 'chat_agent',
                    {'rebased_from': proposal_id, 'request_id': request_id, 'generated': True}, check_lease=False)
    if result['state'] == 'applied':
        set_state(con, proposal_id, 'rebased', {'request_id': request_id, 'revision_after': result['revision_after']})
    return {**result, 'proposal_id': proposal_id}


def discard(con, proposal_id):
    value = proposal(con, proposal_id)
    if value['state'] not in ('conflict', 'proposed'):
        raise chat.Conflict('Only an unapplied proposal can be discarded')
    set_state(con, proposal_id, 'discarded', {'discarded_at': time.time()})
    return proposal(con, proposal_id)


def revision_body(con, ref, number):
    key = ref.split(':')[1]
    if ref.startswith('page:'):
        row = con.execute('select body_json from note_page_revisions where page_id=? and revision=?', (key, number)).fetchone()
    else:
        row = con.execute('select body_json from meeting_document_revisions where meeting_id=? and revision=?', (key, number)).fetchone()
    if not row:
        raise KeyError('Revision not retained')
    return json.loads(row[0])


def undo(con, operation_id, request_id, target):
    """Restore the pre-apply body (and its citation/source state) as a NEW revision."""
    chat.identifier(request_id)
    row = con.execute('select * from chat_operation_receipts where request_id=?', (chat.identifier(operation_id),)).fetchone()
    if not row or row['operation'] != 'mutation' or row['state'] != 'completed':
        raise chat.Conflict('Only a completed agent edit can be undone')
    receipt = json.loads(row['receipt_json'])
    ref = receipt['ref']
    guard_target(target, ref)
    prior = con.execute('select state,receipt_json from chat_operation_receipts where request_id=?', (request_id,)).fetchone()
    if prior:
        return {'state': 'duplicate', 'operation_state': prior['state'], 'receipt': json.loads(prior['receipt_json']),
                'request_id': request_id}
    if True:
        meta = refs.resolve(con, ref)
        if meta['revision'] != receipt['revision_after']:
            raise chat.Conflict('The document changed after this edit; restore from history instead of Undo')
    body = revision_body(con, ref, receipt['revision_before'])
    sources = sources_at(con, ref, receipt['revision_before'])
    kind = 'undo' if ref.startswith('page:') else 'restore'
    return commit(con, None, request_id, target, body, sources, kind,
                  {'undo_of': operation_id, 'restored_revision': receipt['revision_before']}, check_lease=False)


def turn_mutation(con, turn_id):
    row = con.execute('select id from chat_proposals where turn_id=?', (chat.identifier(turn_id),)).fetchone()
    if not row:
        return None
    value = proposal(con, row['id'])
    receipt = con.execute('select state,receipt_json from chat_operation_receipts where request_id=?',
                          (value['mutation_request_id'],)).fetchone()
    return {'proposal_id': value['id'], 'state': value['state'], 'detail': value['detail'],
            'target': value['target'], 'operation': value['proposal']['operation'],
            'request_id': value['mutation_request_id'],
            'operation_state': receipt['state'] if receipt else None,
            'receipt': json.loads(receipt['receipt_json']) if receipt else None}


# ---------------------------------------------------------------- endnotes

def uncited_hints(body):
    hints = []
    for index, node in enumerate(blocks(body.get('content', []))):
        timing = (node.get('attrs') or {}).get('timing') or {}
        texts = [child for child in node.get('content', []) if child.get('type') == 'text']
        if timing.get('kind') == 'generated' or node['type'] == 'codeBlock':
            continue
        plain = ''.join(child['text'] for child in texts if not any(mark['type'] == 'citation' for mark in child.get('marks', [])))
        if _NUMERIC.search(plain):
            hints.append({'block': index, 'excerpt': plain.strip()[:120],
                          'hint': 'Possible empirical claim without a citation (non-blocking)'})
        if len(hints) >= 20:
            break
    return hints


def citation(con, key):
    row = con.execute('select * from chat_citations where id=?', (key,)).fetchone()
    if not row:
        return None
    return {'id': key, 'source_ref': row['source_ref'], 'source_title': row['source_title'],
            'source_href': refs.href(row['source_ref']) if _parses(row['source_ref']) else None,
            'source_version': json.loads(row['source_version_json']), 'snapshot_hash': row['snapshot_hash'],
            'package_hash': row['package_hash'], 'quote': row['quote'], 'locator': json.loads(row['locator_json']),
            'timestamp': json.loads(row['timestamp_json']), 'retrieved_at': row['retrieved_at']}


def _parses(ref):
    try:
        refs.parse(ref)
        return True
    except ValueError:
        return False


def endnotes(con, ref):
    if not editable(ref):
        raise ValueError('Endnotes exist only for pages and meeting documents')
    meta = refs.resolve(con, ref)
    body = current_body(con, ref)
    notes = []
    for key, number in sorted(richdoc.citation_numbers(body).items(), key=lambda pair: pair[1]):
        record = citation(con, key)
        notes.append({'number': number, 'id': key, **(record or {'unresolved': True})})
    sources = list(sources_at(con, ref, meta['revision']))
    known = {entry['ref'] for entry in sources}
    for note in notes:
        if note.get('source_ref') and note['source_ref'] not in known and len(sources) < 60:
            known.add(note['source_ref'])
            sources.append({'ref': note['source_ref'], 'title': note['source_title'], 'kind': note['source_ref'].split(':')[0],
                            'href': note['source_href'], 'versions': [], 'coverage': None, 'retrieved_at': note['retrieved_at']})
    return {'ref': ref, 'revision': meta['revision'], 'endnotes': notes, 'sources': sources,
            'hints': uncited_hints(body), 'limitation': LIMITATION}


def stamp(value):
    return time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(value)) if isinstance(value, (int, float)) else 'unknown'


def clock(seconds):
    seconds = int(seconds)
    return '%02d:%02d:%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60)


def describe_note(note):
    if note.get('unresolved'):
        return 'Citation record unavailable for this document.'
    locator = note['locator']
    where = 'section ' + str(locator.get('section'))
    if locator.get('provider_locator'):
        where += ' (' + (locator['provider_locator'] if isinstance(locator['provider_locator'], str)
                         else json.dumps(locator['provider_locator'], sort_keys=True)) + ')'
    where += ', characters ' + str(locator['char_start']) + '-' + str(locator['char_end'])
    timestamp = note['timestamp']
    when = ('recording offset ' + clock(timestamp['offset_seconds']) + '-' + clock(timestamp['end_seconds'])
            + ' (meeting ' + str(timestamp.get('meeting_date') or 'date unknown') + ')'
            if timestamp.get('kind') == 'recording_offset' else 'untimed source')
    return ('"' + note['quote'].replace('\n', ' ') + '" - ' + note['source_title'] + ' (' + note['source_ref'] + '); '
            + where + '; ' + when + '; source version ' + json.dumps(note['source_version']) + ', snapshot '
            + note['snapshot_hash'][:12] + '; retrieved ' + stamp(note['retrieved_at']) + '.')


def markdown_sections(con, ref):
    """Endnotes then, last, Sources consulted. Same model as the API/UI."""
    value = endnotes(con, ref)
    out = []
    if value['endnotes']:
        out.append('## Endnotes\n\n' + '\n'.join(str(note['number']) + '. ' + describe_note(note) for note in value['endnotes'])
                   + '\n\n_' + LIMITATION + '_')
    if value['sources']:
        lines = []
        for entry in value['sources']:
            versions = ', '.join(str(version.get('section')) + ' @ ' + json.dumps(version.get('version')) for version in entry.get('versions', []))
            lines.append('- ' + entry['title'] + ' (' + entry['ref'] + ')' + (' - coverage ' + entry['coverage'] if entry.get('coverage') else '')
                         + (' - ' + versions if versions else '') + ' - retrieved ' + stamp(entry.get('retrieved_at')))
        out.append('## Sources consulted\n\n' + '\n'.join(lines))
    return '\n\n'.join(out)


def export(ref):
    """Best-effort local Markdown mirror after a committed page write."""
    if not ref or not ref.startswith('page:'):
        return
    from . import workspace
    try:
        workspace.export_page(workspace.read_page(ref.split(':')[1]))
    except (OSError, KeyError, ValueError):
        pass
