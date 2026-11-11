"""Google Slides deck endpoints for presentation pages (mounted via workspace_api guards).

The browser supplies only a page id, the fingerprint it last saw, a pasted deck link, or
plain slide text/ids. Slides API requests are always built server-side in ``mn.gslides``.
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import gslides, richdoc, workspace

router = APIRouter(prefix='/api/note-pages/{page_id}/deck', tags=['slides'])


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Link(Strict):
    url: str = Field(min_length=20, max_length=600)


class Operation(Strict):
    op: str = Field(pattern='^(set_text|add_slide|delete_slide)$')
    slide: str | None = Field(default=None, max_length=100)
    after: str | None = Field(default=None, max_length=100)
    title: str | None = Field(default=None, max_length=300)
    body: list[str] | None = Field(default=None, max_length=12)


class Edit(Strict):
    fingerprint: str = Field(min_length=8, max_length=40)
    operations: list[Operation] = Field(min_length=1, max_length=40)


def call(fn, *args):
    try:
        return fn(*args)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except gslides.Changed as exc:
        raise HTTPException(409, str(exc)) from exc
    except gslides.Unavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except (ValueError, PermissionError) as exc:
        raise HTTPException(422, str(exc)) from exc


def outline(page):
    """Seed slides from the page outline: each top-level heading starts a slide."""
    slides, current = [], None
    for node in page['body'].get('content', []):
        text = richdoc.to_markdown({'type': 'doc', 'content': [node]}, plain=True).strip()
        if node.get('type') == 'heading' or current is None:
            current = [text if node.get('type') == 'heading' else page['title'], []]
            slides.append(current)
            if node.get('type') == 'heading':
                continue
        current[1] += [line.lstrip('-*• ').strip() for line in text.splitlines() if line.strip()]
    return [(title, lines) for title, lines in slides if title or lines] or [(page['title'], [])]


@router.get('')
def deck(page_id: str):
    row = call(gslides.deck_for, page_id)
    if not row['slides_id']:
        return {'linked': False}
    return {'linked': True, **call(gslides.read, row['slides_id'])}


@router.post('')
def create(page_id: str):
    page = call(workspace.read_page, page_id)
    return {'linked': True, **call(gslides.create, page_id, outline(page))}


@router.post('/link')
def link(page_id: str, body: Link):
    call(gslides.deck_for, page_id)
    return {'linked': True, **call(gslides.link, page_id, body.url)}


@router.delete('/link')
def unlink(page_id: str):
    call(gslides.deck_for, page_id)
    gslides.unlink(page_id)
    return {'linked': False}


@router.post('/edit')
def edit(page_id: str, body: Edit):
    row = call(gslides.deck_for, page_id)
    if not row['slides_id']:
        raise HTTPException(409, 'No Google Slides deck linked')
    current = call(gslides.read, row['slides_id'])
    if current['fingerprint'] != body.fingerprint:
        raise HTTPException(409, 'The deck changed in Google Slides since you loaded it; nothing was written. Refresh and try again.')
    requests = call(gslides.operations, current, [op.model_dump(exclude_none=True) for op in body.operations])
    return {'linked': True, **call(gslides.apply_requests, page_id, row['slides_id'], requests, current['fingerprint'])}


@router.get('/thumbnail/{slide_id}')
def thumbnail(page_id: str, slide_id: str):
    row = call(gslides.deck_for, page_id)
    if not row['slides_id']:
        raise HTTPException(404, 'No deck')
    return {'url': call(gslides.thumbnail, row['slides_id'], slide_id)}
