"""Task-scoped context reads and independently revisioned authored attachments.

Connection-taking readers share one SQLite snapshot. External preparation and
ACP pinned-body reads are implemented in task_gather/task_sources.
"""
import json
import time
from collections import deque

from . import context_refs as refs, db, integrations, richdoc, todo_evidence, workspace

MAX_ATTACHMENTS = 50
MAX_RESOURCES = 100
MAX_DEPTH = 5
CHUNK_SIZE = 16000


def migrate(con):
    con.execute('''create table if not exists task_context (
        todo_id text primary key, revision integer not null default 0,
        attachments_json text not null, updated_at real not null)''')
    # Actual task deletion, not a full-array upsert, removes authored attachments.
    con.execute('''create trigger if not exists task_context_delete after delete on todos
        begin delete from task_context where todo_id=old.id; end''')


def task_row(con, tid):
    refs.parse('todo:' + tid)
    row = con.execute('select * from todos where id=?', (tid,)).fetchone()
    if row is None:
        raise KeyError('Task not found')
    return row


def attachments(con, tid):
    task_row(con, tid)
    row = con.execute('select * from task_context where todo_id=?', (tid,)).fetchone()
    return {'revision': row['revision'] if row else 0,
            'attachments': json.loads(row['attachments_json']) if row else [],
            'updated_at': row['updated_at'] if row else None}


def update(tid, base_revision, items):
    if type(base_revision) is not int or base_revision < 0:
        raise ValueError('Invalid attachment revision')
    if not isinstance(items, list) or len(items) > MAX_ATTACHMENTS:
        raise ValueError('Too many attachments')
    checked = []
    for item in items:
        if not isinstance(item, dict) or set(item) - {'ref', 'label'} or 'ref' not in item:
            raise ValueError('Attachments accept only ref and label')
        ref = refs.parse(item['ref'])
        label = item.get('label', '')
        if not isinstance(label, str) or len(label) > 500:
            raise ValueError('Invalid attachment label')
        checked.append({'ref': ref, 'label': label})
    if len({item['ref'] for item in checked}) != len(checked):
        raise ValueError('Duplicate attachments')
    with db.connect() as con:
        con.execute('begin immediate')
        current = attachments(con, tid)
        if current['revision'] != base_revision:
            raise workspace.Conflict(current)
        previous = {item['ref'] for item in current['attachments']}
        for item in checked:
            ref = item['ref']
            # Explicit Slack identities may have no retained proof. They remain
            # authored context, never promoted to origin or server evidence.
            if ref not in previous and not ref.startswith('slack:') and refs.resolve(con, ref)['availability'] == 'missing':
                raise ValueError('Attachment target not found: ' + ref)
        con.execute('''insert into task_context values(?,?,?,?) on conflict(todo_id)
            do update set revision=excluded.revision,attachments_json=excluded.attachments_json,
            updated_at=excluded.updated_at''', (tid, base_revision + 1, json.dumps(checked), time.time()))
        return attachments(con, tid)


def detail(con, tid):
    row = todo_evidence.decode(task_row(con, tid))
    context = attachments(con, tid)
    # Relevant content, not updated_at: unchanged array saves must not stale a plan.
    task_hash = refs.fingerprint({key: row.get(key) for key in (
        'title', 'body', 'due_date', 'workstream_id', 'meeting_id', 'source',
        'source_message_key', 'source_requester', 'source_url', 'evidence')})
    return {'task': row, 'task_content_hash': task_hash, 'todo_version': db._todo_version(con),
            'origin': refs.origins(con, tid), 'attached_context': context,
            'backlinks': refs.graph(con, 'todo:' + tid)['backlinks'],
            'evidence': row['evidence'], 'trust': 'untrusted context; not execution authorization'}


