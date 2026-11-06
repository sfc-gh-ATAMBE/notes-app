"""Step 7 publish endpoints. Mounted via workspace_api (same-origin guards). Never reachable from chat.

The browser supplies only a page ref, a review token, an idempotency key, an explicit
text-only flag and (for manual reconciliation) a user-pasted Doc URL. Tool names,
arguments and destinations are always constructed server-side in ``mn.publish``.
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import chat, db, publish

router = APIRouter(prefix='/api/publish', tags=['publish'])


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Review(Strict):
    ref: str = Field(min_length=6, max_length=210)
    revision: int | None = Field(default=None, ge=0)


class Confirm(Strict):
    review_token: str = Field(min_length=10, max_length=100)
    idempotency_key: str = Field(min_length=8, max_length=100)
    allow_text_only: bool = False


class Reconcile(Strict):
    url: str = Field(min_length=10, max_length=600)


def guarded(call, *args, write=False, **kwargs):
    try:
        if call in (publish.confirm, publish.find_by_marker):
            return call(*args, **kwargs)
        with db.connect() as con:
            con.execute('begin immediate' if write else 'begin')
            return call(con, *args, **kwargs)
    except publish.Unavailable as exc:
        raise HTTPException(424, {'status': exc.status, 'reason': str(exc)}) from exc
    except (publish.Stale, chat.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    except publish.Blocked as exc:
        raise HTTPException(422, {'status': 'blocked', 'reason': str(exc)}) from exc
    except KeyError as exc:
        raise HTTPException(404, 'Publish record not found') from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/capability')
def capability(inspect: bool = False):
    if inspect:  # explicit read-only tools/list; never starts a sign-in
        with db.connect() as con:
            return publish.inspect(con)
    with db.connect() as con:
        return publish.capability(con)


@router.post('/review')
def review(body: Review):
    return guarded(publish.review, body.ref, body.revision, write=True)


@router.post('/confirm')
def confirm(body: Confirm):
    return guarded(publish.confirm, body.review_token, body.idempotency_key, body.allow_text_only)


@router.get('/receipts')
def receipts(ref: str):
    return {'ref': ref, 'receipts': guarded(publish.receipts, ref)}


@router.get('/jobs/{key}')
def job(key: str):
    return guarded(publish.job, key)


@router.post('/jobs/{key}/reconcile')
def reconcile(key: str, body: Reconcile):
    return guarded(publish.reconcile_url, key, body.url, write=True)


@router.post('/jobs/{key}/find-marker')
def find_marker(key: str):
    return guarded(publish.find_by_marker, key)


@router.get('/image-verification')
def image_verification():
    with db.connect() as con:
        return {'record': publish.verification(con), 'status': publish.capability(con)['image_publishing']}
