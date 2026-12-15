"""Unified search over meetings, transcripts, notes, Documents, resources and linked docs.

Keyword indexing is local and always complete: ``sync()`` rebuilds any unit whose
source fingerprint changed. Semantic vectors are an optional ranking signal: chunks
without a vector stay queued (keyed by text hash) and are embedded only through an
already-open Snowflake session, so nights/weekends signed out just defer the work.
Linked Google Docs are read-only via the existing Drive connector; no sign-in is
ever started here.
"""
import contextlib
import hashlib
import json
import logging
import math
import re
import threading
import time
from urllib.parse import urlsplit

import numpy as np

from . import db, integrations

log = logging.getLogger(__name__)

EMBED_MODEL = 'snowflake-arctic-embed-l-v2.0'
CHUNK_CHARS = 1200
SEGMENT_WINDOW = 60.0
EMBED_BATCH = 32
LINKED_REFRESH = 24 * 3600
LINKED_RETRY = 3600
SEM_FLOOR, SEM_SPAN = 0.30, 0.25   # arctic-l cosine: unrelated ~0.32, related ~0.4+
SEM_ONLY_MIN = 0.40                # a unit with no keyword hit needs at least this cosine
SEM_ONLY_BAND = 0.06               # ...and must be close to the best semantic match
ARCHIVED_FACTOR = 0.15             # items in archived workstreams stay findable but rank much lower
WEIGHTS = {'title_phrase': 3.0, 'title_terms': 1.0, 'bm25': 1.5, 'coverage': 1.0,
           'frequency': 0.5, 'semantic': 2.0}

_lock = threading.RLock()
_last_sync = 0.0
_space = EMBED_MODEL   # embeddings vector space of the chunks written by the current sync


def _embed_space():
    from . import llm
    try:
        return llm.embed_model_id() or EMBED_MODEL
    except Exception:  # noqa: BLE001 - a misconfigured provider must not break keyword search
        return EMBED_MODEL


def _fingerprint(fp):
    # Units are rewritten (and so re-embedded) when the embeddings model changes.
    return fp if _space == EMBED_MODEL else f"{fp}|{_space}"


def _semantic_ready():
    from . import llm
    try:
        return llm.embed_ready()
    except Exception:  # noqa: BLE001
        return False
_migrated = False
_vectors = {'key': None, 'ids': None, 'units': None, 'matrix': None}
_query_vecs = {}
_stop = threading.Event()

DRIVE_URL = re.compile(r'https://(?:docs\.google\.com/(?:document|presentation|spreadsheets)/d|drive\.google\.com/file/d)/[A-Za-z0-9_-]{10,200}[^\s"\'<>)\]]*')


def migrate(con):
    con.execute('''create table if not exists si_units (
        id text primary key, scope text not null, title text not null, url text not null,
        ts real, fingerprint text not null, updated_at real not null)''')
    con.execute('''create table if not exists si_chunks (
        id integer primary key autoincrement, unit text not null, kind text not null,
        anchor text not null default '', text text not null, hash text not null)''')
    con.execute('create index if not exists si_chunks_unit on si_chunks(unit)')
    con.execute('create index if not exists si_chunks_hash on si_chunks(hash)')
    con.execute('''create virtual table if not exists si_fts using fts5(
        chunk unindexed, title, text, tokenize='porter unicode61')''')
    con.execute('create table if not exists si_vectors (hash text primary key, vec blob not null, created_at real not null)')
    con.execute('''create table if not exists linked_docs (
        identity text primary key, url text not null, title text not null default '',
        text text not null default '', hash text not null default '', status text not null default 'pending',
        fetched_at real, attempted_at real)''')


@contextlib.contextmanager
def _connect():
    global _migrated
    with db.connect() as con:
        if not _migrated:
            migrate(con)
            con.commit()
            _migrated = True
        yield con


def _hash(*parts):
    return hashlib.sha1('\x1f'.join(str(p) for p in parts).encode()).hexdigest()


