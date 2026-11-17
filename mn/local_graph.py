"""Composite typed local graph over existing authorities, not another node store."""
import base64
import json

from . import context_refs as refs, resources, richdoc


def edge(source, target, relation, provenance, key=None, **metadata):
    return {'id': key or refs.fingerprint([source, target, relation, provenance, metadata]),
            'source_ref': source, 'target_ref': target, 'relation': relation,
            'provenance': provenance, 'independently_verified': False, **metadata}


def derived_edges(con):
    for row in con.execute('select * from context_links order by source_ref,source_block,target_ref'):
        source = row['source_ref']
        if source.startswith('document:') and row['source_block']:
            source += ':' + row['source_block']
        yield edge(source, row['target_ref'], 'references', 'authored',
                   label=row['label'], evidence_ref=source, evidence_locator=row['source_block'])
    for row in con.execute('select todo_id,attachments_json from task_context order by todo_id'):
        for item in json.loads(row['attachments_json']):
            yield edge('todo:' + row['todo_id'], item['ref'], 'attached_context', 'task', label=item['label'])
    for row in con.execute('select id,body,meeting_id from todos order by id'):
        if row['meeting_id']:
            try:
                refs.parse('meeting:' + row['meeting_id'])
                yield edge('todo:' + row['id'], 'meeting:' + row['meeting_id'], 'origin', 'task')
            except ValueError:
                pass
        for _, target, label in refs.links(richdoc.from_markdown(row['body'])):
            yield edge('todo:' + row['id'], target, 'references', 'authored', label=label)
    for row in con.execute('select meeting_id,source,markdown from summaries order by meeting_id,source'):
        source = 'summary:' + row['meeting_id'] + ':' + row['source']
        try:
            refs.parse(source)
        except ValueError:
            continue
        for _, target, label in refs.links(richdoc.from_markdown(row['markdown'])):
            yield edge(source, target, 'references', 'authored', label=label)
    for row in con.execute('select id,parent_id from workstreams order by id'):
        if row['parent_id']:
            yield edge('workstream:' + row['id'], 'workstream:' + row['parent_id'], 'child_of', 'hierarchy')
    for table, prefix in [('meetings', 'meeting'), ('note_pages', 'page'), ('todos', 'todo')]:
        for row in con.execute(f'select id,workstream_id,workstream_manual from {table} where workstream_id is not null order by id'):
            yield edge(prefix + ':' + row['id'], 'workstream:' + row['workstream_id'], 'assigned_to',
                       'assignment' if row['workstream_manual'] else 'classification', manual=bool(row['workstream_manual']))
    for row in con.execute('select p.* from knowledge_participants p join people on people.id=p.person_id '
                           'where people.archived=0 order by p.source_id,p.person_id,p.role'):
        try:
            refs.parse(row['source_id'])
        except ValueError:
            continue
        yield edge(row['source_id'], 'person:' + row['person_id'], 'participant', 'participant_evidence',
                   refs.fingerprint([row['source_id'], row['person_id'], 'participant', row['role']]),
                   role=row['role'], date=row['date'], evidence_ref=row['source_id'],
                   evidence_quote=row['quote'], evidence_date=row['date'])


def local_edges(con):
    yield from derived_edges(con)
    for item in resources.manual_edges(con):
        yield edge(item['source_ref'], item['target_ref'], item['relation'], 'manual', item['id'],
                   description=item['description'], evidence_locator=item['evidence_locator'],
                   attribution=item['attribution'], revision=item['revision'], archived=item['archived'],
                   trust=item['trust'])


