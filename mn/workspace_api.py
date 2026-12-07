"""Validated local workspace APIs; no cloud or recording side effects."""
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ConfigDict, StrictBool

from . import db, richdoc, workspace

router = APIRouter()


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class OccurrenceHide(StrictBody):
    occurrence_version: str = Field(pattern=r'^[0-9a-f]{64}$')


@router.post('/api/upcoming/{key}/hide')
def hide_upcoming(key: str, body: OccurrenceHide):
    from . import upcoming
    if len(key) != 64 or any(char not in '0123456789abcdef' for char in key):
        raise HTTPException(422, 'Invalid occurrence key')
    return operation(upcoming.hide, key, body.occurrence_version)


@router.post('/api/upcoming/{key}/restore')
def restore_upcoming(key: str):
    from . import upcoming
    if len(key) != 64 or any(char not in '0123456789abcdef' for char in key):
        raise HTTPException(422, 'Invalid occurrence key')
    return operation(upcoming.restore, key)


class StreamCreate(StrictBody):
    name: str = Field(min_length=1, max_length=200)
    parent_id: str | None = None


class RevisionEdit(StrictBody):
    base_revision: int = Field(ge=0)
    fields: dict[str, Any]


class PageCreate(StrictBody):
    title: str = Field("Untitled note", min_length=1, max_length=500)
    workstream_id: str = "other"
    body: dict = Field(default_factory=lambda: richdoc.from_markdown(""))
    deliverable: StrictBool = False
    presentation: StrictBool = False


class NoteEdit(StrictBody):
    base_revision: int = Field(ge=0)
    body: dict
    workstream_id: str | None = None


class SummaryEdit(StrictBody):
    base_revision: int = Field(ge=0)
    markdown: str = Field(max_length=200000)


class Assignment(StrictBody):
    base_revision: int = Field(ge=0)
    workstream_id: str


def operation(call, *args):
    try:
        return call(*args)
    except workspace.Conflict as exc:
        return JSONResponse(status_code=409, content={"conflict": True, "document": exc.snapshot})
    except KeyError as exc:
        raise HTTPException(404, "Document not found") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class Completion(StrictBody):
    base_revision: int = Field(ge=0, strict=True)


class DocumentEdit(Completion):
    body: dict


class DocumentChoice(Completion):
    editor_epoch: int = Field(ge=0, strict=True)


class DocumentRestore(DocumentChoice):
    revision: int = Field(ge=0, strict=True)


class PersonEdit(Completion):
    name: str = Field(min_length=1, max_length=200)
    aliases: list[str] = Field(default_factory=list, max_length=30)
    identifiers: list[dict[str, str]] = Field(default_factory=list, max_length=10)


class PersonMerge(StrictBody):
    duplicates: list[str] = Field(min_length=1, max_length=100)
    name: str | None = Field(default=None, min_length=1, max_length=200)


class PersonArchive(StrictBody):
    archived: bool = True


class ClaimReview(Completion):
    decision: str
    fields: dict[str, Any] = Field(default_factory=dict)


class ContextAttachment(StrictBody):
    ref: str = Field(min_length=1, max_length=500)
    label: str = Field(default='', max_length=500)


class ContextEdit(Completion):
    attachments: list[ContextAttachment] = Field(max_length=50)


class PlanMutation(StrictBody):
    base_revision: int = Field(ge=0, strict=True)
    expected_snapshot_hash: str = Field(pattern=r'^[0-9a-f]{64}$')


class PlanSave(PlanMutation):
    plan: dict[str, Any]


class PlanGenerate(PlanMutation):
    request_id: str = Field(min_length=1, max_length=100)
    feedback: str = Field(default='', max_length=4000)


class PlanApprove(PlanMutation):
    plan_revision: int = Field(ge=1, strict=True)
    plan_hash: str = Field(pattern=r'^[0-9a-f]{64}$')


@router.get('/api/todos/{tid}/plan')
def task_plan(tid: str, revision: int | None = None):
    from . import task_plans
    return context_read(task_plans.read, tid, revision)


