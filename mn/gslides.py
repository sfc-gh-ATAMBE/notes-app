"""Google Slides decks as the master copy for presentations.

The deck in Google Slides is authoritative: the app and chat agent read it fresh before
answering or editing, so changes made directly in Slides are always what they see.
Writes are a narrow, app-built allowlist of Slides API requests sent through the user's
Drive connector to decks this app created or the user explicitly linked. Every write
re-reads the deck first and refuses if it changed since the caller's read (the connector
does not expose revision pinning). A journal row is committed before dispatch; an
interrupted write is recorded as unknown and never replayed.
"""
import hashlib
import json
import re
import time
import uuid

from . import db, integrations, nova

SERVER = 'drive'
WRITE_TOOLS = {'create_presentation', 'batch_update_presentation'}
REQUEST_TYPES = {'createSlide', 'deleteObject', 'createShape', 'insertText', 'deleteText', 'updateTextStyle',
                 'updateParagraphStyle', 'createParagraphBullets', 'updatePageProperties', 'updateShapeProperties'}
CALL_TIMEOUT = 60
DECK_URL = re.compile(r'https://docs\.google\.com/presentation/d/([A-Za-z0-9_-]{20,200})')
DECK_ID = re.compile(r'[A-Za-z0-9_-]{20,200}')
MAX_SLIDES = 60
MAX_TEXT = 4000

# Approximate Snowflake brand palette (internal decks; not an official template).
BLUE, MID_BLUE, INK, ORANGE, WHITE, MIST = '29B5E8', '11567F', '1E1E1E', 'FF9F36', 'FFFFFF', 'F2F8FC'
W, H = 9144000, 5143500  # Google Slides default 16:9 page in EMU


class Unavailable(ValueError):
    pass


class Changed(ValueError):
    """The deck changed after the caller read it; nothing was written."""


def migrate(con):
    for column, kind in (('slides_id', 'text'), ('slides_url', 'text')):
        if column not in {row['name'] for row in con.execute('pragma table_info(note_pages)')}:
            con.execute(f'alter table note_pages add column {column} {kind}')
    con.execute('''create table if not exists gslides_ops (
        id text primary key, page_id text not null, presentation_id text, kind text not null,
        state text not null, request_json text not null, detail text not null default '',
        created_at real not null, updated_at real not null)''')


def recover(con):
    con.execute("update gslides_ops set state='unknown', detail='Process stopped after dispatch; not retried', "
                "updated_at=? where state='dispatching'", (time.time(),))


def _rgb(hex_value):
    return {'red': int(hex_value[0:2], 16) / 255, 'green': int(hex_value[2:4], 16) / 255, 'blue': int(hex_value[4:6], 16) / 255}


def _session(factory=None):
    try:
        return (factory or integrations.session)(SERVER, timeout=CALL_TIMEOUT)
    except nova.LoginRequired as exc:  # never start a browser sign-in from here
        raise Unavailable('Google Drive sign-in required; connect Drive from the app, then retry') from exc


def _json(text):
    text = nova.unwrap(text) if isinstance(text, str) else text
    if isinstance(text, dict):
        return text
    start, end = text.find('{'), text.rfind('}')
    return json.loads(text[start:end + 1]) if start >= 0 else {'text': text}


# ---------------------------------------------------------------- reading

def _element_text(element):
    text = element.get('text')
    return text.strip() if isinstance(text, str) else ''


def normalize(raw):
    """Deck -> [{id, index, title, body, title_id, body_id}] from the connector's simplified shape."""
    slides = []
    for index, slide in enumerate((raw.get('slides') or [])[:MAX_SLIDES]):
        elements = [e for e in slide.get('elements') or [] if isinstance(e, dict) and _element_text(e)]
        elements.sort(key=lambda e: ((e.get('transform') or {}).get('translateY', 0), (e.get('transform') or {}).get('translateX', 0)))
        ours = {e.get('objectId', '').rsplit('_', 1)[-1]: e for e in elements if str(e.get('objectId', '')).startswith('mn')}
        title = ours.get('t') or (elements[0] if elements else None)
        body = ours.get('b') or next((e for e in elements if e is not title), None)
        slides.append({'id': slide.get('objectId'), 'index': index,
                       'title': _element_text(title) if title else '', 'title_id': title.get('objectId') if title else None,
                       'body': _element_text(body).split('\n') if body else [], 'body_id': body.get('objectId') if body else None,
                       'other_text': [_element_text(e)[:300] for e in elements if e is not title and e is not body][:6]})
    return slides


