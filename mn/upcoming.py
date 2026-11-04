"""Local presentation-only occurrence dismissal; never changes calendar inputs."""
import hashlib
import json
import math
import time

from . import calendar_watch, db, workspace


def migrate(con):
    con.execute('''create table if not exists upcoming_dismissals (
        occurrence_key text primary key, hidden_at real not null)''')


def response_state(event):
    # Empty attendee/RSVP data is not evidence of ownership or acceptance.
    if event.get('organizer_self') is True or event.get('upcoming_owned') is True:
        return 'owned'
    response = str(event.get('my_response') or event.get('upcoming_response') or '').lower()
    if response == 'accepted':
        return 'accepted'
    return {'tentative': 'tentative', 'needsaction': 'unanswered',
            'declined': 'declined'}.get(response, 'unknown')


def decorate(event):
    start = event.get('start_ts')
    uid = event.get('uid')
    valid = isinstance(uid, str) and 0 < len(uid) <= 500 and isinstance(start, (int, float)) and math.isfinite(start)
    key = hashlib.sha256(json.dumps([uid, start], separators=(',', ':')).encode()).hexdigest() if valid else None
    state = response_state(event)
    version = hashlib.sha256(json.dumps(event, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(event, occurrence_key=key, occurrence_version=version, response_state=state,
                dismissible=bool(key and state not in ('owned', 'accepted')),
                join_url=calendar_watch.join_url(event.get('location')))


def current(*, force=False):
    now = time.time()
    return [decorate(event) for event in calendar_watch.fetch_events(force=force) if event['end_ts'] > now]


def presentation(events):
    """Apply only to Home/Upcoming, leaving watcher/prep/recording reads untouched."""
    with db.connect() as con:
        con.execute('begin immediate')
        hidden = {row[0] for row in con.execute('select occurrence_key from upcoming_dismissals')}
        for event in events:
            if not event['dismissible'] and event['occurrence_key'] in hidden:
                con.execute('delete from upcoming_dismissals where occurrence_key=?', (event['occurrence_key'],))
                hidden.discard(event['occurrence_key'])
        return {'upcoming': [event for event in events if event['occurrence_key'] not in hidden],
                'hidden_upcoming': [event for event in events if event['occurrence_key'] in hidden]}


def hide(key, version):
    # Re-read the server's latest snapshot (or force ICS refresh), not client RSVP.
    event = next((event for event in current(force=True) if event['occurrence_key'] == key), None)
    if not event or event['occurrence_version'] != version or not event['dismissible']:
        raise workspace.Conflict({'reason': 'occurrence_changed_or_not_dismissible', 'refresh_required': True})
    with db.connect() as con:
        con.execute('insert or replace into upcoming_dismissals values (?,?)', (key, time.time()))
    return {'hidden': True, 'occurrence_key': key}


def restore(key):
    with db.connect() as con:
        con.execute('delete from upcoming_dismissals where occurrence_key=?', (key,))
    return {'hidden': False, 'occurrence_key': key}
