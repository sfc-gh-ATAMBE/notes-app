"""Canonical local identities and derived rich-link edges, never a second note store.

All connection-taking functions share the caller's snapshot/transaction. Reads do
not materialize documents, fetch connectors, or consult finish-gated projections.
"""
import hashlib
import json
import re

_ID = r'[A-Za-z0-9_-]{1,200}'
_BLOCK = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
_PATTERN = re.compile(
    rf'(?:page|meeting|todo|resource|client|concept|person|workstream):{_ID}|document:{_ID}(?::{_BLOCK}(?::r[0-9]{{1,10}})?)?'
    rf'|(?:summary):{_ID}:(?:local|zoom|zoom_native)|transcript:{_ID}:(?:local|zoom|live)'
    rf'|note:{_ID}:[1-9][0-9]{{0,18}}|slack:[CDG][A-Z0-9]+:[0-9]{{1,20}}\.[0-9]{{1,10}}')
PREFIX = '#/ref/'


def parse(value):
    if not isinstance(value, str) or not _PATTERN.fullmatch(value):
        raise ValueError('Invalid context reference')
    return value


def internal_ref(href):
    if not isinstance(href, str) or not href.startswith(PREFIX):
        return None
    try:
        return parse(href[len(PREFIX):])
    except ValueError:
        return None


def href(ref):
    return PREFIX + parse(ref)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def resolve(con, ref):
    """Return identity, availability and separate current revision/hash metadata."""
    from . import meeting_document
    parse(ref)
    parts = ref.split(':')
    kind, key = parts[:2]
    result = {'requested_ref': ref, 'ref': ref, 'href': href(ref), 'kind': kind,
              'title': ref, 'availability': 'missing', 'navigation_url': None,
              'revision': None, 'content_hash': None, 'archived': False}
    row = None
    payload = None
    if kind in ('resource', 'client', 'concept'):
        from . import resources
        try:
            payload = resources.read(con, kind, key)
        except KeyError:
            return result
        result.update(title=payload['title'], availability='metadata_only',
                      revision=payload['revision'], archived=payload['archived'],
                      content_hash=fingerprint(payload), metadata=payload,
                      provenance='manual', independently_verified=False,
                      coverage=payload.get('coverage', 'user-supplied entity metadata'),
                      navigation_url=payload.get('url'))
        return result
    elif kind in ('person', 'workstream'):
        table = 'people' if kind == 'person' else 'workstreams'
        row = con.execute(f'select * from {table} where id=?', (key,)).fetchone()
        if row:
            values = dict(row)
            from . import workspace
            archived = bool(values.get('archived', False)) or (kind == 'workstream' and key in workspace.archived_ids(con))
            result.update(title=values['name'], availability='metadata_only',
                          revision=values['revision'], archived=archived,
                          workstream_archived=archived and kind == 'workstream',
                          content_hash=fingerprint(values), coverage='current local entity metadata',
                          navigation_url='#/w/' + key if kind == 'workstream' else None)
        return result
    elif kind == 'page':
        row = con.execute('select p.*,w.archived from note_pages p left join workstreams w on w.id=p.workstream_id where p.id=?', (key,)).fetchone()
        if row:
            payload = json.loads(row['body_json'])
            from . import workspace
            hidden = bool(row['archived']) or row['workstream_id'] in workspace.archived_ids(con)
            result.update(navigation_url='#/p/' + key, deliverable=bool(row['deliverable']),
                          archived=hidden, workstream_archived=hidden)
    elif kind == 'todo':
        row = con.execute('select * from todos where id=?', (key,)).fetchone()
        if row:
            payload = {field: row[field] for field in ('title', 'body', 'meeting_id', 'source_message_key', 'evidence_json')}
            from . import workspace
            hidden = row['workstream_id'] in workspace.archived_ids(con)
            result.update(navigation_url='#/tasks', archived=bool(row['done'] or row['status'] == 'dismissed' or hidden),
                          workstream_archived=hidden)
    elif kind == 'slack':
        rows = con.execute("select * from todos where source='slack' and source_message_key=? order by id", (':'.join(parts[1:]),)).fetchall()
        if rows:
            # Only retained server-owned source metadata, never URLs from editable prose.
            from . import todo_evidence
            url = rows[0]['source_url']
            try:
                todo_evidence.validate({'url': url})
                valid_url = bool(url)
            except (ValueError, TypeError):
                valid_url = False
            payload = [{field: item[field] for field in ('source_message_key', 'source_url', 'source_requester', 'evidence_json')} for item in rows]
            from . import richdoc
            result.update(title='Retained Slack source', availability='retained',
                          navigation_url=url if valid_url and richdoc.safe_url(url) else None,
                          content_hash=fingerprint(payload), coverage='retained evidence only')
        return result
    else:
        meeting = con.execute('select m.*,w.archived from meetings m left join workstreams w on w.id=m.workstream_id where m.id=?', (key,)).fetchone()
        if not meeting:
            return result
        from . import workspace
        hidden = bool(meeting['archived']) or meeting['workstream_id'] in workspace.archived_ids(con)
        result.update(title=meeting['title'], archived=hidden, workstream_archived=hidden)
        url = '#/m/' + key
        if kind == 'meeting':
            row, payload = meeting, dict(meeting)
        elif kind in ('document', 'note'):
            row = con.execute('select * from meeting_documents where meeting_id=?', (key,)).fetchone()
            if row:
                payload = json.loads(row['body_json'])
                nodes = list(meeting_document.blocks(payload))
                if kind == 'note':
                    alias = con.execute('select block_ids from meeting_note_aliases where meeting_id=? and id=?', (key, int(parts[2]))).fetchone()
                    if not alias:
                        return result
                    ids = set(json.loads(alias['block_ids']))
                    selected = [node for node in nodes if node.get('attrs', {}).get('blockId') in ids or (node.get('attrs', {}).get('timing') or {}).get('legacyNoteId') == int(parts[2])]
                    refs = ['document:' + key + ':' + node['attrs']['blockId'] for node in selected]
                    if not refs:
                        refs = ['document:' + key + ':' + block for block in json.loads(alias['block_ids'])]
                    if not refs:
                        return result
                    result.update(ref=refs[0], canonical_refs=refs, href=href(refs[0]), kind='document')
                    parts = refs[0].split(':')
                if len(parts) >= 3:
                    if len(parts) == 4:
                        historic = meeting_document.historic_block(con, key, parts[2], int(parts[3][1:]))
                        if historic is None:
                            return result
                        payload = historic['block']
                        result.update(historical=True, historical_revision=historic['revision'],
                                      historical_body={'type': 'doc', 'content': [payload]})
                        url += '?history=' + str(historic['revision'])
                    else:
                        payload = next((node for node in nodes if node.get('attrs', {}).get('blockId') == parts[2]), None)
                    if payload is None:
                        historic = meeting_document.historic_block(con, key, parts[2])
                        if historic is None:
                            return result
                        payload = historic['block']
                        result.update(historical=True, historical_revision=historic['revision'],
                                      historical_body={'type': 'doc', 'content': [payload]})
                        url += '?history=' + str(historic['revision'])
                    elif not result.get('historical'):
                        url += '?block=' + parts[2]
        elif kind == 'summary':
            row = con.execute('select * from summaries where meeting_id=? and source=?', (key, parts[2])).fetchone()
            payload = row['markdown'] if row else None
            url += '?component=summary&source=' + parts[2]
        elif kind == 'transcript':
            nodes = [dict(item) for item in con.execute('select * from segments where meeting_id=? and source=? order by idx', (key, parts[2]))]
            if nodes:
                row, payload = meeting, nodes
            url += '?component=transcript&source=' + parts[2]
        if row:
            result['navigation_url'] = url
    if row:
        values = dict(row)
        result.update(title=values.get('title', result['title']), availability='available',
                      revision=values.get('revision') if kind != 'transcript' else None, content_hash=fingerprint(payload))
    return result