def fingerprint(slides):
    return hashlib.sha256(json.dumps([[s['id'], s['title'], s['body'], s['other_text']] for s in slides]).encode()).hexdigest()[:16]


def read(presentation_id, session=None):
    if not DECK_ID.fullmatch(presentation_id or ''):
        raise ValueError('Invalid presentation id')
    session = session or _session()
    raw = _json(session.call('get_presentation', {'presentationId': presentation_id}))
    slides = normalize(raw)
    return {'presentation_id': presentation_id, 'title': raw.get('title', ''), 'slides': slides,
            'fingerprint': fingerprint(slides),
            'url': f'https://docs.google.com/presentation/d/{presentation_id}/edit'}


def thumbnail(presentation_id, slide_id, session=None):
    if not DECK_ID.fullmatch(presentation_id or '') or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', slide_id or ''):
        raise ValueError('Invalid slide')
    value = _json((session or _session()).call('get_page_thumbnail', {'presentationId': presentation_id,
                                                                      'pageObjectId': slide_id, 'thumbnailSize': 'MEDIUM'}))
    url = value.get('contentUrl') or value.get('url') or ''
    return url if url.startswith('https://') and '.googleusercontent.com/' in url else None


# ---------------------------------------------------------------- request building (brand template)

def _box(object_id, page, x, y, w, h):
    return {'createShape': {'objectId': object_id, 'shapeType': 'TEXT_BOX', 'elementProperties': {
        'pageObjectId': page, 'size': {'width': {'magnitude': w, 'unit': 'EMU'}, 'height': {'magnitude': h, 'unit': 'EMU'}},
        'transform': {'scaleX': 1, 'scaleY': 1, 'translateX': x, 'translateY': y, 'unit': 'EMU'}}}}


def _style(object_id, color, size, bold=False):
    return {'updateTextStyle': {'objectId': object_id, 'textRange': {'type': 'ALL'},
                                'style': {'foregroundColor': {'opaqueColor': {'rgbColor': _rgb(color)}},
                                          'fontSize': {'magnitude': size, 'unit': 'PT'}, 'bold': bold, 'fontFamily': 'Arial'},
                                'fields': 'foregroundColor,fontSize,bold,fontFamily'}}


def _text(object_id, text, color, size, bold=False, bullets=False):
    requests = [{'insertText': {'objectId': object_id, 'text': text}}, _style(object_id, color, size, bold)]
    if bullets:
        requests.append({'createParagraphBullets': {'objectId': object_id, 'textRange': {'type': 'ALL'},
                                                    'bulletPreset': 'BULLET_DISC_CIRCLE_SQUARE'}})
    return requests


def _clean(text, limit=MAX_TEXT):
    text = re.sub(r'[\x00-\x08\x0b-\x1f]', '', str(text or '')).strip()
    return text[:limit]


def slide_requests(title, body, *, insertion_index, cover=False, slide_id=None):
    """One branded slide: cover = Snowflake-blue background; content = white with a blue accent bar."""
    page = slide_id or 'mn' + uuid.uuid4().hex[:14]
    title, lines = _clean(title, 300) or ' ', [_clean(line, 500) for line in (body or []) if _clean(line, 500)][:12]
    requests = [{'createSlide': {'objectId': page, 'insertionIndex': insertion_index,
                                 'slideLayoutReference': {'predefinedLayout': 'BLANK'}}},
                {'updatePageProperties': {'objectId': page, 'fields': 'pageBackgroundFill.solidFill.color',
                                          'pageProperties': {'pageBackgroundFill': {'solidFill': {'color': {'rgbColor': _rgb(BLUE if cover else WHITE)}}}}}}]
    if cover:
        requests += [_box(page + '_t', page, 600000, 1700000, W - 1200000, 1100000)] + _text(page + '_t', title, WHITE, 36, True)
        if lines:
            requests += [_box(page + '_b', page, 600000, 2900000, W - 1200000, 1000000)] + _text(page + '_b', '\n'.join(lines), WHITE, 16)
        return page, requests
    bar = page + '_bar'
    requests += [{'createShape': {'objectId': bar, 'shapeType': 'RECTANGLE', 'elementProperties': {
                     'pageObjectId': page, 'size': {'width': {'magnitude': W, 'unit': 'EMU'}, 'height': {'magnitude': 90000, 'unit': 'EMU'}},
                     'transform': {'scaleX': 1, 'scaleY': 1, 'translateX': 0, 'translateY': 0, 'unit': 'EMU'}}}},
                 {'updateShapeProperties': {'objectId': bar, 'fields': 'shapeBackgroundFill.solidFill.color,outline.propertyState',
                                            'shapeProperties': {'shapeBackgroundFill': {'solidFill': {'color': {'rgbColor': _rgb(BLUE)}}},
                                                                'outline': {'propertyState': 'NOT_RENDERED'}}}}]
    requests += [_box(page + '_t', page, 450000, 300000, W - 900000, 700000)] + _text(page + '_t', title, MID_BLUE, 26, True)
    requests += [_box(page + '_b', page, 450000, 1150000, W - 900000, H - 1550000)] + _text(page + '_b', '\n'.join(lines) or ' ', INK, 16, bullets=bool(lines))
    return page, requests