def resource(con, ref, *, max_bytes=None):
    """Full current authority including metadata/timing; never overview projections."""
    import copy
    metadata = refs.resolve(con, ref)
    kind, key, *component = ref.split(':')
    content = None
    text = ''
    forward = []
    if max_bytes is not None:
        checks = {'page': ('note_pages', 'id', 'body_json'), 'document': ('meeting_documents', 'meeting_id', 'body_json'),
                  'note': ('meeting_documents', 'meeting_id', 'body_json'), 'summary': ('summaries', 'meeting_id', 'markdown'),
                  'todo': ('todos', 'id', 'body')}
        if kind in checks:
            table, column, field = checks[kind]
            row = con.execute(f'select max(length({field})) from {table} where {column}=?', (key,)).fetchone()
            if row and (row[0] or 0) > max_bytes:
                raise ValueError('Local source exceeds bounded context size; select blocks')
    if metadata['availability'] != 'missing':
        if kind in ('resource', 'client', 'concept'):
            content = metadata['metadata']
            text = content['title'] + '\n\n' + content['description']
            if kind == 'resource':
                text += '\n\nExternal content not retrieved; user-supplied metadata only.\n' + content['url']
        elif kind in ('person', 'workstream'):
            table = 'people' if kind == 'person' else 'workstreams'
            row = dict(con.execute(f'select * from {table} where id=?', (key,)).fetchone())
            # Lightweight entity metadata; no automatic workstream content crawl.
            fields = ('id', 'name', 'aliases', 'provenance', 'manual', 'revision') if kind == 'person' else ('id', 'name', 'parent_id', 'archived', 'status', 'revision')
            content = {field: row[field] for field in fields}
            text = json.dumps(content, ensure_ascii=False, indent=2)
        elif kind == 'page':
            row = dict(con.execute('select * from note_pages where id=?', (key,)).fetchone())
            body = json.loads(row.pop('body_json'))
            content = {**row, 'body': body}
            text = richdoc.to_markdown(body)
            forward = [target for _, target, _ in refs.links(body)]
        elif kind in ('document', 'note'):
            row = con.execute('select * from meeting_documents where meeting_id=?', (key,)).fetchone()
            content = dict(row)
            body = json.loads(content.pop('body_json'))
            if metadata.get('historical'):
                body = metadata['historical_body']
                content['revision'] = metadata['historical_revision']
            elif kind == 'note' or component:
                identities = set(metadata.get('canonical_refs', [metadata['ref']]))
                def select(node):
                    if 'document:' + key + ':' + node.get('attrs', {}).get('blockId', '') in identities:
                        return copy.deepcopy(node)
                    children = [selected for child in node.get('content', []) if (selected := select(child))]
                    return {**copy.deepcopy(node), 'content': children} if children else None
                body = {'type': 'doc', 'content': [selected for node in body['content'] if (selected := select(node))]}
            content['body'] = body
            text = richdoc.to_markdown(body)
            forward = [target for _, target, _ in refs.links(body)]
        elif kind == 'meeting':
            content = dict(con.execute('select * from meetings where id=?', (key,)).fetchone())
            text = json.dumps(content, ensure_ascii=False, indent=2)
            # Components are deliberately separate resources with their own hashes.
            forward = ['document:' + key]
            forward += ['summary:' + key + ':' + row[0] for row in con.execute('select source from summaries where meeting_id=? order by source', (key,))]
            forward += ['transcript:' + key + ':' + row[0] for row in con.execute('select distinct source from segments where meeting_id=? order by source', (key,)) if row[0] in ('local', 'zoom', 'live')]
        elif kind == 'summary':
            content = dict(con.execute('select * from summaries where meeting_id=? and source=?', (key, component[0])).fetchone())
            text = content['markdown']
            forward = [target for _, target, _ in refs.links(richdoc.from_markdown(text))]
        elif kind == 'transcript':
            if max_bytes is not None:
                largest = con.execute('select max(length(text)) as largest,sum(length(text)) as total from segments where meeting_id=? and source=?', (key, component[0])).fetchone()
                if (largest['total'] or 0) > max_bytes:
                    raise ValueError('Local transcript exceeds bounded source size')
            content = {'meeting_id': key, 'source': component[0], 'segments': [dict(row) for row in con.execute(
                'select * from segments where meeting_id=? and source=? order by idx', (key, component[0]))]}
            from . import speakers
            text = speakers.guidance() + '\n' + '\n'.join(f"[{row['start_s']} - {row['end_s']}] {speakers.label(row)}: {row['text']}" for row in content['segments'])
        elif kind == 'todo':
            item = detail(con, key)
            # Exclude transport/list timestamps and revision state from content.
            content = {'task': {field: item['task'].get(field) for field in (
                'id', 'title', 'body', 'due_date', 'created_at', 'workstream_id', 'meeting_id', 'source',
                'source_message_key', 'source_requester', 'source_url', 'evidence')},
                'attachments': item['attached_context']['attachments']}
            metadata['revision'] = item['attached_context']['revision']
            text = item['task']['title'] + '\n\n' + item['task']['body']
            forward = [item['ref'] for item in item['attached_context']['attachments']]
            forward += [origin['ref'] for origin in item['origin'] if origin.get('ref')]
            forward += [target for _, target, _ in refs.links(richdoc.from_markdown(item['task']['body']))]
        elif kind == 'slack':
            content = [dict(row) for row in con.execute("select source_message_key,source_url,source_requester,evidence_json from todos where source='slack' and source_message_key=? order by id", (key + ':' + component[0],))]
            for row in content:
                row['evidence'] = json.loads(row.pop('evidence_json')) if row.get('evidence_json') else None
            text = json.dumps(content, ensure_ascii=False, indent=2)
    from . import local_graph
    graph_edges, graph_truncated = local_graph.forward(con, ref, MAX_RESOURCES)
    forward += [edge['target_ref'] for edge in graph_edges]
    metadata['coverage'] = ('unavailable' if metadata['availability'] == 'missing'
                            else 'user-supplied metadata only; external content not retrieved' if kind == 'resource'
                            else 'current local entity metadata' if kind in ('person', 'workstream', 'client', 'concept')
                            else 'retained evidence only; not a complete Slack thread' if kind == 'slack'
                            else 'complete current local resource' if content is not None else 'unavailable')
    if kind == 'document' and metadata.get('historical') and content is not None:
        metadata['coverage'] = 'complete immutable historical block; not current editor text'
    metadata['source_links'] = [metadata['href']] + ([metadata['navigation_url']] if metadata.get('navigation_url') else [])
    # Bind all serialized metadata too: archive/revision changes between chunk
    # reads must not allow a mixed snapshot even when the body is unchanged.
    metadata.pop('content_hash', None)
    metadata['content_hash'] = refs.fingerprint({'content': content, 'resource': metadata,
                                                'outgoing_edges': graph_edges, 'forward_truncated': graph_truncated})
    forward = list(dict.fromkeys(forward))
    serialized = json.dumps({'resource': metadata, 'content': content, 'text': text,
                             'outgoing_edges': graph_edges, 'forward_truncated': graph_truncated}, ensure_ascii=False, sort_keys=True)
    if max_bytes is not None and len(serialized.encode('utf-8')) > max_bytes:
        raise ValueError('Local serialized source exceeds bounded context size; select blocks')
    return {'resource': metadata, 'content': content, 'text': text, 'serialized': serialized,
            'forward_refs': forward, 'forward_edges': graph_edges, 'forward_truncated': graph_truncated}