def _chunks(text, kind, anchor=''):
    """Paragraph-aware ~CHUNK_CHARS pieces."""
    out, buf = [], ''
    for para in re.split(r'\n\s*\n|\n', text or ''):
        para = para.strip()
        if not para:
            continue
        while len(para) > CHUNK_CHARS:
            out.append(para[:CHUNK_CHARS])
            para = para[CHUNK_CHARS:]
        if buf and len(buf) + len(para) > CHUNK_CHARS:
            out.append(buf)
            buf = ''
        buf = (buf + '\n' + para).strip()
    if buf:
        out.append(buf)
    return [(kind, anchor, piece) for piece in out]


# ---------------------------------------------------------------- sources

def _meeting_units(con):
    rows = con.execute('''select m.id, m.title, m.status, coalesce(m.rec_started_at, m.start_ts) ts,
            (select count(*) || ':' || coalesce(max(idx),-1) || ':' || coalesce(sum(length(text)),0)
               from segments s where s.meeting_id=m.id) segs,
            (select group_concat(source || revision || coalesce(updated_at, created_at)) from summaries
               where meeting_id=m.id) sums,
            (select revision || ':' || updated_at from meeting_documents where meeting_id=m.id) doc,
            (select count(*) || ':' || coalesce(max(coalesce(updated_at, created_at)),0) from notes
               where meeting_id=m.id) notes
        from meetings m where m.status != 'deleted' ''').fetchall()
    for r in rows:
        fp = _hash(r['title'], r['segs'], r['sums'], r['doc'], r['notes'])
        yield 'meeting:' + r['id'], 'meeting', r['title'], '#/m/' + r['id'], r['ts'], fp, \
            (lambda mid=r['id']: _meeting_chunks(con, mid))


def _meeting_chunks(con, mid):
    from . import richdoc
    out = []
    doc = con.execute('select body_json from meeting_documents where meeting_id=?', (mid,)).fetchone()
    if doc:
        body = json.loads(doc['body_json'])
        buf, anchor = '', ''
        for node in body.get('content', []):
            text = richdoc.to_markdown({'type': 'doc', 'content': [node]}, plain=True).strip()
            if not text:
                continue
            if buf and len(buf) + len(text) > CHUNK_CHARS:
                out.append(('notes', anchor, buf))
                buf = ''
            if not buf:
                anchor = (node.get('attrs') or {}).get('blockId', '') or ''
            buf = (buf + '\n' + text).strip()
        if buf:
            out.append(('notes', anchor, buf))
    else:
        from .summary_clean import clean_summary
        for s in con.execute('select markdown from summaries where meeting_id=?', (mid,)):
            out += _chunks(clean_summary(s['markdown']), 'notes')
    for n in con.execute('select text from notes where meeting_id=?', (mid,)):
        out += _chunks(n['text'], 'notes')
    # One transcript source is enough; prefer local, then live, then imports.
    sources = [r['source'] for r in con.execute('select distinct source from segments where meeting_id=?', (mid,))]
    pick = next((s for s in ('local', 'live', 'zoom', 'meet') if s in sources), sources[0] if sources else None)
    if pick:
        start, buf = None, []
        for s in con.execute('select start_s, speaker, text from segments where meeting_id=? and source=? order by idx',
                             (mid, pick)):
            st = s['start_s'] or 0.0
            if start is None:
                start = st
            line = ((s['speaker'] or '') + ': ' if s['speaker'] else '') + (s['text'] or '')
            if buf and (st - start > SEGMENT_WINDOW or sum(map(len, buf)) > CHUNK_CHARS):
                out.append(('transcript', '%.1f' % start, '\n'.join(buf)))
                start, buf = st, []
            buf.append(line)
        if buf:
            out.append(('transcript', '%.1f' % start, '\n'.join(buf)))
    return out


def _page_units(con):
    from . import richdoc
    for r in con.execute('select id, title, body_json, revision, updated_at, deliverable from note_pages').fetchall():
        def chunks(row=r):
            text = richdoc.to_markdown(json.loads(row['body_json']), plain=True)
            return _chunks(text, 'document' if row['deliverable'] else 'page')
        yield 'page:' + r['id'], 'document' if r['deliverable'] else 'page', r['title'], \
            '#/ref/page:' + r['id'], r['updated_at'], _hash(r['title'], r['revision'], r['updated_at']), chunks


