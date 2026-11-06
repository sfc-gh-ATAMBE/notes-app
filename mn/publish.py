"""Step 7: explicit, user-confirmed Google Docs publish of one reviewed page revision.

Separate from agent execution and from ``nova.Session.call`` (which stays read-only).
The only remote write this module can perform is ``create_file`` on the app's own Nova
``drive`` server, with arguments constructed here: reviewed title, reviewed HTML,
Google Doc mimeType, text/html source, NO parentId, never confirmExternalDestination,
never any sharing. Nothing from the browser (tool names, args, paths, URLs) is passed
through. ``insert_doc_image`` and every share/delete/move/update tool are never used.

Durable journal: a job row reaches ``dispatching`` (committed) BEFORE the remote call.
Timeout/disconnect/crash after that is ``unknown``: never retried, never recreated.
Unverified (no real call was made while building this): the create_file response shape
and whether Google converts ``data:`` image URIs; images stay blocked until an explicit
verification job (``verify_image_route(confirm=True)``) records success.
"""
import base64
import hashlib
import html
import json
import re
import secrets
import struct
import time
import zlib

from . import assets, chat, chat_apply, context_refs as refs, db, nova, richdoc

SERVER = 'drive'
TOOL = 'create_file'
DOC_MIME = 'application/vnd.google-apps.document'
SOURCE_MIME = 'text/html'
DESTINATION = 'My Drive (private, not shared)'
MAX_HTML_BYTES = 2 * 1024 * 1024
REVIEW_SECONDS = 1800
CALL_TIMEOUT = 90
DOC_URL = re.compile(r'https://docs\.google\.com/document/d/([A-Za-z0-9_-]{20,200})(?:/[A-Za-z0-9_/-]{0,40})?(?:\?[A-Za-z0-9_=&.-]{0,200})?(?:#[A-Za-z0-9_=.-]{0,100})?')
DOC_ID = re.compile(r'[A-Za-z0-9_-]{20,200}')
LIMITATIONS = [
    'Creates a NEW Google Doc; later local edits never update it. Republishing creates another reviewed Doc.',
    'The document is created at the connector default location (expected: your private My Drive root). This app never shares it.',
    'HTML-to-Google-Doc conversion is performed by Google; exact formatting (task-list checkboxes, code styling, anchors) may differ.',
    'Citation markers link to numbered Endnotes inside the Doc; local app sources are listed by title and reference only and are not accessible to external readers.',
    'The connector response format is unverified; if the created Doc cannot be identified with confidence, the outcome is recorded as unknown and never retried automatically.',
]

_capability = {'text_publishing': 'not_inspected', 'image_publishing': 'unverified',
               'reason': 'Connector not inspected yet', 'inspected_at': None}
_VERIFIER = object()  # Only verify_image_route holds this; chat/agent code cannot set the record.


class Stale(ValueError):
    pass


class Blocked(ValueError):
    pass


class Unavailable(ValueError):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def migrate(con):
    con.execute('''create table if not exists publish_reviews (
        token text primary key, ref text not null, review_json text not null, created_at real not null)''')
    con.execute('''create table if not exists publish_jobs (
        idempotency_key text primary key, fingerprint text not null, ref text not null,
        revision integer, review_json text not null, marker text not null, state text not null,
        doc_id text, url text, images_included integer not null, text_only integer not null,
        html_sha256 text, detail_json text not null default '{}', created_at real not null,
        dispatched_at real, published_at real, updated_at real not null)''')
    con.execute('create index if not exists publish_jobs_ref on publish_jobs(ref, created_at)')
    con.execute('''create table if not exists publish_image_verification (
        id integer primary key autoincrement, doc_id text, verified integer not null,
        result_json text not null, created_at real not null)''')
    con.execute('''create trigger if not exists publish_job_identity before update of
        idempotency_key,fingerprint,ref,revision,review_json,marker,created_at on publish_jobs
        begin select raise(abort,'Immutable publish identity'); end''')
    for action in ('update', 'delete'):
        con.execute(f'''create trigger if not exists publish_image_verification_no_{action}
            before {action} on publish_image_verification
            begin select raise(abort,'Immutable verification record'); end''')


