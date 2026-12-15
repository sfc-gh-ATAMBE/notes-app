"""`mn graph`: edit the local knowledge graph through the running app's API.

All writes go through /api/local-graph so validation, dedupe, revision checks
and the UI stay in one place. There is no direct-SQLite fallback and no
credential handling (the /access endpoint is never called).
"""
import json
import sys

from . import config

COLLECTIONS = ('resources', 'clients', 'concepts', 'edges')
RESOURCE_KINDS = ('document', 'spreadsheet', 'presentation', 'web', 'repository', 'demo', 'recording')
RELATIONS = ('supports', 'about', 'explains', 'discusses', 'demo_of', 'learned_in', 'related_to', 'client_of')
ATTRIBUTION = 'user_manual; user-supplied association; independently unverified'


class GraphError(Exception):
    pass


def request(method, path, body=None):
    """Call the local service; returns (status, json). Separate so tests can patch it."""
    import requests
    port = config.load()["port"]
    try:
        r = requests.request(method, f"http://127.0.0.1:{port}{path}", json=body, timeout=30)
    except requests.ConnectionError:
        raise GraphError("Meeting Notes isn't running (start it with `mn install` or `mn serve`).") from None
    try:
        data = r.json()
    except ValueError:
        data = {'detail': r.text[:300]}
    return r.status_code, data


def call(method, path, body=None):
    status, data = request(method, path, body)
    if status == 409:
        raise GraphError('revision conflict: record changed since it was read; re-run the command')
    if status >= 400:
        raise GraphError(f"error {status}: {data.get('detail') if isinstance(data, dict) else data}")
    return data


def list_all(collection, include_archived=False):
    items, after = [], ''
    while True:
        page = call('GET', f'/api/local-graph/{collection}?limit=100&include_archived={str(include_archived).lower()}'
                    + (f'&after={after}' if after else ''))
        items += page['items']
        after = page.get('next_cursor')
        if not after:
            return items


def edges_for(ref, include_archived=False):
    return [e for e in list_all('edges', include_archived) if ref in (e['source_ref'], e['target_ref'])]


def find_url(url):
    """Existing resources whose public URL or any locator matches (exact, after stripping a trailing slash)."""
    want = url.rstrip('/')
    return [r for r in list_all('resources', True)
            if want in {r['url'].rstrip('/')} | {loc['url'].rstrip('/') for loc in r.get('locators', [])}]


def create(collection, fields):
    fields = {k: v for k, v in fields.items() if v is not None}
    fields.setdefault('attribution', ATTRIBUTION)
    return call('POST', f'/api/local-graph/{collection}', {'fields': fields})


def edit(collection, key, fields):
    current = call('GET', f'/api/local-graph/{collection}/{key}')
    return call('PUT', f'/api/local-graph/{collection}/{key}',
                {'base_revision': current['revision'], 'fields': fields})


def archive(collection, key):
    current = call('GET', f'/api/local-graph/{collection}/{key}')
    if current.get('archived'):
        return current
    return call('PUT', f'/api/local-graph/{collection}/{key}',
                {'base_revision': current['revision'], 'fields': {'archived': True}})


def _line(rec):
    if 'identifiers' in rec:
        return f"person:{rec['id']}  {rec['name']}" + (f"  (merged {len(rec['merged'])})" if rec.get('merged') else '') \
            + ('  [archived]' if rec.get('archived') else '')
    if 'source_ref' in rec:
        return f"{rec['id']}  {rec['source_ref']} --{rec['relation']}--> {rec['target_ref']}" + ('  [archived]' if rec.get('archived') else '')
    extra = f"  {rec.get('kind', '')}  {rec['url']}" if 'url' in rec else ''
    return f"{rec['ref']}  {rec['title']}{extra}" + ('  [archived]' if rec.get('archived') else '')


def add_parser(sub):
    g = sub.add_parser('graph', help='view or edit the local knowledge graph (resources, clients, concepts, links)')
    gs = g.add_subparsers(dest='graph_cmd', required=True)
    ls = gs.add_parser('list'); ls.add_argument('collection', choices=COLLECTIONS)
    ls.add_argument('--all', action='store_true', help='include archived'); ls.add_argument('--query', help='filter by title/url text')
    sh = gs.add_parser('show'); sh.add_argument('collection', choices=COLLECTIONS); sh.add_argument('id')
    gs.add_parser('workstreams', help='list workstream ids for workstream:<id> refs')
    fu = gs.add_parser('find-url', help='check whether a resource with this URL already exists'); fu.add_argument('url')
    fu.add_argument('--file', action='store_true', help='treat the argument as a local file path')
    ar = gs.add_parser('add-resource'); ar.add_argument('--title', required=True)
    src = ar.add_mutually_exclusive_group(required=True)
    src.add_argument('--url'); src.add_argument('--file', help='local file; copied into the app and served at /files/...')
    ar.add_argument('--kind', required=True, choices=RESOURCE_KINDS); ar.add_argument('--description')
    for name in ('add-client', 'add-concept'):
        p = gs.add_parser(name); p.add_argument('--title', required=True); p.add_argument('--description')
    lk = gs.add_parser('link', help='link two refs, e.g. resource:<id> workstream:<id>')
    lk.add_argument('source'); lk.add_argument('target'); lk.add_argument('--relation', required=True, choices=RELATIONS)
    lk.add_argument('--description')
    ac = gs.add_parser('archive'); ac.add_argument('collection', choices=COLLECTIONS); ac.add_argument('id')
    ed = gs.add_parser('edit', help='change the title or description of a node or link')
    ed.add_argument('collection', choices=COLLECTIONS); ed.add_argument('id')
    ed.add_argument('--title'); ed.add_argument('--description')
    pl = gs.add_parser('people', help='list people'); pl.add_argument('--query'); pl.add_argument('--all', action='store_true')
    mp = gs.add_parser('merge-person', help='fold duplicate people into one person id')
    mp.add_argument('keep'); mp.add_argument('duplicates', nargs='+'); mp.add_argument('--name', help='full name for the kept person')
    rp = gs.add_parser('rename-person'); rp.add_argument('id'); rp.add_argument('name')
    xp = gs.add_parser('archive-person', help='hide a junk person (reversible with --restore)')
    xp.add_argument('id'); xp.add_argument('--restore', action='store_true')
    rr = gs.add_parser('repair', help='merge people duplicated by Slack/email identity bugs (dry run unless --apply)')
    rr.add_argument('--apply', action='store_true', help='back up the DB, then merge')
    rr.add_argument('--team', help='Slack workspace id T...; default: from the bot token')
    for p in gs.choices.values():
        p.add_argument('--json', action='store_true')


