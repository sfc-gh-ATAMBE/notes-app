"""Validated local workspace APIs; no cloud or recording side effects."""
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ConfigDict

from . import db, richdoc, workspace

router = APIRouter()


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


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
    base_revision: int = Field(ge=0)


class DocumentEdit(Completion):
    body: dict


class PersonEdit(Completion):
    name: str = Field(min_length=1, max_length=200)
    aliases: list[str] = Field(default_factory=list, max_length=30)
    identifiers: list[dict[str, str]] = Field(default_factory=list, max_length=10)


class ClaimReview(Completion):
    decision: str
    fields: dict[str, Any] = Field(default_factory=dict)


@router.get('/api/knowledge')
def knowledge_graph():
    from . import knowledge
    return knowledge.snapshot()


@router.put('/api/knowledge/people/{key}')
def knowledge_person(key: str, body: PersonEdit):
    from . import knowledge
    return operation(knowledge.edit_person, key, body.base_revision, body.name, body.aliases, body.identifiers)


@router.post('/api/knowledge/claims/{key}/review')
def knowledge_claim(key: str, body: ClaimReview):
    from . import knowledge
    return operation(knowledge.review, 'knowledge_claims', key, body.base_revision, body.decision, body.fields)


@router.post('/api/knowledge/assignments/{key}/review')
def knowledge_assignment(key: str, body: ClaimReview):
    from . import knowledge
    return operation(knowledge.review, 'knowledge_assignments', key, body.base_revision, body.decision, body.fields)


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
        page = workspace.create_page(body.title, body.workstream_id, body.body)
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
        return {"markdown": "# " + page["title"] + "\n\n" + richdoc.to_markdown(page["body"]), "id": key, "revision": page["revision"]}
    return operation(export)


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