def recover(con):
    """Startup: a dispatched-but-unfinished create is unknown. Never replay."""
    now = time.time()
    con.execute("update publish_jobs set state='unknown', updated_at=?, detail_json=? where state='dispatching'",
                (now, json.dumps({'reason': 'Process stopped after dispatch; the Doc may or may not exist. '
                                            'Not retried. Reconcile using the publication marker.'})))
    con.execute("update publish_jobs set state='not_dispatched', updated_at=? where state='preparing'", (now,))


def sha(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


# ---------------------------------------------------------------- capability

def image_verified(con):
    row = con.execute('select verified from publish_image_verification order by id desc limit 1').fetchone()
    return bool(row and row[0])


def check_tool(session):
    """Return the create_file tool schema if it matches what we will send; else raise Unavailable."""
    tool = session.tools().get(TOOL)
    if not tool:
        raise Unavailable('unsupported', f'Connector has no {TOOL} tool')
    schema = tool.get('inputSchema') or {}
    props, required = schema.get('properties') or {}, set(schema.get('required') or [])
    ours = {'name', 'content', 'mimeType', 'sourceMimeType'}
    if not ours <= set(props):
        raise Unavailable('unsupported', f'{TOOL} schema lacks: ' + ', '.join(sorted(ours - set(props))))
    if not {'name', 'content'} <= required or not required <= ours:
        raise Unavailable('unsupported', f'{TOOL} required fields differ: ' + ', '.join(sorted(required)))
    for key in ours:
        if props[key].get('type') not in (None, 'string'):
            raise Unavailable('unsupported', f'{TOOL}.{key} is not a string')
    if (tool.get('annotations') or {}).get('readOnlyHint') is not False:
        raise Unavailable('unsupported', f'{TOOL} is not declared as a write tool (readOnlyHint false)')
    return tool


def open_session(factory=None):
    try:
        return (factory or nova.Session)(SERVER, timeout=CALL_TIMEOUT)
    except nova.LoginRequired as exc:  # never start a browser login from here
        raise Unavailable('sign_in_required', 'Google Drive sign-in required (mn connect drive): ' + str(exc)) from exc


def inspect(con=None, factory=None):
    """Read-only tools/list. Explicit only; never on import or GET without inspect=true."""
    try:
        check_tool(open_session(factory))
        status, reason = 'supported', f'{TOOL} available with the expected schema'
    except Unavailable as exc:
        status, reason = exc.status, str(exc)
    except Exception as exc:  # network etc.
        status, reason = 'unavailable', 'Connector inspection failed: ' + type(exc).__name__
    _capability.update(text_publishing=status, reason=reason, inspected_at=time.time())
    return capability(con)


def capability(con=None):
    out = dict(_capability)
    verified = False
    if con is not None:
        verified = image_verified(con)
    out['image_publishing'] = 'verified' if verified else 'unverified'
    if not verified:
        out['image_reason'] = ('Image embedding via data: URIs has not been verified on this account; '
                               'documents with images are blocked unless you publish text-only.')
    return out


# ---------------------------------------------------------------- HTML assembly

def _e(value):
    return html.escape(str(value), quote=True)


def _external(href):
    try:
        return richdoc.safe_url(href) and not refs.internal_ref(href)
    except Exception:
        return False


def render(con, ref, body, title, *, images, marker=None):
    """Exact reviewed revision -> escaped HTML. ``images``: True embed, False omit (text-only)."""
    richdoc.validate(body)
    numbers = richdoc.citation_numbers(body)  # same numbering as local endnotes
    asset_hashes, omitted = [], 0

    def claim(node):
        return next((m for m in node.get('marks', []) if m['type'] == 'citation'), None) if node.get('type') == 'text' else None
    suppress = set()

    def scan(node):
        kids = node.get('content', [])
        for left, right in zip(kids, kids[1:]):
            if claim(left) is not None and claim(left) == claim(right):
                suppress.add(id(left))
        for kid in kids:
            scan(kid)
    scan(body)

    def suffix(node):
        mark = claim(node)
        if mark is None or id(node) in suppress:
            return ''
        attrs = mark.get('attrs', {})
        if attrs.get('status', 'cited') != 'cited':
            return ' [' + _e(attrs['status']) + ']'
        return ''.join(f'<sup><a href="#endnote-{numbers[k]}">[{numbers[k]}]</a></sup>'
                       for k in richdoc.citation_attrs(attrs))

    def text(node):
        out = _e(node['text']).replace('\n', '<br>')
        link = None
        for mark in node.get('marks', []):
            kind = mark['type']
            if kind in ('bold', 'italic', 'underline', 'code'):
                tag = {'bold': 'strong', 'italic': 'em', 'underline': 'u', 'code': 'code'}[kind]
                out = f'<{tag}>{out}</{tag}>'
            elif kind == 'link':
                link = mark['attrs'].get('href')
        if link is not None:
            internal = refs.internal_ref(link)
            if internal:
                try:
                    label = refs.resolve(con, internal)['title']
                except Exception:
                    label = internal
                out += (' <em>[local app reference: ' + _e(label) + ' - ' + _e(internal)
                        + '; not accessible to external readers]</em>')
            elif _external(link):
                out = f'<a href="{_e(link)}">{out}</a>'
        return out + suffix(node)

    def node_html(node):
        nonlocal omitted
        kind, kids = node['type'], node.get('content', [])
        inner = lambda: ''.join(node_html(k) for k in kids)
        attrs = node.get('attrs', {})
        if kind == 'text':
            return text(node)
        if kind == 'hardBreak':
            return '<br>'
        if kind == 'paragraph':
            return f'<p>{inner()}</p>'
        if kind == 'heading':
            return f'<h{attrs["level"]}>{inner()}</h{attrs["level"]}>'
        if kind == 'bulletList':
            return f'<ul>{inner()}</ul>'
        if kind == 'orderedList':
            start = attrs.get('start', 1)
            return f'<ol start="{int(start)}">{inner()}</ol>' if start != 1 else f'<ol>{inner()}</ol>'
        if kind == 'taskList':
            return f'<ul>{inner()}</ul>'
        if kind == 'listItem':
            return f'<li>{inner()}</li>'
        if kind == 'taskItem':
            box = '[x] ' if attrs.get('checked') else '[ ] '
            return f'<li>{box}{inner()}</li>'
        if kind == 'blockquote':
            return f'<blockquote>{inner()}</blockquote>'
        if kind == 'codeBlock':
            return '<pre><code>' + ''.join(_e(k['text']) for k in kids) + '</code></pre>'
        if kind == 'image':
            if not images:
                omitted += 1
                return ''
            row, data = assets.read(con, attrs['asset'])  # verifies sha256 against receipt
            asset_hashes.append(row['sha256'])
            src = 'data:' + row['mime'] + ';base64,' + base64.b64encode(data).decode()
            out = f'<p><img src="{src}" alt="{_e(attrs.get("alt") or "")}"></p>'
            if attrs.get('caption'):
                out += f'<p><em>{_e(attrs["caption"])}</em></p>'
            return out
        if kind == 'doc':
            return inner()
        raise ValueError('Unsupported node for publishing')

    parts = [f'<h1>{_e(title)}</h1>', node_html(body)]
    if not images and assets.image_ids(body):
        parts.append(f'<p><em>{len(assets.image_ids(body))} image(s) from the local document were omitted '
                     '(text-only publish).</em></p>')
    notes = chat_apply.endnotes(con, ref)
    if notes['endnotes']:
        items = ''.join(f'<li id="endnote-{n["number"]}">{_e(chat_apply.describe_note(n))}</li>' for n in notes['endnotes'])
        parts.append(f'<h2 id="endnotes">Endnotes</h2><ol>{items}</ol><p><em>{_e(notes["limitation"])}</em></p>')
    if notes['sources']:
        items = ''.join('<li>' + _e(s['title']) + ' (' + _e(s['ref']) + ')' + ' - retrieved '
                        + _e(chat_apply.stamp(s.get('retrieved_at'))) + '</li>' for s in notes['sources'])
        parts.append('<h2>Sources consulted</h2><ul>' + items + '</ul><p><em>Local app sources are listed by '
                     'title and reference; they are not accessible to external readers.</em></p>')
    if marker:
        parts.append(f'<p><small>Published from Meeting Notes. Publication id: {_e(marker)}</small></p>')
    document = '<!DOCTYPE html><html><head><meta charset="utf-8"><title>' + _e(title) + '</title></head><body>' \
               + ''.join(parts) + '</body></html>'
    if len(document.encode()) > MAX_HTML_BYTES:
        raise Blocked(f'Published HTML exceeds {MAX_HTML_BYTES // (1024 * 1024)} MB')
    citation_hash = sha(json.dumps(sorted(numbers.items()), sort_keys=True))
    return document, {'asset_hashes': sorted(asset_hashes), 'images_omitted': omitted,
                      'citation_hash': citation_hash, 'citations': len(numbers)}


# ---------------------------------------------------------------- review / confirm

def snapshot(con, ref):
    if not re.fullmatch(r'page:[A-Za-z0-9_-]{1,200}', ref or ''):
        raise ValueError('Only Document/Note pages can be published')
    meta = refs.resolve(con, ref)
    if meta['availability'] != 'available' or meta.get('historical'):
        raise KeyError('Page not available')
    if chat_apply.lease_active(con, ref):
        raise Stale('The page has unsaved edits; save it before publishing')
    return meta, chat_apply.current_body(con, ref)


def _pin(con, ref, meta, body):
    has_images = bool(assets.image_ids(body))
    verified = image_verified(con)
    full = text_only = None
    if not has_images or verified:
        doc, info = render(con, ref, body, meta['title'], images=True)
        full = {'html_sha256': sha(doc), **info}
    if has_images:
        doc, info = render(con, ref, body, meta['title'], images=False)
        text_only = {'html_sha256': sha(doc), **info}
    image_ids = list(dict.fromkeys(assets.image_ids(body)))
    hashes = sorted(assets.metadata(con, key)['sha256'] for key in image_ids)
    return {'ref': ref, 'revision': meta['revision'], 'content_hash': meta['content_hash'], 'title': meta['title'],
            'images': len(image_ids), 'image_asset_hashes': hashes,
            'image_status': 'none' if not has_images else 'included' if verified else 'blocked',
            'full': full, 'text_only': text_only}


def review(con, ref, revision=None):
    meta, body = snapshot(con, ref)
    if revision is not None and revision != meta['revision']:
        raise Stale('Page revision changed; reload before publishing')
    pinned = _pin(con, ref, meta, body)
    variant = pinned['full'] or pinned['text_only']
    token = secrets.token_urlsafe(24)
    con.execute('insert into publish_reviews values(?,?,?,?)', (token, ref, json.dumps(pinned, sort_keys=True), time.time()))
    cap = capability(con)
    return {'review_token': token, 'ref': ref, 'revision': pinned['revision'], 'content_hash': pinned['content_hash'],
            'title': pinned['title'], 'html_sha256': (pinned['full'] or {}).get('html_sha256'),
            'text_only_html_sha256': (pinned['text_only'] or {}).get('html_sha256'),
            'image_asset_hashes': pinned['image_asset_hashes'], 'citation_hash': variant['citation_hash'],
            'citations': variant['citations'], 'images': pinned['images'], 'image_status': pinned['image_status'],
            'text_only_available': pinned['text_only'] is not None,
            'account': None, 'account_note': 'Google account is the one signed in for the Drive connector (not reported by the connector).',
            'destination': DESTINATION, 'capability': cap, 'limitations': LIMITATIONS,
            'expires_in': REVIEW_SECONDS}


def _load_review(con, token):
    row = con.execute('select * from publish_reviews where token=?', (token,)).fetchone()
    if not row:
        raise KeyError('Review not found')
    if time.time() - row['created_at'] > REVIEW_SECONDS:
        raise Stale('Review expired; review again')
    return json.loads(row['review_json'])


def _job(row):
    if not row:
        return None
    out = {key: row[key] for key in ('idempotency_key', 'ref', 'revision', 'marker', 'state', 'doc_id', 'url',
                                      'html_sha256', 'created_at', 'dispatched_at', 'published_at')}
    out.update(images_included=bool(row['images_included']), text_only=bool(row['text_only']),
               detail=json.loads(row['detail_json']), title=json.loads(row['review_json'])['title'])
    return out


def job(con, key):
    row = con.execute('select * from publish_jobs where idempotency_key=?', (key,)).fetchone()
    if not row:
        raise KeyError('Publish job not found')
    return _job(row)


def receipts(con, ref):
    return [_job(r) for r in con.execute('select * from publish_jobs where ref=? order by created_at desc limit 50', (ref,))]


def reserve(con, token, key, allow_text_only):
    """Transactional: validate review+freshness, reserve or reuse the journal row. Returns (job, payload|None)."""
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,100}', key):
        raise ValueError('Invalid idempotency key')
    pinned = _load_review(con, token)
    if pinned['image_status'] == 'blocked' and not allow_text_only:
        raise Blocked('This document contains images and image publishing is not verified. '
                      'Confirm a text-only publish (images omitted) to continue.')
    text_only = bool(allow_text_only and pinned['text_only'] is not None)
    variant = pinned['text_only'] if (text_only or pinned['full'] is None) else pinned['full']
    images_included = pinned['images'] > 0 and not text_only
    fingerprint = sha(json.dumps({'ref': pinned['ref'], 'revision': pinned['revision'], 'content_hash': pinned['content_hash'],
                                  'title': pinned['title'], 'html_sha256': variant['html_sha256'],
                                  'assets': pinned['image_asset_hashes'], 'citations': variant['citation_hash'],
                                  'text_only': text_only}, sort_keys=True))
    row = con.execute('select * from publish_jobs where idempotency_key=?', (key,)).fetchone()
    if row:
        if row['fingerprint'] != fingerprint:
            raise chat.Conflict('Idempotency key reused for a different publish')
        if row['state'] != 'not_dispatched':
            return _job(row), None
    meta, body = snapshot(con, pinned['ref'])
    if (meta['revision'], meta['content_hash'], meta['title']) != (pinned['revision'], pinned['content_hash'], pinned['title']):
        raise Stale('Page changed since review; review again')
    marker = row['marker'] if row else 'mnpub-' + secrets.token_hex(8)
    doc, info = render(con, pinned['ref'], body, meta['title'], images=images_included)
    if sha(doc) != variant['html_sha256']:
        raise Stale('Rendered content differs from the review; review again')
    final, _ = render(con, pinned['ref'], body, meta['title'], images=images_included, marker=marker)
    now = time.time()
    if row:
        con.execute("update publish_jobs set state='preparing', updated_at=? where idempotency_key=? and state='not_dispatched'", (now, key))
    else:
        con.execute('insert into publish_jobs(idempotency_key,fingerprint,ref,revision,review_json,marker,state,'
                    'images_included,text_only,html_sha256,detail_json,created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (key, fingerprint, pinned['ref'], pinned['revision'], json.dumps(pinned, sort_keys=True), marker,
                     'preparing', int(images_included), int(text_only), sha(final),
                     json.dumps({'images_omitted': info['images_omitted']}), now, now))
    return job(con, key), {'name': meta['title'], 'content': final}


