"""Single meeting-note authority; legacy rows remain immutable migration provenance."""
import copy
import json
import time
import uuid

from . import db, richdoc, workspace


def blocks(body):
    for node in body.get('content', []):
        if node['type'] in ('paragraph', 'heading', 'codeBlock'):
            yield node
        else:
            yield from blocks(node)


def migrate(con):
    con.execute('''create table if not exists meeting_documents (
        meeting_id text primary key references meetings(id), body_json text not null,
        body_version integer not null default 1, revision integer not null default 0,
        created_at real not null, updated_at real not null)''')
    con.execute('''create table if not exists meeting_note_aliases (
        id integer primary key autoincrement, meeting_id text not null,
        offset_s real, created_at real not null, workstream_id text,
        revision integer not null default 0, block_ids text not null)''')
    for name, definition in (('editor_epoch', 'integer not null default 0'),
                             ('editor_until', 'real not null default 0'),
                             ('generation', 'integer not null default 0')):
        if name not in {row['name'] for row in con.execute('pragma table_info(meeting_documents)')}:
            con.execute(f'alter table meeting_documents add column {name} {definition}')
    con.execute('''create table if not exists meeting_document_revisions (
        meeting_id text not null, revision integer not null, body_json text not null,
        kind text not null, provenance_json text not null, created_at real not null,
        primary key(meeting_id,revision))''')
    con.execute('''create table if not exists meeting_document_sources (
        meeting_id text not null, id text not null, kind text not null,
        payload_json text not null, created_at real not null, primary key(meeting_id,id))''')
    con.execute('''create table if not exists meeting_document_candidates (
        meeting_id text not null, id text not null, generation integer not null,
        base_revision integer not null, editor_epoch integer not null,
        source_hash text not null, body_json text not null, coverage_json text not null,
        provenance_json text not null, created_at real not null, primary key(meeting_id,id))''')
    for table in ('meeting_document_revisions', 'meeting_document_sources', 'meeting_document_candidates'):
        for action in ('update', 'delete'):
            con.execute(f'''create trigger if not exists {table}_immutable_{action}
                before {action} on {table} begin select raise(abort,'Immutable meeting history'); end''')
    for row in con.execute('select id from meetings').fetchall():
        current = ensure(con, row['id'])
        checkpoint(con, current, 'migration')
        capture_authored(con, current)
        # Preserve historical summaries as resources; migration never rewrites the editor.
        for summary in con.execute('select * from summaries where meeting_id=?', (row['id'],)).fetchall():
            retain_source(con, row['id'], 'summary', dict(summary))
        if con.execute("select 1 from sqlite_master where name='overview_sources'").fetchone():
            for published in con.execute("select * from overview_sources where id=? or id like ?", ('document:' + row['id'], 'note:' + row['id'] + ':%')).fetchall():
                payload = dict(published)
                retain_source(con, row['id'], 'finished_authored_snapshot', payload)
                # Older cached versions may no longer exist in the mutable editor.
                # Preserve their exact rendition with a stable historic-only block.
                revision_row = con.execute('select body_json from meeting_document_revisions where meeting_id=? and revision=?', (row['id'], payload['revision'])).fetchone()
                generated_snapshot = bool(revision_row and any((node.get('attrs', {}).get('timing') or {}).get('kind') == 'generated'
                                          for node in blocks(json.loads(revision_row['body_json']))))
                if not generated_snapshot and payload['revision'] != current['revision'] and payload['text'].strip():
                    block_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'meeting-authored:' + fingerprint(payload)))
                    block = {'type': 'paragraph', 'attrs': {'blockId': block_id,
                             'timing': {'kind': 'authored', 'authoredAt': payload['date']}},
                             'content': [{'type': 'text', 'text': payload['text']}]}
                    retain_source(con, row['id'], 'authored', {'revision': payload['revision'],
                                  'block': block, 'provenance': 'cached_finished_authored_snapshot'})


def annotate(body, metadata):
    result = copy.deepcopy(body)
    for node in blocks(result):
        node.setdefault('attrs', {}).update(blockId=str(uuid.uuid4()), timing=copy.deepcopy(metadata))
    return result


