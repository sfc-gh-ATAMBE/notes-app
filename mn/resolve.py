"""Context-aware resolution of people, documents and Slack channels for the bot and CoCo.

The failure this guards against: a bare first name ("Will") resolved by directory rank instead of
by who you actually work with on that topic. Every answer is ranked from local evidence (shared
meetings, Slack exchanges, CoCo chats, learned aliases) and says `confident` only with a clear
margin; otherwise `ambiguous`, so callers ask before acting.
"""
import json
import math
import re
import time
from datetime import date

from . import config, db
from .name_resolution import normalize, similarity

CONFIDENT = .6
MARGIN = .15
STOP = {'the', 'a', 'an', 'and', 'or', 'to', 'of', 'for', 'in', 'on', 'with', 'about', 'my', 'me', 'i',
        'is', 'it', 'that', 'this', 'send', 'message', 'ask', 'tell', 'him', 'her', 'them', 'please', 'link'}


def migrate(con):
    con.execute('''create table if not exists resolve_aliases (
        alias text not null, kind text not null, target text not null, context text not null default '',
        created_at real not null, primary key(alias, kind, target))''')
    con.execute('''create table if not exists resolve_channels (
        id text primary key, name text not null default '', last_seen real not null default 0)''')


def setup():
    with db.connect() as con:
        migrate(con)


def terms(text):
    return {t for t in re.findall(r'[a-z0-9][a-z0-9.+-]{1,}', (text or '').lower()) if t not in STOP}


def _days_ago(value):
    try:
        return max(0, (date.today() - date.fromisoformat(str(value)[:10])).days)
    except ValueError:
        return 365


def _owner(cfg):
    return ({normalize(n) for n in cfg.get('my_names') or []}, (cfg.get('my_email') or '').lower())


# ------------------------------------------------------------------ people
def _people(con):
    rows = {}
    for r in con.execute('select id, name, aliases from people where archived=0'):
        rows[r['id']] = {'id': r['id'], 'name': r['name'], 'aliases': json.loads(r['aliases'] or '[]'),
                         'emails': [], 'slack_ids': []}
    for r in con.execute('select person_id, kind, value from person_identifiers where verified=1'):
        p = rows.get(r['person_id'])
        if p:
            p['emails' if r['kind'] == 'email' else 'slack_ids'].append(r['value'])
    return rows


def _meeting_titles(con):
    return {'calendar:' + r['cal_uid']: (r['title'] or '', r['id']) for r in
            con.execute("select id, title, cal_uid from meetings where cal_uid is not null and status!='deleted'")}


def affinity(con):
    """person_id -> interaction evidence: shared meetings, Slack exchanges, last contact."""
    titles = _meeting_titles(con)
    out = {}
    for r in con.execute('select source_id, person_id, date from knowledge_participants'):
        a = out.setdefault(r['person_id'], {'meetings': 0, 'slack': 0, 'last': 365, 'sources': []})
        if r['source_id'].startswith('calendar:'):
            a['meetings'] += 1
        elif r['source_id'].startswith('slack:'):
            a['slack'] += 1
        a['last'] = min(a['last'], _days_ago(r['date']))
        a['sources'].append((r['source_id'], r['date'], titles.get(r['source_id'], ('', None))[0]))
    return out


def _name_score(query, p):
    names = [p['name']] + p['aliases']
    best = max((similarity(query, n) for n in names if n), default=0.0)
    q = normalize(query).split()
    if len(q) == 1:
        # A bare first name that is exactly someone's first name is a strong (but shared) match.
        if any(normalize(n).split()[:1] == q for n in names if n):
            best = max(best, .8)
    return best