def origins(con, todo_id):
    """Project verified storage provenance, not editable prose or proposed attachments."""
    row = con.execute('select * from todos where id=?', (todo_id,)).fetchone()
    if not row:
        raise KeyError('TODO not found')
    sources = []
    for kind, value in [('meeting', row['meeting_id']), ('slack', row['source_message_key'] if row['source'] == 'slack' else None)]:
        if not value:
            continue
        try:
            sources.append(resolve(con, kind + ':' + value))
        except ValueError:
            sources.append({'kind': kind, 'ref': None, 'title': str(value),
                            'availability': 'unresolved', 'navigation_url': None, 'href': None})
    return sources


def links(body):
    """Yield authored edges with nearest stable block ID, never recursively read targets."""
    def visit(node, block=None):
        block = node.get('attrs', {}).get('blockId', block)
        for mark in node.get('marks', []):
            if mark.get('type') == 'link':
                target = internal_ref(mark.get('attrs', {}).get('href'))
                if target:
                    yield block or '', target, node.get('text', '')
        for child in node.get('content', []):
            yield from visit(child, block)
    yield from visit(body)


def validate_links(con, body, previous=None):
    """New links require actual records; retained broken links survive future edits."""
    retained = {target for _, target, _ in links(previous or {'content': []})}
    for _, target, _ in links(body):
        if target not in retained and resolve(con, target)['availability'] == 'missing':
            raise ValueError('Internal link target not found: ' + target)
    from . import assets
    assets.validate_refs(con, body)  # Images may only reference stored assets.


def replace_index(con, source_ref, body):
    parse(source_ref)
    con.execute('delete from context_links where source_ref=?', (source_ref,))
    edges = {}
    for block, target, label in links(body):
        edges.setdefault((block, target), []).append(label)
    for (block, target), labels in edges.items():
        # Store original identity so late-resolving/deleted aliases remain intelligible.
        con.execute('insert into context_links values(?,?,?,?)', (source_ref, block, target, ''.join(labels)[:500]))


