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
    for row in con.execute('select id from meetings').fetchall():
        ensure(con, row['id'])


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
        return ensure(con, mid)


def save(con, mid, body):
    richdoc.validate(body)
    from . import context_refs
    current = ensure(con, mid)
    context_refs.validate_links(con, body, current['body'])
    con.execute('update meeting_documents set body_json=?,revision=revision+1,updated_at=? where meeting_id=?',
                (json.dumps(body), time.time(), mid))
    con.execute('update meeting_note_aliases set revision=revision+1 where meeting_id=?', (mid,))
    context_refs.replace_index(con, 'document:' + mid, body)
    return ensure(con, mid)


def update(mid, revision, body):
    richdoc.validate(body)
    with db.connect() as con:
        con.execute('begin immediate')
        current = ensure(con, mid)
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