def set_text_requests(slide, title=None, body=None):
    """Replace a slide's title/body text in place, keeping its other content and layout."""
    requests = []
    for key, value, color, size, bold in (('title', title, MID_BLUE, 26, True), ('body', body, INK, 16, False)):
        if value is None:
            continue
        object_id = slide.get(key + '_id')
        if not object_id:
            raise ValueError(f'Slide {slide["index"] + 1} has no {key} text box to edit')
        text = _clean(value, 300) if key == 'title' else '\n'.join(l for l in (_clean(x, 500) for x in value) if l)[:MAX_TEXT]
        if (slide[key] if key == 'title' else '\n'.join(slide[key])):
            requests.append({'deleteText': {'objectId': object_id, 'textRange': {'type': 'ALL'}}})
        if text:
            requests.append({'insertText': {'objectId': object_id, 'text': text}})
            if object_id.startswith('mn'):  # keep brand styling on decks we built
                requests.append(_style(object_id, WHITE if slide['index'] == 0 else color, 36 if slide['index'] == 0 and key == 'title' else size, bold))
    return requests


def check_requests(requests):
    for request in requests:
        if not isinstance(request, dict) or len(request) != 1 or next(iter(request)) not in REQUEST_TYPES:
            raise ValueError('Unsupported Slides request')
        if 'createImage' in json.dumps(request) or 'replaceAllShapesWithImage' in json.dumps(request):
            raise ValueError('Images are not written')
    return requests


# ---------------------------------------------------------------- writing (journaled, guarded)

def _write(session, name, args):
    if name not in WRITE_TOOLS:
        raise PermissionError('Write tool not allowed')
    tool = session.tools().get(name)
    if not tool or (tool.get('annotations') or {}).get('readOnlyHint') is not False:
        raise Unavailable(f'Connector has no {name} write tool')
    result = session.rpc('tools/call', {'name': name, 'arguments': args}, timeout=CALL_TIMEOUT)
    text = ''.join(c.get('text', '') for c in result.get('content', []) if c.get('type') == 'text')
    if result.get('isError'):
        raise RuntimeError('Google Slides rejected the change: ' + text[:300])
    return text


def _journal(page_id, presentation_id, kind, requests):
    op = uuid.uuid4().hex
    with db.connect() as con:
        con.execute('insert into gslides_ops(id,page_id,presentation_id,kind,state,request_json,created_at,updated_at) values(?,?,?,?,?,?,?,?)',
                    (op, page_id, presentation_id, kind, 'dispatching', json.dumps(requests)[:500000], time.time(), time.time()))
    return op


def _finish(op, state, detail=''):
    with db.connect() as con:
        con.execute('update gslides_ops set state=?, detail=?, updated_at=? where id=?', (state, detail[:500], time.time(), op))


def deck_for(page_id):
    with db.connect() as con:
        row = con.execute('select id, title, slides_id from note_pages where id=?', (page_id,)).fetchone()
    if not row:
        raise KeyError('Page not found')
    return row


