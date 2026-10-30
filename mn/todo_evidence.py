"""Server-owned task evidence; deterministic, lossless legacy trailer migration."""
import json
import re
from urllib.parse import urlparse

MAX_BYTES = 48000
LIMITS = {'quote': 16000, 'ownership_quote': 16000, 'deadline_quote': 4000,
          'timestamp': 100, 'requester': 1000, 'url': 2000, 'meeting_title': 2000,
          'meeting_id': 100, 'legacy_body': 20000}


def validate(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - set(LIMITS):
        raise ValueError('Invalid task evidence fields')
    for key, text in value.items():
        if not isinstance(text, str) or len(text) > LIMITS[key]:
            raise ValueError('Invalid task evidence text')
    if len(json.dumps(value, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError('Task evidence is too large')
    if value.get('url'):
        parsed = urlparse(value['url'])
        if not (parsed.scheme == 'https' and parsed.hostname and parsed.hostname.endswith('.slack.com')
                and not parsed.username and not parsed.password and parsed.path.startswith('/archives/')):
            raise ValueError('Invalid task evidence URL')
    return value or None


def encode(value):
    checked = validate(value)
    return json.dumps(checked, ensure_ascii=False) if checked else None


def decode(row):
    value = dict(row)
    value['evidence'] = json.loads(value['evidence_json']) if value.get('evidence_json') else None
    return value


def context(row):
    """Explicit evidence accompanies descriptions in inference, never in editable text."""
    value = decode(row)
    proof = value['evidence']
    if proof:
        proof = {key: text[:1200] for key, text in proof.items() if key != 'legacy_body'}
    return {'evidence': proof, 'source_requester': (value.get('source_requester') or '')[:1000],
            'source_url': value.get('source_url'), 'meeting_id': value.get('meeting_id')}


def inference_text(row):
    metadata = context(row)
    proof = metadata['evidence'] or {}
    quotes = '\n'.join(key + ': ' + proof[key] for key in ('quote', 'ownership_quote', 'deadline_quote') if proof.get(key))
    return row['title'] + '\n' + quotes + '\nTask provenance: ' + json.dumps(metadata, ensure_ascii=False) + '\n' + row['body']


def legacy_split(row):
    """Only recognize the exact generated suffix grammar; retain every original byte."""
    body = row['body']
    if len(body) > 20000:
        return body, None
    evidence = None
    description = body
    if row['meeting_id'] and row['meeting_title']:
        suffix = re.escape('From "' + row['meeting_title'] + '"')
        match = re.fullmatch(r'(?:(.*?)\n)?Evidence: \u201c([^\u201c\u201d]+)\u201d\n' + suffix
                             + r'(?: at (\d{2,}:\d{2}(?::\d{2})?))?(?:\nDeadline evidence: ([^\n]+))?', body, re.S)
        if match and not re.search(r'(?m)^(?:Evidence:|Ownership evidence:|Deadline evidence:|From ")', match[1] or ''):
            description = match[1] or ''
            evidence = {'quote': match[2], 'meeting_id': row['meeting_id'],
                        'meeting_title': row['meeting_title']}
            if match[3]:
                evidence['timestamp'] = match[3]
            if match[4]:
                evidence['deadline_quote'] = match[4]
    elif row['source'] == 'slack' and row['source_message_key']:
        match = re.fullmatch(r'(.*?)\n\nOwnership evidence:\n([^\n]+)(?:\nDeadline evidence:\n([^\n]+))?', body, re.S)
        if match and not re.search(r'(?m)^(?:Evidence:|Ownership evidence:|Deadline evidence:)', match[1]):
            description = match[1]
            evidence = {'ownership_quote': match[2]}
            if match[3]:
                evidence['deadline_quote'] = match[3]
    if evidence:
        evidence['legacy_body'] = body
        # Acceptance and edits share updated_at: never guess whether an active body was edited.
        if row['updated_at'] != row['created_at']:
            description = body
        try:
            validate(evidence)
        except ValueError:
            return body, None
    return description, evidence


def migrate(con):
    if con.execute("select 1 from meta where key='todo_evidence_v1'").fetchone():
        return
    rows = con.execute('select t.*,m.title as meeting_title from todos t left join meetings m on m.id=t.meeting_id')
    changed = False
    while batch := rows.fetchmany(100):
        for row in batch:
            if row['evidence_json'] is not None:
                continue
            body, evidence = legacy_split(row)
            if evidence:
                con.execute('update todos set body=?,evidence_json=? where id=?', (body, encode(evidence), row['id']))
                changed = True
    if changed:
        from .db import _bump_todo_version
        _bump_todo_version(con)
    con.execute("insert into meta values('todo_evidence_v1',1)")