def ensure(con, mid):
    row = con.execute('select * from meeting_documents where meeting_id=?', (mid,)).fetchone()
    if row:
        return workspace.decode(row)
    meeting = con.execute('select * from meetings where id=?', (mid,)).fetchone()
    if not meeting:
        raise KeyError('Meeting not found')
    content = []
    for note in con.execute('select * from notes where meeting_id=? order by offset_s,id', (mid,)).fetchall():
        body = workspace.decode(note)['body']
        body = annotate(body, {'kind': 'legacy', 'legacyNoteId': note['id'],
            'authoredAt': note['created_at'], 'offset': note['offset_s'],
            'workstreamId': note['workstream_id']})
        content.extend(body['content'])
        ids = [node['attrs']['blockId'] for node in blocks(body)]
        con.execute('insert or ignore into meeting_note_aliases values(?,?,?,?,?,?,?)',
                    (note['id'], mid, note['offset_s'], note['created_at'], note['workstream_id'], note['revision'], json.dumps(ids)))
    body = {'type': 'doc', 'content': content or [{'type': 'paragraph'}]}
    richdoc.validate(body)
    now = time.time()
    con.execute('insert into meeting_documents(meeting_id,body_json,created_at,updated_at) values(?,?,?,?)',
                (mid, json.dumps(body), now, now))
    if con.execute("select 1 from sqlite_master where name='context_links'").fetchone():
        from . import context_refs
        context_refs.replace_index(con, 'document:' + mid, body)
    return workspace.decode(con.execute('select * from meeting_documents where meeting_id=?', (mid,)).fetchone())


def read(mid):
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        checkpoint(con, current, 'original')
        capture_authored(con, current)
        return current


def save(con, mid, body, kind='authored', provenance=None):
    richdoc.validate(body)
    from . import context_refs
    current = ensure(con, mid)
    checkpoint(con, current, 'original')
    capture_authored(con, current)
    body = normalize_authored(body, current['body']) if kind == 'authored' else copy.deepcopy(body)
    context_refs.validate_links(con, body, body if kind == 'restore' else current['body'])
    con.execute('update meeting_documents set body_json=?,revision=revision+1,editor_epoch=editor_epoch+1,updated_at=? where meeting_id=?',
                (json.dumps(body), time.time(), mid))
    con.execute('update meeting_note_aliases set revision=revision+1 where meeting_id=?', (mid,))
    context_refs.replace_index(con, 'document:' + mid, body)
    result = ensure(con, mid)
    checkpoint(con, result, kind, provenance)
    capture_authored(con, result)
    if kind == 'authored':
        capture_generated_edits(con, current, result)
    return result


def update(mid, revision, body):
    richdoc.validate(body)
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        body = normalize_authored(body, current['body'])
        for node in blocks(body):
            for timing in [node.get('attrs', {}).get('timing'), *(node.get('attrs', {}).get('provenance') or [])]:
                if not timing:
                    continue
                if timing.get('workstreamId') is not None:
                    workspace.require_stream(con, timing['workstreamId'])
                if timing.get('legacyNoteId') is not None and not con.execute('select 1 from notes where id=? and meeting_id=?', (timing['legacyNoteId'], mid)).fetchone():
                    raise ValueError('Unknown legacy timing source')
        if current['revision'] != revision:
            raise workspace.Conflict(current)
        return save(con, mid, body)


def add(mid, text, offset, body=None):
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        now = time.time()
        meeting = con.execute('select * from meetings where id=?', (mid,)).fetchone()
        timing = {'kind': 'recording' if meeting['status'] == 'recording' else 'authored', 'authoredAt': now}
        if timing['kind'] == 'recording':
            timing['offset'] = offset
        addition = annotate(body if body is not None else richdoc.from_markdown(text), timing)
        ids = [node['attrs']['blockId'] for node in blocks(addition)]
        # Alias IDs share the historical namespace even for databases populated after init.
        next_id = con.execute('select max(value)+1 from (select coalesce(max(id),0) value from notes union all select coalesce(max(id),0) from meeting_note_aliases)').fetchone()[0]
        save(con, mid, {'type': 'doc', 'content': current['body']['content'] + addition['content']})
        con.execute('insert into meeting_note_aliases(id,meeting_id,offset_s,created_at,block_ids) values(?,?,?,?,?)',
                    (next_id, mid, offset, now, json.dumps(ids)))
        return next_id