def create_args(name, content):
    """The ONLY argument set ever sent. No parentId, no sharing, no external destination."""
    return {'name': name, 'content': content, 'mimeType': DOC_MIME, 'sourceMimeType': SOURCE_MIME}


def parse_created(result):
    """Extract (doc_id, url) only with confidence; otherwise (None, reason)."""
    texts = [c.get('text', '') for c in (result.get('content') or []) if isinstance(c, dict) and c.get('type') == 'text']
    text = nova.unwrap(''.join(texts))
    data = result.get('structuredContent') if isinstance(result.get('structuredContent'), dict) else None
    if data is None:
        try:
            data = json.loads(text[text.find('{'):text.rfind('}') + 1])
        except ValueError:
            data = None
    urls = set(DOC_URL.findall(text + ' ' + json.dumps(data or {})))
    ids = set()
    if isinstance(data, dict):
        file = data.get('file') if isinstance(data.get('file'), dict) else data
        for field in ('id', 'fileId', 'documentId'):
            if isinstance(file.get(field), str) and DOC_ID.fullmatch(file[field]):
                ids.add(file[field])
        mime = file.get('mimeType')
        if mime is not None and mime != DOC_MIME:
            return None, None, f'Created file type is {str(mime)[:80]}, not a Google Doc (conversion unconfirmed)'
    candidates = urls | ids
    if len(candidates) != 1:
        return None, None, 'Connector response did not identify exactly one created document'
    doc_id = candidates.pop()
    return doc_id, f'https://docs.google.com/document/d/{doc_id}/edit', None