def migrate(con):
    con.execute('''create table if not exists context_links (
        source_ref text not null, source_block text not null, target_ref text not null,
        label text not null, primary key(source_ref,source_block,target_ref))''')
    con.execute('create index if not exists context_links_target on context_links(target_ref)')
    if con.execute("select 1 from meta where key='context_links_v1'").fetchone():
        return
    for table, field, prefix in [('note_pages', 'id', 'page:'), ('meeting_documents', 'meeting_id', 'document:')]:
        for row in con.execute(f'select {field},body_json from {table}').fetchall():
            replace_index(con, prefix + row[0], json.loads(row[1]))
    con.execute("insert into meta values('context_links_v1',1)")


def graph(con, ref):
    target = resolve(con, ref)
    canonical = target.get('canonical_refs', [target['ref']])
    def matches(candidate):
        if candidate in canonical:
            return True
        if target['kind'] == 'meeting':
            mid = ref.split(':')[1]
            return candidate == 'document:' + mid or candidate.startswith(('document:' + mid + ':', 'summary:' + mid + ':', 'transcript:' + mid + ':'))
        return target['kind'] == 'document' and len(target['ref'].split(':')) == 2 and candidate.startswith(target['ref'] + ':')
    outgoing, incoming = [], []
    source = 'document:' + ref.split(':')[1] if target['kind'] == 'meeting' else target['ref']
    source_refs = set(target.get('canonical_refs', [source]))
    clauses = ['source_ref=?', "source_ref || ':' || source_block in (" + ','.join('?' for _ in source_refs) + ')']
    values = [source, *sorted(source_refs)]
    identities = set([ref, *canonical])
    if target['kind'] in ('document', 'meeting'):
        mid = ref.split(':')[1]
        identities.update('note:' + mid + ':' + str(row[0]) for row in con.execute('select id from meeting_note_aliases where meeting_id=?', (mid,)))
    clauses.append('target_ref in (' + ','.join('?' for _ in identities) + ')')
    values.extend(sorted(identities))
    prefixes = []
    if target['kind'] == 'meeting':
        mid = ref.split(':')[1]
        identities.add('document:' + mid)
        clauses.append('target_ref=?'); values.append('document:' + mid)
        prefixes = ['document:' + mid + ':', 'summary:' + mid + ':', 'transcript:' + mid + ':']
    elif target['kind'] == 'document' and len(target['ref'].split(':')) == 2:
        prefixes = [target['ref'] + ':']
    for prefix in prefixes:
        clauses.append('substr(target_ref,1,?)=?'); values.extend([len(prefix), prefix])
    query = 'select * from context_links where ' + ' or '.join(clauses) + ' order by source_ref,source_block,target_ref'
    for edge in con.execute(query, values):
        resolved = resolve(con, edge['target_ref'])
        item = {**dict(edge), 'target': resolved, 'provenance': 'authored',
                'relation': 'references', 'independently_verified': False}
        if edge['source_ref'] == source or edge['source_ref'] + ':' + edge['source_block'] in source_refs:
            outgoing.append(item)
        if any(matches(value) for value in resolved.get('canonical_refs', [resolved['ref']])):
            source_identity = edge['source_ref'] + (':' + edge['source_block'] if edge['source_ref'].startswith('document:') and edge['source_block'] else '')
            incoming.append({**item, 'source': resolve(con, source_identity)})
    from . import local_graph
    for edge in local_graph.local_edges(con):
        # Authored rich-document edges above retain their block/alias semantics.
        if edge['provenance'] not in ('manual', 'task', 'hierarchy') and not edge['source_ref'].startswith(('todo:', 'summary:')):
            continue
        if edge['source_ref'] in identities:
            outgoing.append({**edge, 'target': resolve(con, edge['target_ref'])})
        if edge['target_ref'] in identities:
            incoming.append({**edge, 'source': resolve(con, edge['source_ref']),
                             'target': resolve(con, edge['target_ref'])})
    return {'resource': target, 'links': outgoing, 'backlinks': incoming}


def search(con, query='', limit=20):
    """Bounded title-only local picker search; no external discovery or document crawl."""
    if not isinstance(query, str) or len(query) > 200 or type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('Invalid reference search')
    pattern = '%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    rows = con.execute("""select ref from (
        select 'page:' || id ref,title,updated_at stamp from note_pages union all
        select 'meeting:' || id,title,created_at from meetings where status != 'deleted' union all
        select 'todo:' || id,title,updated_at from todos union all
        select 'resource:' || id,title,updated_at from local_resources union all
        select 'client:' || id,title,updated_at from local_clients union all
        select 'concept:' || id,title,updated_at from local_concepts union all
        select 'person:' || id,name,0 from people where archived=0 union all
        select 'workstream:' || id,name,updated_at from workstreams)
        where title like ? escape '\\' order by stamp desc,ref limit ?""", (pattern, limit)).fetchall()
    return [resolve(con, row['ref']) for row in rows]