def _context_people(con, ctx_terms, titles, people):
    """Boost for people who appear in meetings/threads/CoCo chats about the context topic."""
    boost, why = {}, {}
    if not ctx_terms:
        return boost, why
    for source, (title, _) in titles.items():
        overlap = ctx_terms & terms(title)
        if not overlap:
            continue
        for r in con.execute('select person_id from knowledge_participants where source_id=?', (source,)):
            boost[r[0]] = boost.get(r[0], 0) + .12 * len(overlap)
            why.setdefault(r[0], f'in "{title}"')
    try:
        from . import search_index
        hits = search_index.query(' '.join(sorted(ctx_terms))[:300], limit=8)['results']
    except Exception:
        hits = []
    texts = []
    with_text = [h['id'] for h in hits]
    if with_text:
        marks = ','.join('?' * len(with_text))
        texts = [(r['unit'], r['text']) for r in con.execute(
            f'select unit, text from si_chunks where unit in ({marks})', with_text)]
    titles_by_unit = {h['id']: h['title'] for h in hits}
    for pid, p in people.items():
        full = [n for n in [p['name']] + p['aliases'] if n and len(n.split()) >= 2]
        for unit, text in texts:
            low = text.lower()
            if any(n.lower() in low for n in full):
                boost[pid] = boost.get(pid, 0) + .1
                why.setdefault(pid, f'named in "{titles_by_unit.get(unit, unit)}"')
                break
    return boost, why


def aliases(con, alias, kind):
    return con.execute('select target, context from resolve_aliases where alias=? and kind=?',
                       (normalize(alias), kind)).fetchall()


def learn(alias, kind, target, context=''):
    """Record a correction ('Will' means this person); reused on every later lookup."""
    if kind not in ('person', 'document', 'channel'):
        raise ValueError('kind must be person, document or channel')
    with db.connect() as con:
        migrate(con)
        con.execute('insert or replace into resolve_aliases values(?,?,?,?,?)',
                    (normalize(alias), kind, target, context[:500], time.time()))
    return {'alias': normalize(alias), 'kind': kind, 'target': target}


def _decide(ranked):
    if not ranked:
        return 'none'
    top = ranked[0]['score']
    second = ranked[1]['score'] if len(ranked) > 1 else 0
    return 'confident' if top >= CONFIDENT and top - second >= MARGIN else 'ambiguous'


def person(name, context='', limit=5, con=None):
    cfg = config.load()
    own_names, own_email = _owner(cfg)
    if con is None:
        with db.connect() as c:
            migrate(c)
            return person(name, context, limit, c)
    migrate(con)
    name = (name or '').strip().lstrip('@')
    people = _people(con)
    aff = affinity(con)
    titles = _meeting_titles(con)
    ctx = terms(context) - terms(name)
    boost, why = _context_people(con, ctx, titles, people)
    learned = {}
    for target, alias_ctx in aliases(con, name, 'person'):
        learned[target] = .35 + (.15 if ctx & terms(alias_ctx) or not alias_ctx else 0)
    by_slack = {s: pid for pid, p in people.items() for s in p['slack_ids']}
    ranked = []
    for pid, p in people.items():
        if normalize(p['name']) in own_names or own_email in [e.lower() for e in p['emails']]:
            continue
        target_pid = by_slack.get(name) if re.fullmatch(r'[UW][A-Z0-9]{8,}', name) else None
        match = 1.0 if target_pid == pid else _name_score(name, p)
        learned_boost = max(learned.get(pid, 0), *(learned.get(s, 0) for s in p['slack_ids']), 0)
        if match < .55 and not learned_boost:
            continue
        a = aff.get(pid, {'meetings': 0, 'slack': 0, 'last': 365, 'sources': []})
        interaction = min(.25, .06 * math.log1p(a['meetings'] * 2 + a['slack']))
        recency = .1 * math.exp(-a['last'] / 30) if a['meetings'] or a['slack'] else 0
        identified = .05 if p['slack_ids'] or p['emails'] else -.1
        score = .55 * match + interaction + recency + min(.3, boost.get(pid, 0)) + learned_boost + identified
        evidence = []
        if learned_boost:
            evidence.append('you told me before that this is who you mean')
        if pid in why:
            evidence.append(why[pid])
        if a['meetings']:
            recent = sorted((s for s in a['sources'] if s[0].startswith('calendar:') and s[2]), key=lambda s: s[1])[-1:]
            evidence.append(f"{a['meetings']} shared meetings" + (f', last {recent[0][1]} "{recent[0][2]}"' if recent else ''))
        if a['slack']:
            evidence.append(f"{a['slack']} Slack exchanges")
        if not (p['slack_ids'] or p['emails']):
            evidence.append('no Slack id or email on record')
        ranked.append({'id': pid, 'name': p['name'], 'slack_ids': sorted(set(p['slack_ids'])),
                       'emails': sorted(set(p['emails'])), 'score': round(score, 3), 'evidence': evidence})
    ranked.sort(key=lambda c: -c['score'])
    # Same Slack id / email shown twice (name-only leftovers) adds nothing; keep the best one. Records
    # with the same full name collapse too unless both carry (different) Slack ids.
    seen, by_name, unique = set(), {}, []
    for c in ranked:
        key = tuple(c['slack_ids'] or c['emails']) or ('name', normalize(c['name']))
        full = normalize(c['name'])
        twin = by_name.get(full) if len(full.split()) >= 2 else None
        if key in seen or (twin and not (twin['slack_ids'] and c['slack_ids'])):
            if twin:
                twin['slack_ids'] = sorted(set(twin['slack_ids'] + c['slack_ids']))
                twin['emails'] = sorted(set(twin['emails'] + c['emails']))
            continue
        seen.add(key)
        by_name.setdefault(full, c)
        unique.append(c)
    return {'kind': 'person', 'query': name, 'context': context, 'status': _decide(unique), 'candidates': unique[:limit]}