def _finish(key, state, **fields):
    with db.connect() as con:
        con.execute('begin immediate')
        sets = ', '.join(f'{name}=?' for name in fields)
        con.execute(f"update publish_jobs set state=?, updated_at=?{', ' + sets if sets else ''} "
                    "where idempotency_key=? and state='dispatching'",
                    (state, time.time(), *fields.values(), key))
        return job(con, key)


def confirm(token, key, allow_text_only=False, factory=None):
    """Foreground publish. One remote create at most per idempotency key; never retried."""
    with db.connect() as con:
        con.execute('begin immediate')
        current, payload = reserve(con, token, key, allow_text_only)
    if payload is None:
        return current
    try:
        session = open_session(factory)
        check_tool(session)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Unavailable) else 'Connector unavailable: ' + type(exc).__name__
        with db.connect() as con:
            con.execute("update publish_jobs set state='not_dispatched', updated_at=?, detail_json=? "
                        "where idempotency_key=? and state='preparing'",
                        (time.time(), json.dumps({'reason': reason, 'status': getattr(exc, 'status', 'unavailable')}), key))
            return job(con, key)
    with db.connect() as con:  # durable BEFORE the remote write
        con.execute('begin immediate')
        moved = con.execute("update publish_jobs set state='dispatching', dispatched_at=?, updated_at=? "
                            "where idempotency_key=? and state='preparing'", (time.time(), time.time(), key)).rowcount
    if not moved:
        with db.connect() as con:
            return job(con, key)
    try:
        result = session.rpc('tools/call', {'name': TOOL, 'arguments': create_args(**payload)}, timeout=CALL_TIMEOUT)
    except RuntimeError as exc:  # JSON-RPC error object: the provider rejected the call
        return _finish(key, 'failed', detail_json=json.dumps({'reason': 'Connector rejected the create: ' + str(exc)[:300]}))
    except Exception as exc:  # timeout / disconnect: outcome unknown
        return _finish(key, 'unknown', detail_json=json.dumps({'reason': 'No confirmed response (' + type(exc).__name__
                                                                         + '); the Doc may exist. Not retried.'}))
    doc_id, url, why = parse_created(result if isinstance(result, dict) else {})
    if result.get('isError') if isinstance(result, dict) else False:
        if doc_id:  # partial: created but the tool reported an error afterwards
            return _finish(key, 'partial', doc_id=doc_id, url=url, published_at=time.time(),
                           detail_json=json.dumps({'reason': 'Doc created but the connector reported an error'}))
        return _finish(key, 'failed', detail_json=json.dumps({'reason': 'Connector reported an error; no document identified'}))
    if not doc_id:
        return _finish(key, 'unknown', detail_json=json.dumps({'reason': why + '. Not retried; reconcile with the marker.'}))
    return _finish(key, 'published', doc_id=doc_id, url=url, published_at=time.time())


