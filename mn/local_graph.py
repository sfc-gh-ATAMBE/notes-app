"""Composite typed local graph over existing authorities, not another node store."""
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
        yield edge(source, row['target_ref'], 'references', 'authored', label=row['label'])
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
    for row in con.execute('select * from knowledge_participants order by source_id,person_id,role'):
        try:
            refs.parse(row['source_id'])
        except ValueError:
            continue
        yield edge(row['source_id'], 'person:' + row['person_id'], 'participant', 'participant_evidence',
                   role=row['role'], date=row['date'])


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


def compose(con, claims=(), assignments=()):
    edges = list(local_edges(con))
    for claim in claims:
        if not claim.get('person_id'):
            continue
        target = 'workstream:' + claim['workstream_id'] if claim.get('workstream_id') else claim['entity_id']
        edges.append(edge('person:' + claim['person_id'], target, claim['relation'],
                          'manual_claim' if claim.get('manual') else 'inference', 'claim:' + claim['id'],
                          decision=claim['decision'], outdated=claim['outdated'],
                          confidence=claim['confidence'], evidence_ref=claim['source_id'],
                          description=claim['description'], responsibility_kind=claim['kind']))
    for assignment in assignments:
        edges.append(edge(assignment['entity_id'], 'workstream:' + assignment['workstream_id'],
                          'suggested_assignment', 'inference', 'assignment:' + assignment['id'],
                          decision=assignment['decision'], outdated=assignment['outdated'], confidence=assignment['confidence']))
    identities = set()
    for table, prefix, key in [('local_resources', 'resource', 'id'), ('local_clients', 'client', 'id'),
                              ('local_concepts', 'concept', 'id'), ('people', 'person', 'id'),
                              ('workstreams', 'workstream', 'id'), ('meetings', 'meeting', 'id'),
                              ('meeting_documents', 'document', 'meeting_id'), ('note_pages', 'page', 'id'),
                              ('todos', 'todo', 'id')]:
        identities.update(prefix + ':' + row[0] for row in con.execute(f'select {key} from {table}'))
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