# ------------------------------------------------------------------ documents
DOC_SCOPES = ('document', 'page', 'resource', 'linked', 'coco', 'meeting')
DOC_URL = re.compile(r'https://(?:docs\.google\.com/(?:document|spreadsheets|presentation)/d/[A-Za-z0-9_-]+'
                     r'|[a-z0-9-]+\.(?:[a-z0-9-]+\.)*snowflake(?:computing)?\.app[^\s)]*|github\.com/[^\s)]+)')


def document(query, context='', limit=5, con=None):
    """Docs, decks, sheets, repos and deployed apps, preferring ones tied to the context's people."""
    if con is None:
        with db.connect() as c:
            migrate(c)
            return document(query, context, limit, c)
    from . import search_index
    q_terms = terms(query)
    ctx_people = []
    for token in names_in(context + ' ' + query):
        res = person(token, context, 1, con)
        if res['status'] == 'confident':
            ctx_people.append(res['candidates'][0]['name'])
    results = search_index.query(' '.join([query, context])[:400], limit=12)['results']
    learned = {t for t, _ in aliases(con, query, 'document')}
    ranked = []
    for r in results:
        if r['scope'] not in DOC_SCOPES:
            continue
        rows = con.execute('select kind, text from si_chunks where unit=?', (r['id'],)).fetchall()
        blob = '\n'.join(row['text'] for row in rows)
        urls = list(dict.fromkeys(m.group(0).rstrip('.,;:*`\'"') for m in DOC_URL.finditer(blob)
                                  if not re.search(r'github\.com/(login|settings)|/commit/', m.group(0))))[:5]
        title_overlap = len(q_terms & terms(r['title'])) / max(1, len(q_terms))
        people_hit = [n for n in ctx_people if n.lower() in blob.lower()]
        age = (time.time() - (r['ts'] or 0)) / 86400
        score = .5 * r['score'] + .3 * title_overlap + .1 * len(people_hit) + .1 * math.exp(-age / 45)
        if r['id'] in learned or any(u in learned for u in urls):
            score += .5
        evidence = [f"{r['scope']} {time.strftime('%Y-%m-%d', time.localtime(r['ts'])) if r['ts'] else ''}".strip()]
        if people_hit:
            evidence.append('mentions ' + ', '.join(people_hit))
        ranked.append({'id': r['id'], 'title': r['title'], 'scope': r['scope'], 'urls': urls,
                       'app_url': r['url'], 'score': round(score, 3), 'evidence': evidence})
    ranked.sort(key=lambda c: -c['score'])
    return {'kind': 'document', 'query': query, 'context': context, 'status': _decide(ranked),
            'candidates': ranked[:limit], 'context_people': ctx_people}