# ---------------------------------------------------------------- reconciliation

def reconcile_url(con, key, url):
    """User-supplied URL for an unknown job. Only valid docs.google.com document URLs."""
    match = DOC_URL.fullmatch(url or '') if isinstance(url, str) else None
    if not match:
        raise ValueError('Provide a https://docs.google.com/document/d/... URL')
    row = job(con, key)
    if row['state'] != 'unknown':
        raise chat.Conflict('Only unknown publishes can be reconciled')
    doc_id = match.group(1)
    con.execute("update publish_jobs set state='reconciled', doc_id=?, url=?, updated_at=?, detail_json=? "
                "where idempotency_key=? and state='unknown'",
                (doc_id, f'https://docs.google.com/document/d/{doc_id}/edit', time.time(),
                 json.dumps({'reconciled_by': 'user', 'note': 'URL supplied by the user; not verified by the app'}), key))
    return job(con, key)


def find_by_marker(key, factory=None):
    """Read-only search for the unique app-owned marker; reconciles only on exactly one Google Doc hit."""
    with db.connect() as con:
        row = job(con, key)
    if row['state'] != 'unknown':
        return row
    session = open_session(factory)
    tool = 'search_file_contents'
    if tool not in session.tools() or not session.read_only(tool):
        raise Unavailable('unsupported', 'Connector has no read-only content search')
    found = session.call_json(tool, {'terms': [row['marker']], 'mimeType': DOC_MIME, 'maxResults': 5})
    files = found.get('files') if isinstance(found.get('files'), list) else []
    ids = {f.get('id') for f in files if isinstance(f, dict) and isinstance(f.get('id'), str) and DOC_ID.fullmatch(f['id'])
           and f.get('mimeType', DOC_MIME) == DOC_MIME}
    if len(ids) != 1:
        return {**row, 'search': f'{len(ids)} matching documents; left unknown'}
    doc_id = ids.pop()
    with db.connect() as con:
        con.execute('begin immediate')
        con.execute("update publish_jobs set state='reconciled', doc_id=?, url=?, updated_at=?, detail_json=? "
                    "where idempotency_key=? and state='unknown'",
                    (doc_id, f'https://docs.google.com/document/d/{doc_id}/edit', time.time(),
                     json.dumps({'reconciled_by': 'marker', 'marker': row['marker']}), key))
        return job(con, key)