def alias(con, mid, nid):
    document = ensure(con, mid)
    row = con.execute('select * from meeting_note_aliases where meeting_id=? and id=?', (mid, nid)).fetchone()
    if not row:
        raise KeyError('Note not found')
    ids = set(json.loads(row['block_ids']))
    # Grouping is projected through stable IDs; deleted blocks are never resurrected.
    ids.update(node.get('attrs', {}).get('blockId') for node in blocks(document['body'])
               if (node.get('attrs', {}).get('timing') or {}).get('legacyNoteId') == nid)
    def selected(node):
        if node['type'] in ('paragraph', 'heading', 'codeBlock'):
            return copy.deepcopy(node) if node.get('attrs', {}).get('blockId') in ids else None
        children = [result for child in node.get('content', []) if (result := selected(child))]
        return {**copy.deepcopy(node), 'content': children} if children else None
    content = [value for node in document['body']['content'] if (value := selected(node))]
    body = {'type': 'doc', 'content': content or [{'type': 'paragraph'}]}
    meeting = con.execute('select workstream_id from meetings where id=?', (mid,)).fetchone()
    return {**dict(row), 'body': body, 'text': richdoc.to_markdown(body),
            'effective_workstream_id': row['workstream_id'] or meeting[0] or 'other',
            'document_revision': document['revision'], 'block_ids': [node.get('attrs', {}).get('blockId') for node in blocks(body) if node.get('attrs', {}).get('blockId')]}


def edit_alias(mid, nid, revision, body, stream_id):
    richdoc.validate(body)
    with db.connect() as con:
        con.execute('begin immediate')
        current = alias(con, mid, nid)
        if current['revision'] != revision:
            raise workspace.Conflict(current)
        if stream_id is not None:
            workspace.require_stream(con, stream_id)
        old_ids = set(current['block_ids'])
        document = ensure(con, mid)
        old_blocks = [node for node in blocks(document['body']) if node.get('attrs', {}).get('blockId') in old_ids]
        metadata = copy.deepcopy(old_blocks[0].get('attrs', {}).get('timing')) if old_blocks else {'kind': 'authored', 'authoredAt': time.time()}
        metadata['workstreamId'] = stream_id
        replacement = annotate(body, metadata)
        if old_blocks:
            replacement_blocks = list(blocks(replacement))
            for old, new in zip(old_blocks, replacement_blocks):
                new['attrs']['blockId'] = old['attrs']['blockId']
        inserted = False
        def replace(node):
            nonlocal inserted
            if node['type'] in ('paragraph', 'heading', 'codeBlock'):
                if node.get('attrs', {}).get('blockId') not in old_ids:
                    return [node]
                if inserted:
                    return []
                inserted = True
                return replacement['content']
            children = [value for child in node.get('content', []) for value in replace(child)]
            return [{**node, 'content': children}] if children else []
        content = [value for node in document['body']['content'] for value in replace(node)]
        if not inserted:
            content += replacement['content']
        updated = {'type': 'doc', 'content': content or [{'type': 'paragraph'}]}
        save(con, mid, updated)
        con.execute('update meeting_note_aliases set workstream_id=?,block_ids=? where id=? and meeting_id=?',
                    (stream_id, json.dumps([node['attrs']['blockId'] for node in blocks(replacement)]), nid, mid))
        return alias(con, mid, nid)


def notes(mid):
    """Compatibility projections read current document, never historical rows."""
    with db.connect() as con:
        con.execute('begin immediate')
        document = ensure(con, mid)
        aliases = [alias(con, mid, row[0]) for row in con.execute(
            'select id from meeting_note_aliases where meeting_id=? order by offset_s,id', (mid,)).fetchall()]
        covered = {block_id for note in aliases for block_id in note['block_ids']}
        extra = [node for node in blocks(document['body']) if node.get('attrs', {}).get('blockId') not in covered]
        if extra and any(richdoc.to_markdown({'type': 'doc', 'content': [node]}).strip() for node in extra):
            body = {'type': 'doc', 'content': extra}
            aliases.append({'id': 'document', 'meeting_id': mid, 'offset_s': None, 'body': body,
                            'text': richdoc.to_markdown(body), 'revision': document['revision']})
        return aliases


def markdown(body, annotations=False):
    """Preserve block formatting. Timing annotations are comments, not invented spoken text."""
    return richdoc.to_markdown(body, annotations=annotations)


