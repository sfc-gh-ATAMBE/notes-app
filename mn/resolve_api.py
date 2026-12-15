"""HTTP surface for mn.resolve (same-origin guarded by the server's local_only middleware)."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from . import resolve

router = APIRouter(prefix='/api/resolve', tags=['resolve'])


@router.get('/{kind}')
def lookup(kind: str, q: str = Query(..., min_length=1, max_length=200),
           context: str = Query('', max_length=2000), limit: int = Query(5, ge=1, le=20)):
    fn = {'person': resolve.person, 'document': resolve.document, 'channel': resolve.channel}.get(kind)
    if not fn:
        raise HTTPException(404, 'kind must be person, document or channel')
    return fn(q, context, limit)


class Alias(BaseModel):
    alias: str = Field(min_length=1, max_length=200)
    kind: str = Field(pattern='^(person|document|channel)$')
    target: str = Field(min_length=1, max_length=500)
    context: str = Field('', max_length=500)


@router.post('/aliases')
def alias(body: Alias):
    return resolve.learn(body.alias, body.kind, body.target, body.context)