def _resource_units(con):
    for r in con.execute('select id, title, kind, url, description, revision, updated_at from local_resources where archived=0').fetchall():
        def chunks(row=r):
            return _chunks('\n'.join(x for x in (row['description'], row['url']) if x), 'resource')
        yield 'resource:' + r['id'], 'resource', r['title'], '#/ref/resource:' + r['id'], r['updated_at'], \
            _hash(r['title'], r['revision'], r['description'], r['url']), chunks


def _linked_units(con):
    for r in con.execute("select identity, url, title, text, hash, fetched_at from linked_docs where status='ok'").fetchall():
        yield 'linked:' + r['identity'], 'linked', r['title'] or r['url'], r['url'], r['fetched_at'], \
            _hash(r['title'], r['hash']), (lambda row=r: _chunks(row['text'], 'linked'))


def _coco_units(con):
    from . import coco_chats, resolve
    for s in coco_chats.sessions():
        def chunks(item=s):
            text, urls = coco_chats.transcript(item['path'])
            for cid, name in coco_chats.channels(item['path']):
                resolve.remember_channel(con, cid, name)
            out = _chunks(text, 'chat')
            if urls:
                out += _chunks('Links from this chat:\n' + '\n'.join(urls), 'links')
            return out
        yield 'coco:' + s['id'], 'coco', s['title'], '', s['ts'], _hash('coco-v4', s['fingerprint']), chunks


def sync(force=False, max_age=15.0):
    """Bring the keyword index up to date. Cheap when nothing changed."""
    global _last_sync, _space
    with _lock:
        _space = _embed_space()
        if not force and time.time() - _last_sync < max_age:
            return 0
        changed = 0
        with _connect() as con:
            known = {r['id']: r['fingerprint'] for r in con.execute('select id, fingerprint from si_units')}
            seen = set()
            for gen in (_meeting_units, _page_units, _resource_units, _linked_units, _coco_units):
                for uid, scope, title, url, ts, fp, chunks in list(gen(con)):
                    seen.add(uid)
                    if known.get(uid) == _fingerprint(fp):
                        continue
                    _write_unit(con, uid, scope, title, url, ts, _fingerprint(fp), chunks())
                    changed += 1
            for uid in set(known) - seen:
                _drop_unit(con, uid)
                changed += 1
            con.commit()
        _last_sync = time.time()
        return changed


def _drop_unit(con, uid):
    con.execute('delete from si_fts where chunk in (select id from si_chunks where unit=?)', (uid,))
    con.execute('delete from si_chunks where unit=?', (uid,))
    con.execute('delete from si_units where id=?', (uid,))


def _write_unit(con, uid, scope, title, url, ts, fp, chunks):
    _drop_unit(con, uid)
    con.execute('insert into si_units(id,scope,title,url,ts,fingerprint,updated_at) values(?,?,?,?,?,?,?)',
                (uid, scope, title or '', url, ts, fp, time.time()))
    if not chunks:
        chunks = [('title', '', '')]
    for kind, anchor, text in chunks:
        cid = con.execute('insert into si_chunks(unit,kind,anchor,text,hash) values(?,?,?,?,?)',
                          (uid, kind, anchor or '', text, _hash(_space, title, text))).lastrowid
        con.execute('insert into si_fts(chunk,title,text) values(?,?,?)', (cid, title or '', text))


# ---------------------------------------------------------------- linked Google Docs

def linked_candidates(con):
    """Drive URLs from resources and from links inside Documents and meeting notes."""
    found = {}
    for r in con.execute('select title, url from local_resources where archived=0 and private_access_required=0'):
        found.setdefault(r['url'], r['title'])
    for r in con.execute("select title, slides_url from note_pages where slides_url is not null"):
        found.setdefault(r['slides_url'], r['title'])
    for table in ('note_pages', 'meeting_documents'):
        for r in con.execute(f'select body_json from {table}'):
            for url in DRIVE_URL.findall(r['body_json'] or ''):
                found.setdefault(url, '')
    out = {}
    for url, title in found.items():
        parts = urlsplit(url)
        clean = 'https://' + parts.hostname + parts.path if parts.hostname else url
        try:
            from . import task_sources
            source = task_sources.identity({'requested_ref': 'resource:x', 'metadata': {'url': clean}})
        except ValueError:
            continue
        out.setdefault(source['identity'], (source, url, title))
    return out


