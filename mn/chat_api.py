"""Isolated Step-1 router. Parent mounts it behind existing same-origin guards.

No worker startup, migration, provider/sign-in calls or server import side effects.
"""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import chat, chat_agent, chat_apply, chat_authoring, context_refs, db

router = APIRouter(prefix='/api/chat', tags=['chat'])


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class Target(StrictBody):
    ref: str = Field(min_length=1, max_length=500)
    revision: int | None = Field(ge=0)
    content_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    editor_generation: int = Field(ge=0)
    selection: str = Field(default='', max_length=4000)


class Submission(StrictBody):
    request_id: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=12000)
    target: Target | None = None


class Navigation(StrictBody):
    target: Target | None = None


class StartNew(StrictBody):
    request_id: str = Field(min_length=1, max_length=100)
    confirmed: bool


def operation(call, *args, write=False, **kwargs):
    try:
        with db.connect() as con:
            con.execute('begin immediate' if write else 'begin')
            return call(con, *args, **kwargs)
    except chat.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, 'Chat record not found') from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def saved_target(con, ref):
    context_refs.parse(ref)
    if ref.split(':')[0] not in ('page', 'meeting', 'document', 'transcript', 'summary'):
        raise ValueError('Only saved chat targets are supported')
    value = context_refs.resolve(con, ref)
    if value['availability'] != 'available' or value.get('historical'):
        raise ValueError('Current saved target unavailable')
    return {key: value[key] for key in ('ref', 'revision', 'content_hash', 'title', 'href')}


@router.get('/target')
def target(ref: str = Query(..., min_length=1, max_length=500)):
    # Canonical reader only; does not materialize documents or expose private DB access.
    return operation(saved_target, ref)


@router.get('/conversations/{key}/latest-turn')
def latest_turn(key: str):
    def read(con):
        chat.conversation(con, key)
        row = con.execute('select id from chat_turns where conversation_id=? order by created_at desc,id desc limit 1', (key,)).fetchone()
        return chat.turn(con, row[0]) if row else None
    return operation(read)


@router.get('/default')
def default():
    return operation(chat.default, write=True)


@router.get('/conversations')
def conversations():
    return operation(chat.listing)


@router.post('/conversations')
def start_new(body: StartNew):
    return operation(chat.new_conversation, body.request_id, confirmed=body.confirmed, write=True)


@router.get('/conversations/{key}/messages')
def messages(key: str, before: int | None = Query(None, ge=0), limit: int = Query(50, ge=1, le=100)):
    return operation(chat.history, key, before, limit)


@router.post('/conversations/{key}/context')
def navigate(key: str, body: Navigation):
    return operation(chat.navigate, key, body.target.model_dump() if body.target else None, write=True)