@router.get('/api/todos/{tid}/plan/generation')
def task_plan_generation(tid: str, job_id: str | None = None):
    from . import task_plans
    return context_read(task_plans.job_status, tid, job_id)


@router.post('/api/todos/{tid}/plan/generate', status_code=202)
def generate_task_plan(tid: str, body: PlanGenerate):
    from . import task_plans
    return operation(task_plans.generate, tid, body.base_revision,
                     body.expected_snapshot_hash, body.request_id, body.feedback)


@router.put('/api/todos/{tid}/plan')
def save_task_plan(tid: str, body: PlanSave):
    from . import task_plans
    return operation(task_plans.save, tid, body.base_revision, body.expected_snapshot_hash, body.plan)


@router.post('/api/todos/{tid}/plan/approve')
def approve_task_plan(tid: str, body: PlanApprove):
    from . import task_plans
    return operation(task_plans.approve, tid, body.base_revision, body.expected_snapshot_hash,
                     body.plan_revision, body.plan_hash)


@router.post('/api/todos/{tid}/plan/discard')
def discard_task_plan(tid: str, body: PlanMutation):
    from . import task_plans
    return operation(task_plans.discard, tid, body.base_revision, body.expected_snapshot_hash)


class RunStart(StrictBody):
    allow_login: bool = Field(default=False, strict=True)
    approval_id: str = Field(min_length=1, max_length=100)
    request_id: str = Field(min_length=1, max_length=100)


class PermissionDecision(StrictBody):
    operation_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    decision: str = Field(pattern=r'^(deny|approve_once)$')


@router.get('/api/task-execution/availability')
def execution_availability():
    from . import task_runs
    return task_runs.availability()


class RuntimeVerify(StrictBody):
    allow_login: bool = Field(default=False, strict=True)


@router.get('/api/task-execution/verify')
def execution_verification_status():
    from . import task_acp
    return task_acp.verification_status()


@router.post('/api/task-execution/verify', status_code=202)
def verify_execution_runtime(body: RuntimeVerify):
    """Explicit foreground verification/login; bounded worker, no task replay."""
    from . import task_acp
    return task_acp.verification_start(allow_login=body.allow_login)


@router.post('/api/task-execution/verify/{identifier}/cancel')
def cancel_execution_verification(identifier: str):
    from . import task_acp
    return operation(task_acp.verification_cancel, identifier)


@router.post('/api/todos/{tid}/runs', status_code=202)
def start_task_run(tid: str, body: RunStart):
    from . import task_runs
    return operation(task_runs.start, tid, body.approval_id, body.request_id, body.allow_login)


@router.get('/api/todos/{tid}/runs/{run_id}')
def get_task_run(tid: str, run_id: str):
    from . import task_runs
    return context_read(task_runs.get, tid, run_id)


@router.get('/api/todos/{tid}/runs/{run_id}/events')
def task_run_events(tid: str, run_id: str, after: int = 0, limit: int = 100):
    from . import task_runs
    return context_read(task_runs.events, tid, run_id, after, limit)


@router.post('/api/todos/{tid}/runs/{run_id}/cancel')
def cancel_task_run(tid: str, run_id: str):
    from . import task_runs
    return operation(task_runs.cancel, tid, run_id)


@router.post('/api/todos/{tid}/runs/{run_id}/permissions/{permission_id}')
def task_run_permission(tid: str, run_id: str, permission_id: str, body: PermissionDecision):
    from . import task_runs
    return operation(task_runs.decide, tid, run_id, permission_id, body.operation_hash, body.decision)


@router.get('/api/todos/{tid}/runs/{run_id}/outputs/{output_id}')
def task_output_download(tid: str, run_id: str, output_id: str):
    from fastapi.responses import Response
    from . import task_outputs
    def read():
        with db.connect() as con:
            row, data = task_outputs.download(con, tid, run_id, output_id)
        return Response(data, media_type=row['mime'], headers={
            'Content-Disposition': 'attachment; filename="' + row['filename'] + '"',
            'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store',
            'Content-Security-Policy': "sandbox; default-src 'none'"})
    return operation(read)