def forward(con, ref, limit=100):
    """Outgoing only, plus explicit hierarchy children; no backlink expansion.

    Workstream contents (meetings/pages/tasks) are NOT automatically enumerated.
    Parents and children are lightweight metadata authorities with cycle bounds
    enforced by the task manifest. Excess links are reported, never silent.
    """
    refs.parse(ref)
    kind, key, *component = ref.split(':')
    candidates = []
    rows = con.execute('select * from manual_edges where source_ref=? and archived=0 order by id limit ?', (ref, limit + 1))
    for row in rows:
        item = resources.decode(row, 'edge')
        candidates.append(edge(ref, item['target_ref'], item['relation'], 'manual', item['id'],
                               attribution=item['attribution'], description=item['description'],
                               evidence_locator=item['evidence_locator'], revision=item['revision']))
    source = ':'.join(ref.split(':')[:2]) if kind == 'document' else ref
    block_filter = ' and source_block=?' if component else ''
    values = (source, component[0], limit + 1) if component else (source, limit + 1)
    for row in con.execute('select * from context_links where source_ref=?' + block_filter + ' order by source_block,target_ref limit ?', values):
        candidates.append(edge(ref, row['target_ref'], 'references', 'authored', label=row['label']))
    if kind == 'summary':
        row = con.execute('select markdown from summaries where meeting_id=? and source=?', (key, component[0])).fetchone()
        if row:
            for _, target, label in refs.links(richdoc.from_markdown(row[0])):
                candidates.append(edge(ref, target, 'references', 'authored', label=label))
    if kind in ('meeting', 'page', 'todo'):
        table = {'meeting': 'meetings', 'page': 'note_pages', 'todo': 'todos'}[kind]
        assignment = con.execute(f'select workstream_id,workstream_manual from {table} where id=?', (key,)).fetchone()
        if assignment and assignment['workstream_id']:
            candidates.append(edge(ref, 'workstream:' + assignment['workstream_id'], 'assigned_to',
                                   'assignment' if assignment['workstream_manual'] else 'classification'))
    if kind == 'todo':
        attached = con.execute('select attachments_json from task_context where todo_id=?', (key,)).fetchone()
        for item in json.loads(attached[0]) if attached else []:
            candidates.append(edge(ref, item['ref'], 'attached_context', 'task', label=item['label']))
    if kind == 'workstream':
        parent = con.execute('select parent_id from workstreams where id=?', (key,)).fetchone()
        if parent and parent[0]:
            candidates.append(edge(ref, 'workstream:' + parent[0], 'child_of', 'hierarchy'))
        for row in con.execute('select id from workstreams where parent_id=? order by id limit ?', (key, limit + 1)):
            candidates.append(edge(ref, 'workstream:' + row[0], 'has_child', 'hierarchy'))
    return candidates[:limit], len(candidates) > limit