def fingerprint(value):
    from .context_refs import fingerprint as digest
    return digest(value)


def checkpoint(con, document, kind, provenance=None):
    con.execute('insert or ignore into meeting_document_revisions values(?,?,?,?,?,?)',
                (document['meeting_id'], document['revision'], json.dumps(document['body']),
                 kind, json.dumps(provenance or {}), document['updated_at']))


def retain_source(con, mid, kind, payload):
    key = kind + ':' + fingerprint(payload)
    con.execute('insert or ignore into meeting_document_sources values(?,?,?,?,?)',
                (mid, key, kind, json.dumps(payload), time.time()))
    return key


def normalize_authored(body, previous):
    result = copy.deepcopy(body)
    old = {node.get('attrs', {}).get('blockId'): node for node in blocks(previous)}
    for node in blocks(result):
        attrs = node.setdefault('attrs', {})
        attrs.setdefault('blockId', str(uuid.uuid4()))
        if not attrs['blockId']:
            attrs['blockId'] = str(uuid.uuid4())
        before = old.get(attrs['blockId'])
        generated_join = next((timing for timing in attrs.get('provenance') or []
                               if timing.get('kind') == 'generated'), None)
        if generated_join and any(previous_node.get('attrs', {}).get('timing') == generated_join
                                  for previous_node in blocks(previous)):
            # A mixed authored/generated join must not launder generated prose.
            attrs['timing'] = copy.deepcopy(generated_join)
        elif before and (before.get('attrs', {}).get('timing') or {}).get('kind') == 'generated':
            # Generated identity cannot be relabeled original by a client or recovery draft.
            attrs['timing'] = copy.deepcopy(before['attrs']['timing'])
        elif (attrs.get('timing') or {}).get('kind') == 'generated':
            timing = attrs['timing']
            if not any(previous_node.get('attrs', {}).get('timing') == timing for previous_node in blocks(previous)):
                raise ValueError('Unknown generated block provenance')
        elif before and before.get('attrs', {}).get('timing'):
            # Stable block identity also pins its first-authoring clock/channel.
            attrs['timing'] = copy.deepcopy(before['attrs']['timing'])
        elif not attrs.get('timing'):
            attrs['timing'] = {'kind': 'authored', 'authoredAt': time.time()}
    richdoc.validate(result)
    return result


def block_structure(body, block_id):
    def selected(node):
        if node.get('attrs', {}).get('blockId') == block_id:
            return copy.deepcopy(node)
        indexed = [(index, value) for index, child in enumerate(node.get('content', [])) if (value := selected(child))]
        children = [value for _, value in indexed]
        if not children:
            return None
        result = copy.deepcopy(node)
        if node['type'] == 'orderedList':
            result.setdefault('attrs', {})['start'] = node.get('attrs', {}).get('start', 1) + indexed[0][0]
        if node['type'] in ('listItem', 'taskItem') and children[0]['type'] != 'paragraph':
            children.insert(0, {'type': 'paragraph'})
        return {**result, 'content': children}
    return selected(body)


def capture_authored(con, document):
    for node in blocks(document['body']):
        if (node.get('attrs', {}).get('timing') or {}).get('kind') != 'generated':
            if richdoc.to_markdown({'type': 'doc', 'content': [node]}, plain=True).strip():
                retain_source(con, document['meeting_id'], 'authored',
                              {'revision': document['revision'], 'block': node,
                               'structure': block_structure(document['body'], node.get('attrs', {}).get('blockId'))})


def capture_generated_edits(con, previous, document):
    old = {node.get('attrs', {}).get('blockId'): node for node in blocks(previous['body'])}
    for node in blocks(document['body']):
        key = node.get('attrs', {}).get('blockId')
        if (node.get('attrs', {}).get('timing') or {}).get('kind') != 'generated':
            continue
        block_id = node.get('attrs', {}).get('blockId')
        old_structure = block_structure(previous['body'], block_id) if block_id else None
        new_structure = block_structure(document['body'], block_id) if block_id else None
        if old_structure == new_structure:
            continue
        # Entire user-corrected block is retained as an authored overlay, never
        # mislabeled original recording evidence or silently erased on regeneration.
        retain_source(con, document['meeting_id'], 'authored_overlay',
                      {'revision': document['revision'], 'block': node,
                       'structure': block_structure(document['body'], key),
                       'provenance': 'user_edit_of_generated', 'base_hash': fingerprint(old.get(key))})