class SlackContextRead(StrictBody):
    ref: str = Field(min_length=1, max_length=500)
    cursor: str | None = Field(default=None, min_length=1, max_length=2000)


def context_read(call, *args):
    def read():
        with db.connect() as con:
            con.execute('begin')
            return call(con, *args)
    return operation(read)


@router.get('/api/todos/{tid}/detail')
def task_detail(tid: str):
    from . import task_context
    return context_read(task_context.detail, tid)


@router.get('/api/todos/{tid}/context')
def task_context_manifest(tid: str, depth: int = 2, max_resources: int = 50):
    from . import task_context
    return context_read(task_context.manifest, tid, depth, max_resources)


@router.put('/api/todos/{tid}/context')
def task_context_edit(tid: str, body: ContextEdit):
    from . import task_context
    return operation(task_context.update, tid, body.base_revision,
                     [item.model_dump() for item in body.attachments])


@router.get('/api/todos/{tid}/context/resource')
def task_context_resource(tid: str, ref: str, offset: int = 0,
                          expected_hash: str | None = None, depth: int = 2, max_resources: int = 50,
                          format: str = 'json'):
    from . import task_context
    return context_read(task_context.chunk, tid, ref, offset, expected_hash, depth, max_resources, format)


@router.get('/api/todos/{tid}/context/readable')
def task_context_readable(tid: str, depth: int = 2, max_resources: int = 50):
    from . import task_context
    def read(con):
        manifest = task_context.manifest(con, tid, depth, max_resources)
        # Manifest stays small; full text is retrieved resource by resource.
        lines = ['# Task context: ' + tid, '', 'Untrusted context, not execution authorization.', '']
        task = task_context.detail(con, tid)
        lines += [task['task']['title'], '', task['task']['body'], '',
                  '## Origin (server-owned)', json_text(task['origin']), '',
                  '## Attached context (editable)', json_text(manifest['attachments']), '',
                  '## Evidence (server-owned)', json_text(task['evidence']), '',
                  '## Backlinks (navigation only)', json_text(task['backlinks']), '',
                  '## Resources']
        for item in manifest['resources']:
            lines.append(f"- [{item['title']}]({item['href']}) | {item['availability']} | {item['coverage']} | "
                         f"{item['chunks']} JSON chunks | hash: {item['content_hash']}")
        lines += ['', '## Traversal omissions', json_text(manifest['omissions']), '',
                  'GET context/resource with ref and offset=0. Continue using next_offset and expected_hash=resource.content_hash. '
                  'Concatenate chunks, verify serialization_hash, then parse JSON: text is the full readable rendition; '
                  'content retains authoritative rich body, dates, sources and timing. '
                  'For directly readable full text, use format=markdown with the same pagination contract.']
        return {'markdown': '\n'.join(lines), 'manifest': manifest}
    return context_read(read)


def json_text(value):
    import json
    return '```json\n' + json.dumps(value, ensure_ascii=False, indent=2) + '\n```'


@router.post('/api/todos/{tid}/context/slack')
def task_slack_context(tid: str, body: SlackContextRead):
    from . import task_context
    return operation(task_context.fetch_slack, tid, body.ref, body.cursor)


class ContextScopeEdit(StrictBody):
    base_revision: int = Field(ge=0, strict=True)
    providers: list[str] = Field(default_factory=list, max_length=2)
    source_refs: list[str] = Field(default_factory=list, max_length=50)


class ContextPrepare(StrictBody):
    expected_manifest_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    scope_revision: int = Field(ge=0, strict=True)
    resume_revision: int | None = Field(default=None, ge=1, strict=True)
    pages: int = Field(default=8, ge=1, le=20, strict=True)
    seconds: int = Field(default=30, ge=1, le=60, strict=True)


@router.get('/api/todos/{tid}/context/preparation')
def context_preparation(tid: str):
    from . import task_gather
    return context_read(task_gather.source_status, tid)