# ------------------------------------------------------------------ Slack channels
def remember_channel(con, channel_id, name):
    if re.fullmatch(r'[CDG][A-Z0-9]{6,}', channel_id or '') and name:
        migrate(con)
        con.execute('insert into resolve_channels values(?,?,?) on conflict(id) do update set '
                    'name=excluded.name, last_seen=max(last_seen, excluded.last_seen)', (channel_id, name[:200], time.time()))


def channel(query, context='', limit=5, con=None):
    """Channels/DMs ranked by name match, members you mean, and recent activity."""
    if con is None:
        with db.connect() as c:
            migrate(c)
            return channel(query, context, limit, c)
    migrate(con)
    names = {r['id']: r['name'] for r in con.execute('select id, name from resolve_channels')}
    stats = {}
    for r in con.execute("select source_id, person_id, date from knowledge_participants where source_id like 'slack:%'"):
        cid = r['source_id'].split(':')[1]
        s = stats.setdefault(cid, {'members': set(), 'last': 365, 'count': 0})
        s['members'].add(r['person_id'])
        s['last'] = min(s['last'], _days_ago(r['date']))
        s['count'] += 1
    for cid in names:
        stats.setdefault(cid, {'members': set(), 'last': 365, 'count': 0})
    wanted = set()
    for token in names_in(context + ' ' + query):
        res = person(token, context, 1, con)
        if res['status'] == 'confident':
            wanted.add(res['candidates'][0]['id'])
    q = normalize(query.lstrip('#'))
    learned = {t for t, _ in aliases(con, query, 'channel')}
    partial = [cid for cid in stats if q and q in normalize(names.get(cid, ''))]
    ranked = []
    for cid, s in stats.items():
        label = names.get(cid, '')
        name_match = 1.0 if q and normalize(label) == q else (
            (.95 if len(partial) == 1 else .7) if cid in partial else 0)
        members = len(wanted & s['members'])
        if not (name_match or members or cid in learned or cid == query):
            continue
        score = .7 * name_match + .2 * members + .15 * math.exp(-s['last'] / 30) + (.6 if cid in learned or cid == query else 0)
        kind = 'DM' if cid.startswith('D') else 'group/private' if cid.startswith('G') else 'channel'
        ranked.append({'id': cid, 'name': label, 'kind': kind, 'score': round(score, 3),
                       'evidence': [f"{s['count']} messages seen, last {s['last']}d ago"]
                       + ([f'{members} of the people you mean are in it'] if members else [])})
    ranked.sort(key=lambda c: -c['score'])
    return {'kind': 'channel', 'query': query, 'context': context, 'status': _decide(ranked), 'candidates': ranked[:limit]}


NAME_TOKEN = re.compile(r'\b[A-Z][a-z]+(?:\s[A-Z][a-z]+)?')


def names_in(text):
    """Capitalized name-like phrases, minus command words ('Send Will' -> 'Will')."""
    out = []
    for token in NAME_TOKEN.findall(text or ''):
        words = [w for w in token.split() if w.lower() not in STOP]
        if words and len(' '.join(words)) >= 3:
            out.append(' '.join(words))
    return list(dict.fromkeys(out))


def entities_block(text, context=''):
    """Short 'who/what I think you mean' block for an agent prompt, from capitalized names in the text."""
    lines = []
    for token in names_in(text):
        res = person(token, context or text, 3)
        if res['status'] == 'none':
            continue
        top = res['candidates'][0]
        ids = ', '.join(top['slack_ids'] + top['emails'])
        if res['status'] == 'confident':
            lines.append(f"- \"{token}\" = {top['name']} ({ids}); {'; '.join(top['evidence'][:2])}")
        else:
            options = '; '.join(f"{c['name']} ({', '.join(c['slack_ids'] + c['emails'])})" for c in res['candidates'][:3])
            lines.append(f"- \"{token}\" is AMBIGUOUS: {options}. Ask which one before messaging anyone.")
    return '\n'.join(lines)