def historic_block(con, mid, block_id, revision=None):
    for row in con.execute('select revision,body_json from meeting_document_revisions where meeting_id=? and (? is null or revision=?) order by revision desc', (mid, revision, revision)):
        for node in blocks(json.loads(row['body_json'])):
            if node.get('attrs', {}).get('blockId') == block_id:
                return {'revision': row['revision'], 'block': node}
    for row in con.execute("select payload_json from meeting_document_sources where meeting_id=? and kind in ('authored','authored_overlay')", (mid,)):
        item = json.loads(row['payload_json'])
        if item['block'].get('attrs', {}).get('blockId') == block_id and (revision is None or item['revision'] == revision):
            return {'revision': item['revision'], 'block': item['block']}
    return None


def history(mid, before=None, limit=30):
    if type(limit) is not int or not 1 <= limit <= 100 or before is not None and (type(before) is not int or before < 0):
        raise ValueError('Invalid history bounds')
    with db.connect() as con:
        current = ensure(con, mid)
        rows = [dict(row) for row in con.execute('select revision,kind,provenance_json,created_at from meeting_document_revisions where meeting_id=? and revision<? order by revision desc limit ?',
                (mid, before if before is not None else current['revision'] + 1, limit + 1))]
        return {'revisions': [{**row, 'provenance': json.loads(row['provenance_json'])} for row in rows[:limit]],
                'next_before': rows[limit - 1]['revision'] if len(rows) > limit else None}


def revision(mid, number):
    with db.connect() as con:
        ensure(con, mid)
        return workspace.decode(con.execute('select * from meeting_document_revisions where meeting_id=? and revision=?', (mid, number)).fetchone())


def restore(mid, base_revision, number, editor_epoch):
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        if current['revision'] != base_revision or current['editor_epoch'] != editor_epoch:
            raise workspace.Conflict(current)
        original = workspace.decode(con.execute('select * from meeting_document_revisions where meeting_id=? and revision=?', (mid, number)).fetchone())
        return save(con, mid, original['body'], 'restore', {'restored_revision': number})


def editor_activity(mid, base_revision):
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        if current['revision'] != base_revision:
            raise workspace.Conflict(current)
        con.execute('update meeting_documents set editor_epoch=editor_epoch+1,editor_until=? where meeting_id=?', (time.time() + 120, mid))
        return ensure(con, mid)


def authored_sources(con, mid):
    originals = [json.loads(row['payload_json']) for row in con.execute("select payload_json from meeting_document_sources where meeting_id=? and kind in ('authored','authored_overlay') order by created_at,id", (mid,))]
    # Generated revisions are captured too, so the blocks a generation wrote (including the
    # stale "retained" copies older generations made) would echo back as authored notes.
    # Skip captures of a block exactly as an earlier generated revision left it.
    text = lambda node: richdoc.to_markdown({'type': 'doc', 'content': [node]}, plain=True).strip()
    echoes = {}
    for row in con.execute("select revision,body_json from meeting_document_revisions where meeting_id=? and kind='generated'", (mid,)):
        for node in blocks(json.loads(row['body_json'])):
            pair = (node.get('attrs', {}).get('blockId'), text(node))
            echoes[pair] = min(echoes.get(pair, row['revision']), row['revision'])
    # Snapshots are captured on every save, so one block yields one entry per keystroke
    # burst. Only the latest capture of each block is the user's note.
    unique = {}
    for item in originals:
        key = item['block'].get('attrs', {}).get('blockId') or fingerprint([item['block'], item.get('structure')])
        if item.get('provenance') != 'user_edit_of_generated' and echoes.get((key, text(item['block'])), float('inf')) <= item['revision']:
            continue
        unique[key] = item
    return list(unique.values())