@router.get('/conversations/{key}/context')
def navigation(key: str, after: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return operation(chat.navigation, key, after, limit)


@router.post('/conversations/{key}/turns', status_code=202)
def submit(key: str, body: Submission):
    return operation(chat.submit, key, body.request_id, body.message,
                     body.target.model_dump() if body.target else None, write=True)


@router.get('/turns/{turn_id}')
def status(turn_id: str):
    return operation(chat.turn, turn_id)


@router.get('/turns/{turn_id}/events')
def events(turn_id: str, after: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return operation(chat.events, turn_id, after, limit)


@router.post('/turns/{turn_id}/cancel')
def cancel(turn_id: str):
    return operation(chat.cancel, turn_id, write=True)


@router.post('/turns/{turn_id}/retry-session')
def retry(turn_id: str):
    return operation(chat_agent.resume, turn_id, write=True)


# Step 3 authoring workflow. Approval is only this structured endpoint; never chat text.
RefField = Field(min_length=1, max_length=210, pattern=r'^page:[A-Za-z0-9_-]{1,200}$')


class AuthoringStart(StrictBody):
    ref: str = RefField
    request_id: str = Field(min_length=1, max_length=100)
    goal: str = Field(min_length=1, max_length=2000)


class AuthoringStep(StrictBody):
    ref: str = RefField
    base_version: int = Field(ge=0)


class AuthoringAnswers(AuthoringStep):
    answers: dict[str, str] = Field(default_factory=dict, max_length=12)
    skip: list[str] = Field(default_factory=list, max_length=12)


class AuthoringSources(AuthoringStep):
    add: list[str] = Field(default_factory=list, max_length=8)
    remove: list[str] = Field(default_factory=list, max_length=20)


class AuthoringApproval(AuthoringStep):
    request_id: str = Field(min_length=1, max_length=100)
    selection_fingerprint: str = Field(pattern=r'^[0-9a-f]{64}$')
    scope_fingerprint: str = Field(pattern=r'^[0-9a-f]{64}$')


class AuthoringReady(AuthoringStep):
    allow_open_items: bool


def managed(call, *args, **kwargs):
    """Coordinator manages its own transactions (provider/model work stays outside them)."""
    from . import workspace
    try:
        return call(*args, **kwargs)
    except (chat.Conflict, workspace.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, 'Authoring record not found') from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/authoring')
def authoring_state(ref: str = Query(..., min_length=1, max_length=210)):
    return operation(chat_authoring.read, ref)


@router.get('/authoring/package')
def authoring_package(ref: str = Query(..., min_length=1, max_length=210)):
    return operation(chat_authoring.evidence_package, ref)


@router.post('/authoring/start')
def authoring_start(body: AuthoringStart):
    return operation(chat_authoring.start, body.ref, body.request_id, body.goal, write=True)


@router.post('/authoring/answers')
def authoring_answers(body: AuthoringAnswers):
    return operation(chat_authoring.answer, body.ref, body.base_version, body.answers, body.skip, write=True)


@router.post('/authoring/propose')
def authoring_propose(body: AuthoringStep):
    return operation(chat_authoring.propose, body.ref, body.base_version, write=True)


@router.post('/authoring/sources')
def authoring_sources(body: AuthoringSources):
    return operation(chat_authoring.sources, body.ref, body.base_version, body.add, body.remove, write=True)


@router.post('/authoring/approve')
def authoring_approve(body: AuthoringApproval):
    return operation(chat_authoring.approve, body.ref, body.base_version, body.request_id,
                     body.selection_fingerprint, body.scope_fingerprint, write=True)


@router.post('/authoring/gather')
def authoring_gather(body: AuthoringStep):
    return managed(chat_authoring.gather, body.ref, body.base_version)


@router.post('/authoring/refine')
def authoring_refine(body: AuthoringStep):
    return managed(chat_authoring.refine, body.ref, body.base_version)


@router.post('/authoring/ready')
def authoring_ready(body: AuthoringReady):
    return operation(chat_authoring.ready, body.ref, body.base_version, body.allow_open_items, write=True)


@router.post('/authoring/cancel')
def authoring_cancel(body: AuthoringStep):
    return operation(chat_authoring.cancel, body.ref, body.base_version, write=True)


# Step 5 guarded writes. Each mutating call needs a client request ID and the
# client's freshly pinned target (saved revision/hash after flushing the editor).
EditRef = Field(min_length=1, max_length=210, pattern=r'^(?:page|document):[A-Za-z0-9_-]{1,200}$')


class Guarded(StrictBody):
    request_id: str = Field(min_length=1, max_length=100, pattern=r'^[A-Za-z0-9_.-]+$')
    target: Target


class Activity(StrictBody):
    base_revision: int = Field(ge=0)


def exported(result):
    if result.get('state') == 'applied':
        chat_apply.export(result.get('ref'))
    return result


@router.get('/turns/{turn_id}/mutation')
def turn_mutation(turn_id: str):
    return operation(chat_apply.turn_mutation, turn_id)


@router.get('/proposals/{proposal_id}')
def proposal_review(proposal_id: str):
    return operation(chat_apply.review, proposal_id)


@router.post('/proposals/{proposal_id}/rebase')
def proposal_rebase(proposal_id: str, body: Guarded):
    return exported(operation(chat_apply.rebase, proposal_id, body.request_id, body.target.model_dump(), write=True))


@router.post('/proposals/{proposal_id}/discard')
def proposal_discard(proposal_id: str):
    return operation(chat_apply.discard, proposal_id, write=True)


@router.post('/operations/{operation_id}/undo')
def operation_undo(operation_id: str, body: Guarded):
    return exported(operation(chat_apply.undo, operation_id, body.request_id, body.target.model_dump(), write=True))


@router.get('/endnotes')
def endnotes(ref: str = Query(..., min_length=1, max_length=210, pattern=r'^(?:page|document):[A-Za-z0-9_-]{1,200}$')):
    return operation(chat_apply.endnotes, ref)


@router.post('/pages/{key}/activity')
def page_activity(key: str, body: Activity):
    return operation(chat_apply.page_activity, key, body.base_revision, write=True)