def relationships(con, *, focus='', direction='both', query='', node_type='',
                  relation='', provenance='', review='', audience='agent',
                  include_pending=False, include_outdated=False, include_rejected=False,
                  include_archived=False, limit=40, cursor=''):
    """Read-only discovery, never authorization. Cursor pins the filtered snapshot.

    UI and future agent callers share this reader. Agents must explicitly opt into
    pending/outdated evidence. The existing task forward traversal is unchanged.
    """
    if focus:
        refs.parse(focus)
    if direction not in ('both', 'incoming', 'outgoing') or audience not in ('ui', 'agent'):
        raise ValueError('Invalid discovery mode')
    if review not in ('', 'pending', 'accepted', 'rejected', 'outdated', 'asserted', 'recorded'):
        raise ValueError('Invalid review state')
    if type(limit) is not int or not 1 <= limit <= 100 or len(cursor) > 2000:
        raise ValueError('Invalid pagination')
    if any(not isinstance(value, str) or len(value) > 200 for value in (query, node_type, relation, provenance)):
        raise ValueError('Invalid relationship filter')
    from . import knowledge
    graph = knowledge.snapshot_from(con)
    nodes = {node['id']: node for node in graph['nodes']}
    focus_node = nodes.get(focus) or next((node for node in nodes.values() if node['ref'] == focus), None)
    if focus and focus_node is None:
        raise KeyError('Entity not found')
    def focused(ref):
        node = nodes.get(ref)
        return bool(focus and node and (ref == focus or focus in node.get('canonical_refs', [node['ref']])))
    selected = {}
    for original in graph['edges']:
        source, target = original['source_ref'], original['target_ref']
        if focus and not ((direction != 'incoming' and focused(source)) or
                          (direction != 'outgoing' and focused(target))):
            continue
        if source not in nodes or target not in nodes:
            continue
        pending = original.get('decision') == 'pending'
        outdated = bool(original.get('outdated'))
        rejected = original.get('decision') == 'rejected'
        if rejected and not include_rejected:
            continue
        if audience == 'agent' and ((pending and not include_pending) or (outdated and not include_outdated)):
            continue
        # Items in archived workstreams are hidden from direct listings but stay one hop from a focus.
        hidden = lambda node: node['archived'] and not (focus and node.get('workstream_archived'))
        if not include_archived and (original.get('archived') or hidden(nodes[source]) or hidden(nodes[target])):
            continue
        neighbor = target if focused(source) else source
        if node_type and (nodes[neighbor]['kind'] != node_type if focus else
                          nodes[source]['kind'] != node_type and nodes[target]['kind'] != node_type):
            continue
        state = ('rejected' if rejected else 'outdated' if outdated else 'pending' if pending else
                 original.get('decision') or ('asserted' if original['provenance'] in ('manual', 'manual_claim') else 'recorded'))
        if relation and original['relation'] != relation or provenance and original['provenance'] != provenance or review and state != review:
            continue
        if query.casefold() not in ' '.join(str(value or '') for value in
                (nodes[source]['title'], nodes[target]['title'], original['relation'], original['provenance'],
                 original.get('description'), original.get('evidence_quote'), original.get('evidence_locator'))).casefold():
            continue
        item = {**original, 'review_state': state, 'revision': original.get('revision'),
                'confidence': original.get('confidence'), 'outdated': outdated,
                'canonical_source_ref': nodes[source]['ref'], 'canonical_target_ref': nodes[target]['ref'],
                'direction': 'self' if focused(source) and focused(target) else 'outgoing' if focused(source) else 'incoming' if focused(target) else None,
                'source_revision': nodes[source]['revision'], 'target_revision': nodes[target]['revision'],
                'evidence': {'ref': original.get('evidence_ref'), 'quote': original.get('evidence_quote', ''),
                             'locator': original.get('evidence_locator', ''), 'date': original.get('evidence_date'),
                             'fingerprint': original.get('evidence_fingerprint')},
                'relationship_hash': refs.fingerprint(original)}
        selected[item['id']] = item
    items = sorted(selected.values(), key=lambda item: item['id'])
    filters = [focus, direction, query, node_type, relation, provenance, review, audience,
               include_pending, include_outdated, include_rejected, include_archived]
    version = refs.fingerprint([filters, items, graph['nodes']])
    after = ''
    if cursor:
        try:
            token = json.loads(base64.b64decode(cursor.encode(), altchars=b'-_', validate=True))
            if not isinstance(token, dict) or set(token) != {'snapshot', 'after'} or not isinstance(token['after'], str):
                raise ValueError('Invalid cursor')
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ValueError('Invalid cursor') from exc
        if token['snapshot'] != version:
            from .workspace import Conflict
            raise Conflict({'reason': 'relationship_snapshot_changed', 'restart_required': True})
        after = token['after']
    page = [item for item in items if item['id'] > after][:limit]
    has_more = bool(page and page[-1]['id'] != (items[-1]['id'] if items else ''))
    next_cursor = base64.urlsafe_b64encode(json.dumps({'snapshot': version, 'after': page[-1]['id']}).encode()).decode() if has_more else None
    included = {ref for item in page for ref in (item['source_ref'], item['target_ref'])}
    if focus_node:
        included.add(focus_node['id'])
    return {'schema_version': 1, 'focus': focus_node, 'nodes': [nodes[ref] for ref in sorted(included)],
            'edges': page, 'total': len(items), 'has_more': has_more, 'next_cursor': next_cursor,
            'snapshot': version, 'coverage': graph['coverage'],
            'authorization': 'discovery_only; neighboring content requires separate task authorization'}