def _repair(a):
    from . import config, db, knowledge, vault
    team = a.team
    if not team:
        token = vault.get('slackbot-bot-token')
        if not token:
            raise GraphError('Pass --team T... (no Slack bot token to read it from)')
        from slack_sdk import WebClient
        team = WebClient(token=token).auth_test()['team_id']
    db.init()
    return knowledge.repair_identities(team, apply=a.apply, backup_dir=config.DATA_DIR / 'backups')


def run(a):
    if a.graph_cmd == 'repair':
        out = _repair(a)
        return print(json.dumps(out, indent=1))
    try:
        out = _run(a)
    except GraphError as exc:
        sys.exit(str(exc))
    if a.json:
        print(json.dumps(out, indent=1))
    elif isinstance(out, list):
        for rec in out:
            print(_line(rec) if 'title' in rec or 'source_ref' in rec else rec)
    elif isinstance(out, dict) and 'edges' in out:
        print(_line(out['record']))
        if out['record'].get('description'):
            print('  ' + out['record']['description'])
        for e in out['edges']:
            print('  ' + _line(e))
    elif isinstance(out, dict) and 'record' in out:
        print(('created ' if out.get('created') else 'existing ') + _line(out['record']))
    else:
        print(_line(out))


def _run(a):
    c = a.graph_cmd
    if c == 'list':
        items = list_all(a.collection, a.all)
        if a.query:
            q = a.query.lower()
            items = [r for r in items if q in json.dumps([r.get('title'), r.get('url'), r.get('source_ref'), r.get('target_ref')]).lower()]
        return items
    if c == 'show':
        rec = call('GET', f'/api/local-graph/{a.collection}/{a.id}')
        return rec if a.collection == 'edges' else {'record': rec, 'edges': edges_for(rec['ref'])}
    if c == 'workstreams':
        rows = [s for s in call('GET', '/api/workstreams') if a.json or not s.get('archived_effective')]
        return rows if a.json else [f"workstream:{s['id']}  {s['name']}" for s in rows]
    if c == 'find-url':
        if a.file:
            from . import resource_files
            return find_url(resource_files.url(resource_files.store(a.url)))
        return find_url(a.url)
    if c == 'add-resource':
        url = a.url
        if a.file:
            from . import resource_files
            try:
                url = resource_files.url(resource_files.store(a.file))
            except (OSError, ValueError) as exc:
                raise GraphError(str(exc)) from None
        return create('resources', {'title': a.title, 'url': url, 'kind': a.kind, 'description': a.description})
    if c in ('add-client', 'add-concept'):
        return create(c.split('-')[1] + 's', {'title': a.title, 'description': a.description})
    if c == 'link':
        return create('edges', {'source_ref': a.source, 'target_ref': a.target, 'relation': a.relation,
                                'description': a.description or 'User-supplied association; no independently verified evidence.'})
    if c == 'archive':
        return archive(a.collection, a.id)
    if c == 'edit':
        fields = {k: v for k, v in (('title', a.title), ('description', a.description)) if v is not None}
        if not fields or (a.collection == 'edges' and 'title' in fields):
            raise GraphError('give --description (and --title for non-edges)')
        return edit(a.collection, a.id, fields)
    if c == 'people':
        rows = call('GET', f'/api/knowledge/people?include_archived={str(a.all).lower()}')
        if a.query:
            q = a.query.lower()
            rows = [p for p in rows if q in json.dumps([p['name'], p['aliases'], [i['value'] for i in p['identifiers']]]).lower()]
        return rows if a.json else [f"person:{p['id']}  {p['name']}" + (f"  aka {', '.join(p['aliases'])}" if p['aliases'] else '')
                                    + ('  [archived]' if p.get('archived') else '') for p in rows]
    if c == 'merge-person':
        return call('POST', f'/api/knowledge/people/{_pid(a.keep)}/merge',
                    {'duplicates': [_pid(d) for d in a.duplicates], 'name': a.name})
    if c == 'rename-person':
        current = next((p for p in call('GET', '/api/knowledge/people?include_archived=true') if p['id'] == _pid(a.id)), None)
        if not current:
            raise GraphError('unknown person')
        aliases = [x for x in dict.fromkeys(current['aliases'] + [current['name']]) if x != a.name]
        return call('PUT', f"/api/knowledge/people/{current['id']}",
                    {'base_revision': current['revision'], 'name': a.name, 'aliases': aliases, 'identifiers': []})
    if c == 'archive-person':
        return call('POST', f'/api/knowledge/people/{_pid(a.id)}/archive', {'archived': not a.restore})
    raise GraphError('unknown graph command')


def _pid(ref):
    return ref.split(':', 1)[1] if ref.startswith('person:') else ref