def refresh_linked(reader_factory=None, now=None):
    """Fetch due linked docs read-only. Returns number fetched; never starts sign-in."""
    from . import nova, task_sources
    now = now or time.time()
    if reader_factory is None:
        if not integrations.connected('drive'):
            return 0
        reader_factory = lambda: task_sources.Reader(seconds=240, pages=250)
    with _connect() as con:
        candidates = linked_candidates(con)
        state = {r['identity']: r for r in con.execute('select * from linked_docs')}
        for ident, (source, url, title) in candidates.items():
            if ident not in state:
                con.execute('insert into linked_docs(identity,url,title) values(?,?,?)', (ident, url, title or ''))
        for ident in set(state) - set(candidates):
            con.execute('delete from linked_docs where identity=?', (ident,))
        con.commit()
        due = [(ident, *candidates[ident]) for ident in candidates
               if (r := state.get(ident)) is None or
               (r['status'] == 'ok' and now - (r['fetched_at'] or 0) > LINKED_REFRESH) or
               (r['status'] != 'ok' and now - (r['attempted_at'] or 0) > LINKED_RETRY)]
    fetched = 0
    for ident, source, url, title in due:
        if _stop.is_set():
            break
        status, text = 'ok', ''
        try:
            reader = reader_factory()
            inventory, _ = task_sources.sections(reader, source)
            texts = []
            for section in inventory:
                value = task_sources.read_section(reader, source, section)
                if section.get('title') and len(inventory) > 1:
                    texts.append(section['title'])
                texts.append(value['text'])
            text = '\n'.join(texts)
            fetched += 1
        except nova.LoginRequired:
            return fetched
        except task_sources.BudgetExceeded:
            status = 'budget_limited'
        except PermissionError:
            status = 'denied'
        except Exception as exc:  # noqa: BLE001 - provider diagnostics may contain private data
            status = 'unavailable:' + type(exc).__name__
        with _connect() as con:
            if status == 'ok':
                con.execute('''update linked_docs set status='ok', text=?, hash=?, title=coalesce(nullif(?, ''), title),
                               fetched_at=?, attempted_at=? where identity=?''',
                            (text[:2_000_000], _hash(text), title or '', now, now, ident))
            else:
                con.execute('update linked_docs set status=?, attempted_at=? where identity=?', (status, now, ident))
            con.commit()
    if fetched:
        sync(force=True)
    return fetched


# ---------------------------------------------------------------- embeddings