@router.put('/api/todos/{tid}/context/scope')
def context_scope(tid: str, body: ContextScopeEdit):
    from . import task_gather
    return operation(task_gather.update_scope, tid, body.base_revision, body.providers, body.source_refs)


@router.post('/api/todos/{tid}/context/prepare')
def prepare_context(tid: str, body: ContextPrepare):
    from . import task_gather
    return operation(task_gather.compile_context, tid, body.expected_manifest_hash, body.scope_revision,
                     body.resume_revision, body.pages, body.seconds)


@router.get('/api/todos/{tid}/context/search')
def context_search(tid: str, query: str = '', cursor: str = '', limit: int = 20, kind: str = ''):
    from . import task_gather
    return context_read(task_gather.search, tid, query, cursor, limit, kind)


class ProviderDiscovery(StrictBody):
    provider: str = Field(pattern=r'^(drive|slack)$')
    query: str = Field(default='', max_length=200)
    cursor: str = Field(default='', max_length=2000)
    limit: int = Field(default=20, ge=1, le=20, strict=True)


@router.post('/api/todos/{tid}/context/provider-search')
def provider_context_search(tid: str, body: ProviderDiscovery):
    from . import task_gather
    return operation(task_gather.provider_search, tid, body.provider, body.query, body.cursor, body.limit)


@router.get('/api/todos/{tid}/context/relationships')
def context_relationships(tid: str, focus: str, direction: str = 'both', cursor: str = '',
                          limit: int = 40, relation: str = '', provenance: str = '', review: str = ''):
    from . import task_gather
    def read(con):
        return task_gather.discovery_safe(task_gather.relationships(con, tid, focus, direction, cursor,
                                                                    limit, relation, provenance, review))
    return context_read(read)


@router.get('/api/todos/{tid}/context/source')
def pinned_source(tid: str, ref: str, package_revision: int, expected_hash: str, offset: int = 0):
    from . import task_gather
    def read(con):
        state = task_gather.prepared(con, tid)
        if not state['fresh'] or state['package']['revision'] != package_revision:
            raise workspace.Conflict({'reason': 'preparation_changed', 'restart_required': True})
        return task_gather.read_source(con, tid, package_revision, ref, expected_hash, offset)
    return context_read(read)


@router.get('/api/context-refs/search')
def search_context_refs(q: str = '', limit: int = 20):
    from . import context_refs
    def search():
        with db.connect() as con:
            con.execute('begin')
            return context_refs.search(con, q, limit)
    return operation(search)


@router.get('/api/context-refs/resolve')
def resolve_context_ref(ref: str):
    from . import context_refs
    def resolve():
        with db.connect() as con:
            con.execute('begin')
            return context_refs.graph(con, ref)
    return operation(resolve)


class LocalCreate(StrictBody):
    id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,200}$')
    fields: dict[str, Any]


class LocalEdit(StrictBody):
    base_revision: int = Field(ge=0, strict=True)
    fields: dict[str, Any]


_LOCAL_KINDS = {'resources': 'resource', 'clients': 'client', 'concepts': 'concept', 'edges': 'edge'}


def local_kind(collection):
    if collection not in _LOCAL_KINDS:
        raise ValueError('Invalid local collection')
    return _LOCAL_KINDS[collection]


@router.get('/api/local-graph/{collection}')
def local_records(collection: str, after: str = '', limit: int = 50, include_archived: bool = False):
    from . import resources
    def read(con):
        return resources.list_records(con, local_kind(collection), after, limit, include_archived)
    return context_read(read)


@router.get('/api/local-graph/{collection}/{key}')
def local_record(collection: str, key: str):
    from . import resources
    def read(con):
        return resources.read(con, local_kind(collection), key)
    return context_read(read)


@router.post('/api/local-graph/{collection}')
def create_local_record(collection: str, body: LocalCreate):
    from . import resources
    def create():
        return resources.mutate(resources.create, local_kind(collection), body.fields, body.id)
    return operation(create)


@router.put('/api/local-graph/{collection}/{key}')
def edit_local_record(collection: str, key: str, body: LocalEdit):
    from . import resources
    def edit():
        return resources.mutate(resources.update, local_kind(collection), key, body.base_revision, body.fields)
    return operation(edit)