# ---------------------------------------------------------------- image route verification

def record_image_verification(con, doc_id, result, _verifier=None):
    if _verifier is not _VERIFIER:
        raise PermissionError('Image verification can only be recorded by the explicit verification job')
    con.execute('insert into publish_image_verification(doc_id,verified,result_json,created_at) values(?,?,?,?)',
                (doc_id, int(bool(result.get('verified'))), json.dumps(result, sort_keys=True), time.time()))


def verification(con):
    row = con.execute('select * from publish_image_verification order by id desc limit 1').fetchone()
    return None if not row else {'doc_id': row['doc_id'], 'verified': bool(row['verified']),
                                 'result': json.loads(row['result_json']), 'created_at': row['created_at']}


def test_png():
    raw = b''.join(b'\x00' + b'\xff\x00\x00' * 2 for _ in range(2))
    chunk = lambda kind, data: struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def verify_image_route(confirm=False, factory=None):
    """Explicit CLI job: create a synthetic, non-private 2x2 PNG test Doc, then read it back read-only.

    Creates a real Google Doc in the signed-in Drive. Refuses unless confirm=True.
    """
    if confirm is not True:
        raise PermissionError('verify_image_route creates a test Google Doc; pass confirm=True explicitly')
    session = open_session(factory)
    check_tool(session)
    marker = 'mnpub-verify-' + secrets.token_hex(6)
    content = ('<!DOCTYPE html><html><body><p>Meeting Notes image route test ' + marker + '</p><p><img alt="test" src="data:image/png;base64,'
               + base64.b64encode(test_png()).decode() + '"></p></body></html>')
    result = session.rpc('tools/call', {'name': TOOL, 'arguments': create_args('Meeting Notes image test ' + marker, content)},
                         timeout=CALL_TIMEOUT)
    doc_id, _, why = parse_created(result if isinstance(result, dict) else {})
    outcome = {'verified': False, 'marker': marker}
    if not doc_id:
        outcome['reason'] = why
    elif 'get_doc_content' not in session.tools() or not session.read_only('get_doc_content'):
        outcome['reason'] = 'No read-only get_doc_content tool to confirm the image'
    else:
        text = session.call('get_doc_content', {'documentId': doc_id})
        outcome['verified'] = bool(re.search(r'inlineObject', text))
        outcome['reason'] = 'Inline image found in the created Doc' if outcome['verified'] else 'No inline image in the created Doc'
    with db.connect() as con:
        con.execute('begin immediate')
        record_image_verification(con, doc_id, outcome, _verifier=_VERIFIER)
    return {'doc_id': doc_id, **outcome}