def compose(con, claims=(), assignments=()):
    edges = list(local_edges(con))
    archived = {row[0] for row in con.execute('select id from people where archived=1')}
    for claim in claims:
        if not claim.get('person_id') or claim['person_id'] in archived:
            continue
        target = 'workstream:' + claim['workstream_id'] if claim.get('workstream_id') else claim['entity_id']
        edges.append(edge('person:' + claim['person_id'], target, claim['relation'],
                          'manual_claim' if claim.get('manual') else 'inference', 'claim:' + claim['id'],
                          decision=claim['decision'], outdated=claim['outdated'],
                          confidence=claim['confidence'], evidence_ref=claim['source_id'],
                          evidence_quote=claim.get('quote', ''), evidence_date=claim.get('source_date'),
                          revision=claim.get('revision'), evidence_fingerprint=claim.get('fingerprint'),
                          description=claim['description'], responsibility_kind=claim['kind']))
    for assignment in assignments:
        edges.append(edge(assignment['entity_id'], 'workstream:' + assignment['workstream_id'],
                          'suggested_assignment', 'inference', 'assignment:' + assignment['id'],
                          decision=assignment['decision'], outdated=assignment['outdated'], confidence=assignment['confidence'],
                          revision=assignment.get('revision'), evidence_ref=assignment.get('source_id'),
                          evidence_quote=assignment.get('quote', ''), evidence_date=assignment.get('source_date'),
                          evidence_fingerprint=assignment.get('fingerprint')))
    identities = set()
    for table, prefix, key in [('local_resources', 'resource', 'id'), ('local_clients', 'client', 'id'),
                              ('local_concepts', 'concept', 'id'), ('people', 'person', 'id'),
                              ('workstreams', 'workstream', 'id'), ('meetings', 'meeting', 'id'),
                              ('meeting_documents', 'document', 'meeting_id'), ('note_pages', 'page', 'id'),
                              ('todos', 'todo', 'id')]:
        identities.update(prefix + ':' + row[0] for row in con.execute(f'select {key} from {table}' + (' where archived=0' if table == 'people' else '')))
    for row in con.execute('select meeting_id from meeting_documents order by meeting_id'):
        edges.append(edge('meeting:' + row['meeting_id'], 'document:' + row['meeting_id'],
                          'has_component', 'local_authority'))
    for row in con.execute('select meeting_id,source from summaries order by meeting_id,source'):
        ref = 'summary:' + row['meeting_id'] + ':' + row['source']
        try:
            refs.parse(ref)
        except ValueError:
            continue
        identities.add(ref)
        edges.append(edge('meeting:' + row['meeting_id'], ref, 'has_component', 'local_authority'))
    for row in con.execute('select distinct meeting_id,source from segments order by meeting_id,source'):
        ref = 'transcript:' + row['meeting_id'] + ':' + row['source']
        try:
            refs.parse(ref)
        except ValueError:
            continue
        identities.add(ref)
        edges.append(edge('meeting:' + row['meeting_id'], ref, 'has_component', 'local_authority'))
    for item in edges:
        if item['provenance'] not in ('manual', 'manual_claim', 'inference'):
            item['id'] = refs.fingerprint([item['source_ref'], item['target_ref'], item['relation'],
                                           item['provenance'], item.get('role', '')])
        identities.update([item['source_ref'], item['target_ref']])
    nodes = []
    for ref in sorted(identities):
        try:
            node = refs.resolve(con, ref)
        except ValueError:
            continue
        nodes.append({**node, 'id': ref, 'node_type': node['kind']})
    return {'nodes': nodes, 'edges': edges, 'coverage': 'composite current local authorities; no external content retrieval',
            'trust': 'manual assertions, authored links, existing evidence and inference remain distinct'}