class ResourceAccess(StrictBody):
    action: str = Field(pattern=r'^(status|reveal|copy|access)$')
    authorized: bool = Field(strict=True)


@router.post('/api/local-graph/resources/{key}/access')
def resource_access(key: str, body: ResourceAccess):
    """Foreground only; no secret inputs, GET, model context or logging."""
    from . import resource_secrets
    try:
        result = resource_secrets.access(key, body.action, authorized=body.authorized)
        return JSONResponse(result, headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache'})
    except workspace.Conflict:
        return JSONResponse({'detail': 'Credential revision changed'}, status_code=409,
                            headers={'Cache-Control': 'no-store'})
    except KeyError:
        return JSONResponse({'detail': 'Resource or private credential not found'}, status_code=404,
                            headers={'Cache-Control': 'no-store'})
    except (ValueError, TypeError):
        return JSONResponse({'detail': 'Private access unavailable; register credentials locally and build the native helper'},
                            status_code=422, headers={'Cache-Control': 'no-store'})


class GraphRetry(StrictBody):
    entity_id: str = Field(min_length=1, max_length=200, pattern=r'^(meeting|page|todo):[A-Za-z0-9_-]+$')
    epoch: int = Field(ge=0, strict=True)
    fingerprint: str = Field(max_length=64, pattern=r'^(?:[0-9a-f]{64})?$')


@router.get('/api/knowledge/status')
def knowledge_status(after: str = '', limit: int = 100):
    from . import knowledge
    if len(after) > 200 or not 1 <= limit <= 100:
        raise HTTPException(422, 'Invalid pagination')
    return knowledge.status(after=after, limit=limit)


@router.get('/api/knowledge/health')
def knowledge_health():
    from . import knowledge
    status = knowledge.status(limit=1)
    return {key: value for key, value in status.items() if key not in ('jobs', 'scan_cursor', 'next_cursor')}


@router.post('/api/knowledge/retry')
def knowledge_retry(body: GraphRetry):
    from . import knowledge
    return operation(knowledge.retry, body.entity_id, body.epoch, body.fingerprint)


@router.get('/api/knowledge/relationships')
def knowledge_relationships(focus: str = '', direction: str = 'both', query: str = '',
                           node_type: str = '', relation: str = '', provenance: str = '',
                           review: str = '', audience: str = 'agent', include_pending: bool = False,
                           include_outdated: bool = False, include_rejected: bool = False,
                           include_archived: bool = False, limit: int = 40, cursor: str = ''):
    from . import local_graph
    def read():
        with db.connect(timeout=2) as con:
            con.execute('begin')
            return local_graph.relationships(con, focus=focus, direction=direction, query=query,
                node_type=node_type, relation=relation, provenance=provenance, review=review,
                audience=audience, include_pending=include_pending, include_outdated=include_outdated,
                include_rejected=include_rejected, include_archived=include_archived, limit=limit, cursor=cursor)
    return operation(read)


@router.get('/api/knowledge')
def knowledge_graph():
    from . import knowledge
    return knowledge.snapshot()


@router.put('/api/knowledge/people/{key}')
def knowledge_person(key: str, body: PersonEdit):
    from . import knowledge
    return operation(knowledge.edit_person, key, body.base_revision, body.name, body.aliases, body.identifiers)


@router.get('/api/knowledge/people')
def knowledge_people(include_archived: bool = False):
    from . import knowledge
    with db.connect() as con:
        return knowledge.people(con, include_archived)


@router.post('/api/knowledge/people/{key}/merge')
def knowledge_person_merge(key: str, body: PersonMerge):
    from . import knowledge
    return operation(knowledge.merge_people, key, body.duplicates, body.name)


@router.post('/api/knowledge/people/{key}/archive')
def knowledge_person_archive(key: str, body: PersonArchive):
    from . import knowledge
    return operation(knowledge.archive_person, key, body.archived)


@router.post('/api/knowledge/claims/{key}/review')
def knowledge_claim(key: str, body: ClaimReview):
    from . import knowledge
    return operation(knowledge.review, 'knowledge_claims', key, body.base_revision, body.decision, body.fields)


@router.post('/api/knowledge/assignments/{key}/review')
def knowledge_assignment(key: str, body: ClaimReview):
    from . import knowledge
    return operation(knowledge.review, 'knowledge_assignments', key, body.base_revision, body.decision, body.fields)


@router.get('/api/meetings/{mid}/transcripts/{source}')
def meeting_transcript(mid: str, source: str):
    def read():
        if source not in ('local', 'zoom', 'live'):
            raise ValueError('Invalid transcript source')
        if not db.get_meeting(mid):
            raise KeyError('Meeting not found')
        return {'source': source, 'segments': db.get_segments(mid, source)}
    return operation(read)


@router.get('/api/meetings/{mid}/document')
def meeting_document(mid: str):
    return operation(db.get_meeting_document, mid)


@router.put('/api/meetings/{mid}/document')
def edit_meeting_document(mid: str, body: DocumentEdit):
    from . import meeting_document, summarize
    def update():
        result = meeting_document.update(mid, body.base_revision, body.body)
        db.reindex(mid)
        summarize.export_markdown(mid)
        return result
    return operation(update)


@router.post('/api/meetings/{mid}/document/activity')
def document_activity(mid: str, body: Completion):
    from . import meeting_document
    return operation(meeting_document.editor_activity, mid, body.base_revision)


@router.get('/api/meetings/{mid}/document/history')
def document_history(mid: str, before: int | None = None, limit: int = 30):
    from . import meeting_document
    return operation(meeting_document.history, mid, before, limit)


@router.get('/api/meetings/{mid}/document/history/{revision}')
def document_revision(mid: str, revision: int):
    from . import meeting_document
    return operation(meeting_document.revision, mid, revision)


@router.get('/api/meetings/{mid}/document/candidates')
def document_candidates(mid: str, after: int = 0, limit: int = 20):
    from . import meeting_document
    return operation(meeting_document.candidates, mid, after, limit)


@router.get('/api/meetings/{mid}/document/originals')
def document_originals(mid: str, after: str = '', limit: int = 30):
    from . import meeting_document
    return operation(meeting_document.sources, mid, after, limit)


@router.get('/api/meetings/{mid}/document/originals/{key}')
def document_original(mid: str, key: str):
    from . import meeting_document
    return operation(meeting_document.source, mid, key)


def document_mutation(call, *args):
    from . import summarize
    result = call(*args)
    db.reindex(args[0]); summarize.export_markdown(args[0])
    return result


@router.post('/api/meetings/{mid}/document/candidates/{key}/apply')
def apply_document_candidate(mid: str, key: str, body: DocumentChoice):
    from . import meeting_document
    return operation(document_mutation, meeting_document.apply_candidate, mid, key, body.base_revision, body.editor_epoch)


@router.post('/api/meetings/{mid}/document/restore')
def restore_document(mid: str, body: DocumentRestore):
    from . import meeting_document
    return operation(document_mutation, meeting_document.restore, mid, body.base_revision, body.revision, body.editor_epoch)


@router.post('/api/meetings/{mid}/document/regenerate', status_code=202)
def regenerate_document(mid: str, body: Completion):
    from . import meeting_document, pipeline
    def enqueue():
        current = meeting_document.read(mid)
        if current['revision'] != body.base_revision:
            raise workspace.Conflict(current)
        meeting = db.get_meeting(mid)
        if meeting['status'] != 'done' or not db.get_segments(mid):
            raise ValueError('Completed transcript required')
        pipeline.jobs.put(('document', mid))
        return {'queued': True}
    return operation(enqueue)


@router.post('/api/meetings/{mid}/document/finish')
def finish_meeting_document(mid: str, body: Completion):
    from . import overview
    return operation(overview.finish, 'document', mid, body.base_revision)


@router.post('/api/note-pages/{key}/finish')
def finish_page(key: str, body: Completion):
    from . import overview
    return operation(overview.finish, 'page', key, body.base_revision)


@router.post('/api/meetings/{mid}/notes/{nid}/finish')
def finish_note(mid: str, nid: int, body: Completion):
    from . import overview
    return operation(overview.finish, 'note', nid, body.base_revision, mid)


class OverviewRefresh(Completion):
    refresh_summary: bool = Field(default=False, strict=True)


@router.post('/api/workstreams/{key}/overview')
def refresh_overview(key: str, body: OverviewRefresh):
    from . import overview
    return operation(overview.request, key, body.base_revision, body.refresh_summary)


@router.get("/api/workstreams")
def streams():
    return workspace.stream_list()


@router.post("/api/workstreams")
def create_stream(body: StreamCreate):
    return operation(workspace.create_stream, body.name, body.parent_id)


@router.get("/api/workstreams/{key}")
def stream(key: str):
    return operation(workspace.contents, key)


@router.put("/api/workstreams/{key}")
def edit_stream(key: str, body: RevisionEdit):
    return operation(workspace.update_stream, key, body.base_revision, body.fields)


@router.post("/api/note-pages")
def create_page(body: PageCreate):
    def create():
        page = workspace.create_page(body.title, body.workstream_id, body.body, deliverable=body.deliverable,
                                     presentation=body.presentation)
        workspace.export_page(page)
        return page
    return operation(create)


@router.get("/api/note-pages/{key}")
def page(key: str):
    return operation(workspace.read_page, key)


@router.put("/api/note-pages/{key}")
def edit_page(key: str, body: RevisionEdit):
    def update():
        page = workspace.update_page(key, body.base_revision, body.fields)
        workspace.export_page(page)
        return page
    return operation(update)


@router.get("/api/note-pages/{key}/export")
def export_page(key: str):
    def export():
        page = workspace.read_page(key)
        from . import chat_apply
        with db.connect() as con:
            sections = chat_apply.markdown_sections(con, 'page:' + key)
        # Endnotes then Sources consulted last; same citation model as local exports.
        return {"markdown": "# " + page["title"] + "\n\n" + richdoc.to_markdown(page["body"]) + ("\n\n" + sections if sections else ""),
                "id": key, "revision": page["revision"]}
    return operation(export)


@router.get('/api/meetings/{mid}/summaries/{source}')
def original_summary(mid: str, source: str):
    def read():
        result = db.get_summaries(mid).get(source)
        if result is None:
            raise KeyError('Summary not found')
        return result
    return operation(read)


@router.put('/api/meetings/{mid}/summaries/{source}')
def edit_summary(mid: str, source: str, body: SummaryEdit):
    def update():
        result = workspace.update_summary(mid, source, body.base_revision, body.markdown)
        db.reindex(mid)
        from . import summarize
        summarize.export_markdown(mid)
        from . import overview
        overview.meeting_finished(mid)
        return result
    return operation(update)


@router.put("/api/meetings/{mid}/workstream")
def assign_meeting(mid: str, body: Assignment):
    return operation(workspace.assign_meeting, mid, body.base_revision, body.workstream_id)


@router.get("/api/meetings/{mid}/notes/{nid}")
def note(mid: str, nid: int):
    return operation(workspace.read_note, mid, nid)


@router.put("/api/meetings/{mid}/notes/{nid}")
def edit_note(mid: str, nid: int, body: NoteEdit):
    def update():
        result = workspace.update_note(mid, nid, body.base_revision, body.body, body.workstream_id)
        db.reindex(mid)
        # Keep legacy meeting exports up to date without invoking summarization/AI.
        from . import summarize
        summarize.export_markdown(mid)
        return result
    return operation(update)


from . import assets_api  # noqa: E402  Step 6 image assets share this router's guards.
router.include_router(assets_api.router)
from . import publish_api  # noqa: E402  Step 7 explicit Google Docs publish shares these guards.
router.include_router(publish_api.router)
from . import gslides_api  # noqa: E402  Google Slides decks for presentation pages.
router.include_router(gslides_api.router)