def generation_snapshot(mid, source):
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        checkpoint(con, current, 'original')
        capture_authored(con, current)
        if any((node.get('attrs', {}).get('timing') or {}).get('kind') != 'generated'
               and not node.get('attrs', {}).get('blockId') for node in blocks(current['body'])):
            current = save(con, mid, current['body'])
        con.execute('update meeting_documents set generation=generation+1 where meeting_id=?', (mid,))
        current = ensure(con, mid)
        segments = [dict(row) for row in con.execute('select * from segments where meeting_id=? and source=? order by idx', (mid, source))]
        transcript_id = retain_source(con, mid, 'transcript', {'source': source, 'segments': segments})
        originals = [item for item in authored_sources(con, mid) if item['block'].get('attrs', {}).get('blockId')]
        summary = con.execute('select revision from summaries where meeting_id=? and source=?', (mid, source)).fetchone()
        return {'document': current, 'source': source, 'segments': segments,
                'summary_revision': summary['revision'] if summary else None,
                'transcript_id': transcript_id, 'originals': originals,
                'source_hash': fingerprint([source, segments, originals])}


def candidate(mid, snapshot, body, coverage, model):
    richdoc.validate(body)
    key = uuid.uuid4().hex
    with db.connect() as con:
        con.execute('begin immediate')
        for section in snapshot.get('condensed_sections', []):
            retain_source(con, mid, 'generated_section', section)
        con.execute('insert into meeting_document_candidates values(?,?,?,?,?,?,?,?,?,?)',
            (mid, key, snapshot['document']['generation'], snapshot['document']['revision'],
             snapshot['document']['editor_epoch'], snapshot['source_hash'], json.dumps(body),
             json.dumps(coverage), json.dumps({'model': model, 'source': snapshot['source'],
             'transcript_id': snapshot['transcript_id'], 'originals': snapshot['originals']}), time.time()))
    return key


def candidates(mid, after=0, limit=20):
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('Invalid candidate bounds')
    with db.connect() as con:
        ensure(con, mid)
        return [decode_candidate(row) for row in con.execute('select * from meeting_document_candidates where meeting_id=? and generation>? order by generation limit ?', (mid, after, limit))]


def sources(mid, after='', limit=30):
    if not isinstance(after, str) or len(after) > 100 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid original bounds')
    with db.connect() as con:
        ensure(con, mid)
        rows = [dict(row) for row in con.execute('select id,kind,created_at from meeting_document_sources where meeting_id=? and id>? order by id limit ?', (mid, after, limit + 1))]
        return {'sources': rows[:limit], 'next_after': rows[limit - 1]['id'] if len(rows) > limit else None}


def source(mid, key):
    with db.connect() as con:
        value = dict(con.execute('select * from meeting_document_sources where meeting_id=? and id=?', (mid, key)).fetchone() or {})
        if not value:
            raise KeyError('Original source not found')
        value['payload'] = json.loads(value.pop('payload_json'))
        return value


def decode_candidate(row):
    value = workspace.decode(row)
    value['coverage'] = json.loads(value.pop('coverage_json'))
    value['provenance'] = json.loads(value.pop('provenance_json'))
    return value


def apply_candidate(mid, key, base_revision, editor_epoch, automatic=False):
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
        capture_authored(con, current)
        value = decode_candidate(con.execute('select * from meeting_document_candidates where meeting_id=? and id=?', (mid, key)).fetchone())
        source = value['provenance']['source']
        segments = [dict(row) for row in con.execute('select * from segments where meeting_id=? and source=? order by idx', (mid, source))]
        actual = fingerprint([source, segments, [item for item in authored_sources(con, mid) if item['block'].get('attrs', {}).get('blockId')]])
        meeting = con.execute('select status,transcript_source from meetings where id=?', (mid,)).fetchone()
        if (meeting['status'] == 'recording' or meeting['transcript_source'] not in (None, source)
                or current['revision'] != base_revision or current['editor_epoch'] != editor_epoch
                or current['generation'] != value['generation'] or actual != value['source_hash']
                or current['revision'] != value['base_revision']
                or automatic and (current['editor_epoch'] != value['editor_epoch']
                    or current['editor_until'] > time.time()
                    or con.execute("select 1 from meeting_document_revisions where meeting_id=? and kind='generated'", (mid,)).fetchone()
                    or any((node.get('attrs', {}).get('timing') or {}).get('kind') == 'generated' for node in blocks(current['body'])))):
            raise workspace.Conflict(current)
        return save(con, mid, value['body'], 'generated', {'candidate_id': key,
                    'source_hash': value['source_hash'], 'coverage': value['coverage']})