def _parse_vec(value):
    if isinstance(value, str):
        value = json.loads(value)
    vec = np.asarray(value, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm else vec


def embed_texts(texts, *, timeout=60, slot_wait=5):
    """Embeddings from the configured provider; raises SessionRequired/QueryBusy when unavailable."""
    from . import llm
    return [_parse_vec(v) for v in llm.embed_texts(texts, timeout=timeout, slot_wait=slot_wait)]


def snowflake_embed(texts, model=EMBED_MODEL, *, timeout=60, slot_wait=5):
    """Existing Snowflake session only; raises snow.SessionRequired/QueryBusy otherwise."""
    from . import config, snow
    import snowflake.connector
    cfg = config.load()
    with snow._lock:
        conn = snow._conns.get(cfg['snowflake_role'])
    if conn is None or conn.is_closed():
        raise snow.SessionRequired('Sign in to Snowflake to enable semantic search.')
    values = ', '.join(['(?, ?)'] * len(texts))
    params = [p for i, t in enumerate(texts) for p in (i, t[:6000])]
    sql = (f'select column1, AI_EMBED(?, column2) from values {values} order by column1')
    try:
        rows = snow._query_existing(conn, sql, [model, *params], timeout=timeout, slot_wait=slot_wait)
    except snowflake.connector.Error as exc:
        if str(getattr(exc, 'sqlstate', '')).startswith(('08', '28')) or getattr(exc, 'errno', None) in (390110, 390111, 390112, 390114):
            with snow._lock:
                snow._conns.pop(cfg['snowflake_role'], None)
            raise snow.SessionRequired('Sign in to Snowflake to enable semantic search.') from exc
        raise
    return [r[1] for r in rows]


def pending_count():
    with _connect() as con:
        return con.execute('''select count(distinct c.hash) from si_chunks c left join si_vectors v on v.hash=c.hash
                              where v.hash is null and c.text != '' ''').fetchone()[0]


def embed_pending(limit=400, embed=None):
    """Drain part of the queue. Returns count embedded; stops quietly without a session."""
    embed = embed or embed_texts
    with _connect() as con:
        rows = con.execute('''select c.hash, max(u.title) title, max(c.text) text from si_chunks c
                              join si_units u on u.id=c.unit left join si_vectors v on v.hash=c.hash
                              where v.hash is null and c.text != '' group by c.hash limit ?''', (limit,)).fetchall()
    done = 0
    for i in range(0, len(rows), EMBED_BATCH):
        batch = rows[i:i + EMBED_BATCH]
        vecs = embed([(r['title'] + '\n' + r['text']) for r in batch])
        with _connect() as con:
            con.executemany('insert or replace into si_vectors(hash,vec,created_at) values(?,?,?)',
                            [(r['hash'], v.astype(np.float32).tobytes(), time.time()) for r, v in zip(batch, vecs)])
            con.commit()
        done += len(batch)
        if _stop.is_set():
            break
    return done


def _vector_matrix(con):
    key = con.execute('select count(*), coalesce(max(rowid),0) from si_vectors').fetchone()
    key = (tuple(key), con.execute('select coalesce(max(id),0), count(*) from si_chunks').fetchone()[:])
    if _vectors['key'] != key:
        rows = con.execute('''select c.id, c.unit, v.vec from si_chunks c join si_vectors v on v.hash=c.hash''').fetchall()
        if rows:
            _vectors.update(ids=[r['id'] for r in rows], units=[r['unit'] for r in rows],
                            matrix=np.vstack([np.frombuffer(r['vec'], dtype=np.float32) for r in rows]))
        else:
            _vectors.update(ids=[], units=[], matrix=None)
        _vectors['key'] = key
    return _vectors


def _query_vector(q, embed=None):
    if q in _query_vecs:
        return _query_vecs[q]
    if embed is None:
        if not _semantic_ready():
            return None
        embed = lambda texts: embed_texts(texts, timeout=10, slot_wait=1)
    try:
        vec = embed([q])[0]
    except Exception:  # noqa: BLE001 - semantic is optional; keyword results still return
        return None
    if len(_query_vecs) > 200:
        _query_vecs.clear()
    _query_vecs[q] = vec
    return vec


# ---------------------------------------------------------------- ranking

def _terms(q):
    return [t for t in re.findall(r'\w+', q.lower()) if t]


def _count(haystack, needle):
    return len(re.findall(r'(?<!\w)' + re.escape(needle), haystack)) if needle else 0


def _snippet(text, terms, width=220):
    low = text.lower()
    pos = min([p for p in (low.find(t) for t in terms) if p >= 0], default=0)
    start = max(0, pos - width // 3)
    piece = text[start:start + width].replace('[', '(').replace(']', ')')
    for t in sorted(set(terms), key=len, reverse=True):
        piece = re.sub(r'(?i)(?<![\w\[])(' + re.escape(t) + r'\w*)', r'[\1]', piece, count=3)
    return ('… ' if start else '') + piece.strip() + (' …' if start + width < len(text) else '')


def query(q, limit=30, embed=None):
    """Rank units: title phrase/terms, bm25, term coverage, frequency, semantic cosine."""
    q = (q or '').strip()
    terms = _terms(q)
    if not terms:
        return {'results': [], 'semantic': 'unavailable', 'pending': 0}
    sync()
    phrase = ' '.join(terms)
    fts_q = ' OR '.join('"' + t.replace('"', '') + '"' for t in terms)
    with _connect() as con:
        hits = con.execute('''select c.id, c.unit, c.kind, c.anchor, c.text, bm25(si_fts, 0, 4.0, 1.0) score
                              from si_fts f join si_chunks c on c.id = f.chunk
                              where si_fts match ? order by score limit 400''', (fts_q,)).fetchall()
        units = {}
        best_bm25 = min((h['score'] for h in hits), default=-1.0) or -1.0
        for h in hits:
            u = units.setdefault(h['unit'], {'chunks': [], 'bm25': 0.0})
            u['chunks'].append(h)
            u['bm25'] = max(u['bm25'], h['score'] / best_bm25 if best_bm25 < 0 else 0.0)
        qvec = _query_vector(q, embed)
        sem = {}
        semantic_state = 'off' if qvec is None else 'on'
        if qvec is not None:
            vm = _vector_matrix(con)
            if vm['matrix'] is not None:
                cos = vm['matrix'] @ qvec
                for idx in np.argsort(-cos)[:200]:
                    unit, value = vm['units'][idx], float(cos[idx])
                    if value > sem.get(unit, (-1, None))[0]:
                        sem[unit] = (value, vm['ids'][idx])
        top = max((c for c, _ in sem.values()), default=0.0)
        candidates = set(units) | {u for u, (c, _) in sem.items()
                                   if c >= max(SEM_ONLY_MIN, top - SEM_ONLY_BAND)}
        if not candidates:
            return {'results': [], 'semantic': semantic_state, 'pending': pending_count()}
        marks = ','.join('?' * len(candidates))
        meta = {r['id']: r for r in con.execute(f'select * from si_units where id in ({marks})', list(candidates))}
        sem_chunks = {r['id']: r for r in con.execute(
            f"select id, kind, anchor, text from si_chunks where id in ({','.join('?' * len(sem))})",
            [cid for _, cid in sem.values()])} if sem else {}
        from . import workspace
        hidden = workspace.archived_ids(con)
        archived = set()
        if hidden:
            for table, prefix in (('meetings', 'meeting:'), ('note_pages', 'page:')):
                ids = [u[len(prefix):] for u in candidates if u.startswith(prefix)]
                if ids:
                    archived |= {prefix + r[0] for r in con.execute(
                        f"select id, workstream_id from {table} where id in ({','.join('?' * len(ids))})", ids)
                        if r[1] in hidden}
    results = []
    for uid in candidates:
        m = meta.get(uid)
        if not m:
            continue
        u = units.get(uid, {'chunks': [], 'bm25': 0.0})
        title = (m['title'] or '').lower()
        body = '\n'.join(c['text'].lower() for c in u['chunks'])
        title_words = set(re.findall(r'\w+', title))
        signals = {
            'title_phrase': 1.0 if phrase in ' '.join(re.findall(r'\w+', title)) else 0.0,
            'title_terms': sum(1 for t in terms if any(w.startswith(t) for w in title_words)) / len(terms),
            'bm25': u['bm25'],
            'coverage': sum(1 for t in terms if t in body or t in title) / len(terms),
            'frequency': min(1.0, math.log1p((_count(body, phrase) if len(terms) > 1 else 0) * 2
                                             + sum(_count(body, t) for t in terms) * 0.5) / math.log(50)),
            'semantic': 0.0,
        }
        cos, sem_cid = sem.get(uid, (None, None))
        if cos is not None:
            signals['semantic'] = max(0.0, min(1.0, (cos - SEM_FLOOR) / SEM_SPAN))
        score = sum(WEIGHTS[k] * v for k, v in signals.items()) * (ARCHIVED_FACTOR if uid in archived else 1.0)
        if u['chunks']:
            best = max(u['chunks'], key=lambda c: (sum(_count(c['text'].lower(), t) for t in terms), -c['score']))
        else:
            best = sem_chunks.get(sem_cid)
        snippet_text = best['text'] if best else ''
        url = m['url']
        if best and m['scope'] == 'meeting' and best['anchor']:
            url += ('?block=' + best['anchor']) if best['kind'] == 'notes' else ('?t=' + best['anchor'])
        results.append({
            'id': uid, 'scope': m['scope'], 'title': m['title'], 'url': url,
            'external': m['scope'] == 'linked', 'ts': m['ts'], 'kind': best['kind'] if best else m['scope'],
            'anchor': best['anchor'] if best else '', 'snippet': _snippet(snippet_text, terms) if snippet_text else '',
            'score': round(score, 3),
            'archived': uid in archived,
            'reasons': [k for k, v in signals.items() if v >= 0.5 or (k == 'semantic' and v > 0.2)],
        })
    results.sort(key=lambda r: (-r['score'], -(r['ts'] or 0)))
    return {'results': results[:limit], 'semantic': semantic_state, 'pending': pending_count()}


def evidence(q, units=6, per_unit=3, max_chars=9000, embed=None):
    """Top search hits as full chunk text (not 220-char snippets) for an agent prompt.

    Starts with one compact, deduplicated link list across all hits (deployed apps, repos and
    docs first), since URLs often appear only in CoCo tool output and are the usual ask; then
    each unit's best-matching chunks.
    """
    hits = query(q, limit=units, embed=embed)['results']
    terms = _terms(q)
    out, used, links = [], 0, []
    with _connect() as con:
        for h in hits:
            rows = con.execute('select kind, text from si_chunks where unit=?', (h['id'],)).fetchall()
            for r in rows:
                if r['kind'] == 'links':
                    links += [(h['title'], u.strip(), h['ts'] or 0) for u in r['text'].splitlines() if u.strip().startswith('http')]
            ranked = sorted((r for r in rows if r['kind'] != 'links'),
                            key=lambda r: -sum(_count(r['text'].lower(), t) for t in terms))[:per_unit]
            body = '\n...\n'.join(r['text'] for r in ranked)
            label = {'coco': 'CoCo chat', 'meeting': 'Meeting', 'linked': 'Linked doc'}.get(h['scope'], h['scope'].title())
            when = time.strftime('%Y-%m-%d', time.localtime(h['ts'])) if h['ts'] else ''
            out.append(f"[{label}] {h['title']} ({when})\n{body}")
    seen, listed = set(), []
    # Newest source first within each kind, so 'latest/updated' questions see the current link first.
    for title, url, ts in sorted(links, key=lambda item: (-_link_rank(item[1]), -item[2])):
        if url not in seen and len(listed) < 40:
            seen.add(url)
            when = time.strftime('%Y-%m-%d', time.localtime(ts)) if ts else ''
            listed.append(f'- {url}  (from: {title}, {when})')
    head = ('Links found in these sources, newest first:\n' + '\n'.join(listed)) if listed else ''
    text, used = head, len(head)
    for block in out:
        if used >= max_chars:
            break
        block = block[:max_chars - used]
        text += ('\n\n' if text else '') + block
        used += len(block) + 2
    return text


def _link_rank(url):
    """Prefer things people ask for (deployed apps, repos, docs) over API and asset URLs."""
    u = url.lower()
    if 'snowflake.app' in u or 'snowflakecomputing.app' in u:
        return 3
    if 'github.com' in u or 'docs.google.com' in u or 'slack.com/archives' in u:
        return 2
    return 0 if re.search(r'\.(png|jpe?g|svg|css|js|json)(\?|$)|/static/|/assets/', u) else 1


# ---------------------------------------------------------------- background worker

def watch(stop=None, interval=120):
    """Keep the index fresh, fetch linked docs, and drain the embedding queue.

    Wakes every 15s so a fresh Snowflake sign-in starts draining the backlog promptly.
    """
    stop = stop or _stop
    last, had_session = 0.0, False
    while not stop.is_set():
        session = _semantic_ready()
        if time.monotonic() - last >= interval or (session and not had_session):
            last, busy = time.monotonic(), False
            try:
                sync(force=True)
                refresh_linked()
                while _semantic_ready() and pending_count() and not stop.is_set():
                    if not embed_pending(limit=200):
                        break
                    busy = True
            except Exception as exc:  # noqa: BLE001 - keep the worker alive; retried next cycle
                log.info('search index cycle deferred: %s', type(exc).__name__)
            if busy:
                log.info('semantic index caught up (%s pending)', pending_count())
        had_session = session
        stop.wait(15)