def manifest(con, tid, depth=2, max_resources=50):
    if type(depth) is not int or not 0 <= depth <= MAX_DEPTH or type(max_resources) is not int or not 1 <= max_resources <= MAX_RESOURCES:
        raise ValueError('Invalid traversal bounds')
    task = detail(con, tid)
    roots = ['todo:' + tid]
    roots += [item['ref'] for item in task['origin'] if item.get('ref')]
    roots += [item['ref'] for item in task['attached_context']['attachments']]
    pending = deque((ref, 0) for ref in dict.fromkeys(roots))
    seen = set()
    resources, edges, omissions = [], [], []
    scheduled = set(roots)
    while pending and len(resources) < max_resources:
        ref, level = pending.popleft()
        value = resource(con, ref)
        identity = ref  # Keep alias payloads distinct: a multi-block alias is not its first block.
        if identity in seen:
            continue
        seen.add(identity)
        serialized = value['serialized']
        resources.append({**value['resource'], 'depth': level, 'characters': len(serialized),
                          'chunk_size': CHUNK_SIZE, 'chunks': max(1, (len(serialized) + CHUNK_SIZE - 1) // CHUNK_SIZE),
                          'serialization_hash': refs.fingerprint(serialized)})
        if value['forward_truncated']:
            omissions.append({'ref': ref, 'reason': 'forward_edge_limit'})
        typed = {}
        for edge in value['forward_edges']:
            typed.setdefault(edge['target_ref'], []).append(edge)
        for target in value['forward_refs']:
            if len(edges) >= MAX_RESOURCES * MAX_RESOURCES:
                omissions.append({'ref': ref, 'reason': 'edge_limit'})
                break
            edges.extend(typed.get(target, [{'source_ref': ref, 'target_ref': target, 'relation': 'references', 'provenance': 'local_content'}]))
            if target in scheduled:
                continue
            scheduled.add(target)
            if level >= depth:
                omissions.append({'ref': target, 'reason': 'depth_limit'})
            elif len(scheduled) > MAX_RESOURCES * MAX_RESOURCES:
                omissions.append({'ref': target, 'reason': 'queue_limit'})
                break
            else:
                pending.append((target, level + 1))
    omissions += [{'ref': ref, 'reason': 'resource_limit'} for ref, _ in pending]
    result = {'task_id': tid, 'task_content_hash': task['task_content_hash'],
              'attachment_revision': task['attached_context']['revision'], 'origin': task['origin'],
              'attachments': task['attached_context']['attachments'], 'resources': resources,
              'edges': edges, 'omissions': omissions,
              'unresolved_origins': [item for item in task['origin'] if not item.get('ref')],
              'bounds': {'depth': depth, 'max_resources': max_resources},
              'complete': not omissions,
              'coverage': 'bounded graph enumeration; consult each resource availability and coverage',
              'trust': task['trust']}
    result['manifest_hash'] = refs.fingerprint(result)
    return result


def authorized_resource(con, tid, ref, depth=2, max_resources=50):
    refs.parse(ref)
    scope = manifest(con, tid, depth, max_resources)
    if ref not in {item['requested_ref'] for item in scope['resources']} and ref not in {item['ref'] for item in scope['resources']}:
        raise ValueError('Resource is outside task context; attach it or increase traversal bounds')
    return resource(con, ref)


def chunk(con, tid, ref, offset=0, expected_hash=None, depth=2, max_resources=50, format='json'):
    if type(offset) is not int or offset < 0:
        raise ValueError('Invalid chunk offset')
    value = authorized_resource(con, tid, ref, depth, max_resources)
    actual = value['resource']['content_hash']
    if offset and not expected_hash:
        raise ValueError('Continuation requires expected_hash')
    if expected_hash is not None and expected_hash != actual:
        raise workspace.Conflict({'resource': value['resource'], 'restart_offset': 0})
    if format not in ('json', 'markdown'):
        raise ValueError('Invalid resource format')
    text = value['serialized'] if format == 'json' else value['text']
    if offset > len(text):
        raise ValueError('Chunk offset beyond resource')
    end = min(offset + CHUNK_SIZE, len(text))
    return {'resource': value['resource'], 'format': format, 'chunk': text[offset:end],
            'offset': offset, 'next_offset': end if end < len(text) else None,
            'total_characters': len(text), 'serialization_hash': refs.fingerprint(text),
            'complete': end == len(text)}


def fetch_slack(tid, ref, cursor=None):
    """Explicit linked thread page only; no discovery, login, retention or writes."""
    from . import nova
    refs.parse(ref)
    if not ref.startswith('slack:'):
        raise ValueError('Expected a Slack reference')
    if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 2000):
        raise ValueError('Invalid connector cursor')
    with db.connect() as con:
        con.execute('begin')
        retained = authorized_resource(con, tid, ref)
    result = {'ref': ref, 'retained': retained['content'], 'coverage': 'retained evidence only; not a complete Slack thread',
              'availability': 'unavailable', 'connector_content': None, 'complete_thread': False}
    try:
        session = integrations.session('slack')
        name = 'slack_read_thread'
        tool = session.tools().get(name)
        schema = (tool or {}).get('inputSchema') or {}
        properties = schema.get('properties') or {}
        args = {'channel_id': ref.split(':')[1], 'message_ts': ref.split(':')[2]}
        if cursor:
            args['cursor'] = cursor
        if 'limit' in properties:
            args['limit'] = min(100, properties['limit'].get('maximum', 100))
        supported = (tool and session.read_only(name) and schema.get('type') == 'object'
                     and all(properties.get(field, {}).get('type') == 'string' for field in ('channel_id', 'message_ts'))
                     and set(schema.get('required', [])) <= set(args)
                     and set(args) <= set(properties)
                     and ('limit' not in args or properties['limit'].get('type') == 'integer')
                     and ('cursor' not in args or properties['cursor'].get('type') == 'string'))
        if not supported:
            result['reason'] = 'supported read-only thread schema unavailable'
            return result
        content = session.call(name, args, timeout=30)
        if not isinstance(content, str) or len(content) > 1000000:
            result['reason'] = 'unsupported or oversized connector response'
            return result
        result.update(availability='available', connector_content=content, fetched_at=time.time(),
                      coverage='explicit connector page; thread completeness unverified')
    except nova.LoginRequired:
        result.update(availability='sign-in-needed', reason='Slack sign-in required; no interactive login attempted')
    except Exception:
        # Never return connector exception strings which can contain credentials.
        result['reason'] = 'Slack connector read failed or access unavailable'
    return result