def create(page_id, outline, factory=None):
    """Create a branded deck for a page from [(title, [lines])]; link it. Returns the read deck."""
    row = deck_for(page_id)
    if row['slides_id']:
        raise ValueError('This presentation already has a Google Slides deck')
    session = _session(factory)
    op = _journal(page_id, None, 'create', [{'title': row['title']}])
    try:
        created = _json(_write(session, 'create_presentation', {'title': _clean(row['title'], 200) or 'Presentation'}))
    except Exception as exc:
        _finish(op, 'unknown' if not isinstance(exc, RuntimeError) else 'failed', type(exc).__name__)
        raise
    presentation_id = next((v for k in ('presentationId', 'id') if DECK_ID.fullmatch(str(v := created.get(k, '')))), None)
    if not presentation_id and (match := DECK_URL.search(json.dumps(created))):
        presentation_id = match[1]
    if not presentation_id:
        _finish(op, 'unknown', 'Created deck could not be identified')
        raise Unavailable('Google created a deck but its id could not be identified; check Drive before retrying')
    with db.connect() as con:
        con.execute('update note_pages set slides_id=?, slides_url=? where id=?',
                    (presentation_id, f'https://docs.google.com/presentation/d/{presentation_id}/edit', page_id))
        con.execute('update gslides_ops set presentation_id=? where id=?', (presentation_id, op))
    _finish(op, 'done')
    deck = read(presentation_id, session)
    outline = outline or [(row['title'], [])]
    requests = [{'deleteObject': {'objectId': s['id']}} for s in deck['slides']]
    for index, (title, lines) in enumerate(outline[:MAX_SLIDES]):
        requests += slide_requests(title, lines, insertion_index=index, cover=index == 0)[1]
    apply_requests(page_id, presentation_id, requests, deck['fingerprint'], session=session, kind='template')
    return read(presentation_id, session)


def link(page_id, url):
    match = DECK_URL.search(url or '')
    if not match:
        raise ValueError('Paste a Google Slides link (docs.google.com/presentation/d/…)')
    deck = read(match[1])  # proves the user can read it before linking
    with db.connect() as con:
        con.execute('update note_pages set slides_id=?, slides_url=? where id=?', (match[1], deck['url'], page_id))
    return deck


def unlink(page_id):
    with db.connect() as con:
        con.execute('update note_pages set slides_id=null, slides_url=null where id=?', (page_id,))


def apply_requests(page_id, presentation_id, requests, expected, *, session=None, kind='edit'):
    """Guarded write: re-read, refuse if changed since `expected`, journal, dispatch once."""
    row = deck_for(page_id)
    if row['slides_id'] != presentation_id:
        raise PermissionError('Deck is not linked to this presentation')
    check_requests(requests)
    if not requests:
        return read(presentation_id, session)
    session = session or _session()
    if read(presentation_id, session)['fingerprint'] != expected:
        raise Changed('The deck changed in Google Slides since it was read; nothing was written. Review the latest slides and try again')
    op = _journal(page_id, presentation_id, kind, requests)
    try:
        _write(session, 'batch_update_presentation', {'presentationId': presentation_id, 'requests': requests})
    except RuntimeError as exc:
        _finish(op, 'failed', str(exc))
        raise ValueError(str(exc)) from exc
    except Exception as exc:
        _finish(op, 'unknown', type(exc).__name__ + '; not retried')
        raise Unavailable('No confirmed response from Google Slides; the change may or may not have applied. Not retried') from exc
    _finish(op, 'done')
    with db.connect() as con:  # search re-reads the deck on its next pass
        if con.execute("select 1 from sqlite_master where name='linked_docs'").fetchone():
            con.execute("update linked_docs set fetched_at=0 where identity=?", ('drive:' + presentation_id,))
    return read(presentation_id, session)


def operations(deck, ops):
    """Agent/UI operations -> requests. ops: set_text | add_slide | delete_slide, addressed by slide id."""
    by_id = {s['id']: s for s in deck['slides']}
    requests, offset = [], 0
    for op in ops[:40]:
        kind = op.get('op')
        if kind == 'set_text':
            slide = by_id.get(op.get('slide'))
            if not slide:
                raise ValueError('Unknown slide')
            requests += set_text_requests(slide, op.get('title'), op.get('body'))
        elif kind == 'add_slide':
            after = op.get('after')
            index = (by_id[after]['index'] + 1 if after in by_id else len(deck['slides'])) + offset
            requests += slide_requests(op.get('title', ''), op.get('body') or [], insertion_index=index)[1]
            offset += 1
        elif kind == 'delete_slide':
            if op.get('slide') not in by_id:
                raise ValueError('Unknown slide')
            requests.append({'deleteObject': {'objectId': op['slide']}})
        else:
            raise ValueError('Unsupported slide operation')
    return requests
