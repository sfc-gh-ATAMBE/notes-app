"""SQLite storage with FTS5 full-text search over transcripts, notes and summaries."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import config, todo_evidence
from .deadlines import validate_due_date

DB_PATH = config.DATA_DIR / "meetings.db"

SCHEMA = """
create table if not exists meetings (
  id text primary key,
  title text not null,
  start_ts real,            -- scheduled start (epoch seconds)
  end_ts real,
  cal_uid text,             -- calendar event UID + start, for de-duping
  attendees text,
  location text,
  status text not null default 'scheduled', -- scheduled|recording|processing|done|error
  error text,
  rec_started_at real,
  rec_stopped_at real,
  transcript_source text,   -- local|zoom
  zoom_meeting_id text,
  zoom_checked_at real,
  title_is_placeholder integer not null default 0,
  progress text,            -- human-readable processing stage
  created_at real not null
);
create unique index if not exists meetings_cal_uid on meetings(cal_uid) where cal_uid is not null;

create table if not exists segments (
  meeting_id text not null,
  source text not null,     -- local|zoom
  idx integer not null,
  start_s real, end_s real,
  speaker text, text text,
  mentions_me integer not null default 0,
  primary key (meeting_id, source, idx)
);

create table if not exists notes (
  id integer primary key autoincrement,
  meeting_id text not null,
  offset_s real,            -- seconds since recording start
  text text not null,
  created_at real not null
);

create table if not exists summaries (
  meeting_id text not null,
  source text not null,     -- local|zoom|zoom_native
  markdown text not null,
  model text,
  created_at real not null,
  primary key (meeting_id, source)
);

create virtual table if not exists search_fts using fts5(
  meeting_id unindexed, kind unindexed, ref unindexed, speaker, text,
  tokenize = 'porter unicode61'
);

create table if not exists todos (
  id text primary key,
  title text not null default '',
  body text not null default '',  -- expandable details
  done integer not null default 0,
  status text not null default 'active',  -- active|suggested|dismissed
  meeting_id text,          -- set for items suggested from a meeting summary
  position real not null default 0,
  created_at real not null,
  updated_at real not null
);

create table if not exists slack_receipts (
  message_key text primary key,
  processed_at real not null
);
create table if not exists slack_poll_state (
  key text primary key,
  value text not null
);

create table if not exists calendar_insight_state (
  key text primary key,
  value text not null
);

create table if not exists meta (
  key text primary key,
  value integer not null
);
"""


MIGRATIONS = [
    "alter table meetings add column title_is_placeholder integer not null default 0",
    "alter table meetings add column progress text",
    "alter table todos add column in_progress integer not null default 0",
    "alter table todos add column snoozed_until real",
    "alter table todos add column done_at real",
    "alter table todos add column due_date text",
    "alter table meetings add column audio_deleted_at real",
    "alter table todos add column source text",
    "alter table todos add column source_message_key text",
    "alter table todos add column source_task_index integer",
    "alter table todos add column source_requester text",
    "alter table todos add column source_url text",
    "alter table todos add column evidence_json text",
    "alter table meetings add column captured integer not null default 0",
    "alter table meetings add column unread integer not null default 0",
    "alter table meetings add column deleted_at real",
    "alter table meetings add column capture_target text",
]


@contextmanager
def connect(*, timeout=30):
    con = sqlite3.connect(DB_PATH, timeout=timeout)
    con.row_factory = sqlite3.Row
    try:
        con.execute("pragma journal_mode=wal")
        yield con
        con.commit()
    finally:
        con.close()


def init():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Back up pre-graph databases once, before any migration transaction starts.
    if DB_PATH.exists():
        backup_path = DB_PATH.with_name('meetings.pre-knowledge-v1.db')
        with sqlite3.connect(DB_PATH) as source:
            old_database = source.execute("select 1 from sqlite_master where name='meetings'").fetchone()
            graph_database = source.execute("select 1 from sqlite_master where name='knowledge_jobs'").fetchone()
            resource_database = source.execute("select 1 from sqlite_master where name='local_resources'").fetchone()
            resource_backup = DB_PATH.with_name('meetings.pre-resources-v1.db')
            if old_database and not resource_database and not resource_backup.exists():
                temporary_resource = resource_backup.with_suffix('.tmp')
                # Create owner-only before copying any confidential source data.
                import os
                descriptor = os.open(temporary_resource, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
                try:
                    with sqlite3.connect(temporary_resource) as target:
                        source.backup(target)
                    temporary_resource.replace(resource_backup)
                finally:
                    temporary_resource.unlink(missing_ok=True)
            if old_database and not graph_database and not backup_path.exists():
                temporary = backup_path.with_suffix('.tmp')
                import os
                descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
                try:
                    with sqlite3.connect(temporary) as target:
                        source.backup(target)
                    temporary.replace(backup_path)
                finally:
                    temporary.unlink(missing_ok=True)
    with connect() as con:
        con.executescript(SCHEMA)
        cols = {r["name"] for r in con.execute("pragma table_info(meetings)")}
        tcols = {r["name"] for r in con.execute("pragma table_info(todos)")}
        for sql in MIGRATIONS:
            have = tcols if " todos " in sql else cols
            if sql.split("add column ")[1].split()[0] not in have:
                con.execute(sql)
    with connect() as con:
        segment_columns = {row['name'] for row in con.execute('pragma table_info(segments)')}
        for name, kind in [('audio_channel', 'text'), ('speaker_id', 'text'), ('speaker_provenance', 'text'),
                           ('speaker_confidence', 'real'), ('speaker_evidence', 'text')]:
            if name not in segment_columns:
                con.execute(f'alter table segments add column {name} {kind}')
        meeting_columns = {row['name'] for row in con.execute('pragma table_info(meetings)')}
        for name in ('zoom_recording_start', 'transcript_import_status'):
            if name not in meeting_columns:
                con.execute(f'alter table meetings add column {name} text')
    from . import workspace
    with connect() as con:
        workspace.migrate(con)
        from . import attribution
        attribution.migrate(con)
        todo_evidence.migrate(con)
    with connect() as con:
        columns = {row['name'] for row in con.execute('pragma table_info(summaries)')}
        if 'revision' not in columns:
            con.execute('alter table summaries add column revision integer not null default 0')
        if 'updated_at' not in columns:
            con.execute('alter table summaries add column updated_at real')
    from . import overview
    with connect() as con:
        con.execute('begin immediate')
        from . import meeting_document
        meeting_document.migrate(con)
        from . import context_refs
        context_refs.migrate(con)
        from . import task_context
        task_context.migrate(con)
        from . import task_plans
        task_plans.migrate(con)
        from . import task_runs
        task_runs.migrate(con)
        from . import task_gather
        task_gather.migrate(con)
        from . import upcoming
        upcoming.migrate(con)
        overview.backfill(con)
        from . import knowledge
        knowledge.migrate(con)
        from . import resources
        resources.migrate(con)
        from . import chat
        chat.migrate(con)
        knowledge.initialize_local(con)
    DB_PATH.chmod(0o600)


def placeholder_title(ts):
    return "Meeting — " + time.strftime("%a %b %d, %-I:%M %p", time.localtime(ts))


def has_cal_meeting(cal_uid):
    with connect() as con:
        return con.execute("select 1 from meetings where cal_uid=?", (cal_uid,)).fetchone() is not None


def create_meeting(title=None, start_ts=None, end_ts=None, cal_uid=None, attendees="", location="", workstream_id=None):
    from .workspace import classify, require_stream
    with connect() as con:
        con.execute('begin immediate')
        if workstream_id is not None:
            require_stream(con, workstream_id)
        if cal_uid:
            row = con.execute("select id from meetings where cal_uid=?", (cal_uid,)).fetchone()
            if row:
                return row["id"]
        start = start_ts or time.time()
        title = (title or "").strip()
        placeholder = not title
        mid = time.strftime("%Y%m%d-%H%M", time.localtime(start)) + "-" + uuid.uuid4().hex[:6]
        con.execute(
            "insert into meetings(id,title,start_ts,end_ts,cal_uid,attendees,location,title_is_placeholder,created_at)"
            " values(?,?,?,?,?,?,?,?,?)",
            (mid, placeholder_title(start) if placeholder else title, start_ts, end_ts, cal_uid, attendees, location,
             int(placeholder), time.time()),
        )
        con.execute("update meetings set workstream_id=?,workstream_manual=? where id=?",
                    (workstream_id if workstream_id is not None else classify(title), int(workstream_id is not None), mid))
        return mid


def get_meeting(mid):
    with connect() as con:
        r = con.execute("select * from meetings where id=?", (mid,)).fetchone()
        return dict(r) if r else None


def update_meeting(mid, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with connect() as con:
        con.execute(f"update meetings set {cols} where id=?", (*fields.values(), mid))


def list_meetings(limit=200):
    with connect() as con:
        return [dict(r) for r in con.execute(
            "select * from meetings where status != 'deleted' "
            "order by coalesce(rec_started_at,start_ts,created_at) desc limit ?", (limit,))]


def delete_meeting(mid):
    """Soft-delete: hide the meeting everywhere and drop its transcript and search index.

    Meeting document history (revisions, sources, candidates) is immutable by design, so the
    meeting row stays as a tombstone with status='deleted'. Returns False if already deleted.
    """
    with connect() as con:
        con.execute('begin immediate')
        row = con.execute("select status from meetings where id=?", (mid,)).fetchone()
        if not row or row["status"] == "deleted":
            return False
        con.execute("update meetings set status='deleted', deleted_at=?, unread=0, progress=null where id=?",
                    (time.time(), mid))
        con.execute("delete from segments where meeting_id=?", (mid,))
        con.execute("delete from summaries where meeting_id=?", (mid,))
        con.execute("delete from search_fts where meeting_id=?", (mid,))
        con.execute("update todos set status='dismissed' where meeting_id=? and status='suggested'", (mid,))
        return True


def add_note(mid, text, offset_s):
    from . import meeting_document
    return meeting_document.add(mid, text, offset_s)


def get_notes(mid):
    from . import meeting_document
    return meeting_document.notes(mid)


def get_meeting_document(mid):
    from . import meeting_document
    return meeting_document.read(mid)


def get_legacy_notes(mid):
    with connect() as con:
        return [dict(row) for row in con.execute('select * from notes where meeting_id=? order by offset_s,id', (mid,))]


def replace_segments(mid, source, segs, *, expected_meeting=None, meeting_fields=None):
    from . import speakers, meeting_document
    values = [(mid, source, i, s["start"], s["end"], s["speaker"], s["text"],
               int(s.get("mentions_me", False)), *speakers.storage(s, source)) for i, s in enumerate(segs)]
    with connect() as con:
        con.execute('begin immediate')
        if expected_meeting is not None:
            current = con.execute('select * from meetings where id=?', (mid,)).fetchone()
            if not current or any(current[key] != value for key, value in expected_meeting.items()):
                from .workspace import Conflict
                raise Conflict('Meeting changed during transcript read')
        previous = [dict(row) for row in con.execute('select * from segments where meeting_id=? and source=? order by idx', (mid, source))]
        if previous:
            meeting_document.retain_source(con, mid, 'transcript', {'source': source, 'segments': previous})
        con.execute("delete from segments where meeting_id=? and source=?", (mid, source))
        con.executemany(
            "insert into segments(meeting_id,source,idx,start_s,end_s,speaker,text,mentions_me,"
            "audio_channel,speaker_id,speaker_provenance,speaker_confidence,speaker_evidence) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            values,
        )
        if meeting_fields:
            assignments = ', '.join(f'{key}=?' for key in meeting_fields)
            con.execute(f'update meetings set {assignments} where id=?', (*meeting_fields.values(), mid))


def append_segments(mid, source, segs):
    """Add segments after the existing ones (live transcription commits)."""
    from . import speakers
    with connect() as con:
        n = con.execute("select coalesce(max(idx)+1, 0) from segments where meeting_id=? and source=?",
                        (mid, source)).fetchone()[0]
        con.executemany(
            "insert into segments(meeting_id,source,idx,start_s,end_s,speaker,text,mentions_me,"
            "audio_channel,speaker_id,speaker_provenance,speaker_confidence,speaker_evidence) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(mid, source, n + i, s["start"], s["end"], s["speaker"], s["text"], int(s.get("mentions_me", False)),
              *speakers.storage(s, source)) for i, s in enumerate(segs)],
        )


def get_segments(mid, source=None):
    with connect() as con:
        if source is None:
            m = con.execute("select transcript_source from meetings where id=?", (mid,)).fetchone()
            source = (m and m["transcript_source"]) or "local"
        return [dict(r) for r in con.execute(
            "select * from segments where meeting_id=? and source=? order by idx", (mid, source))]


def save_summary(mid, source, markdown, model, *, expected_revision='unchecked'):
    from .summary_clean import clean_summary
    with connect() as con:
        con.execute('begin immediate')
        from . import meeting_document
        previous = con.execute('select * from summaries where meeting_id=? and source=?', (mid, source)).fetchone()
        if previous:
            meeting_document.retain_source(con, mid, 'summary', dict(previous))
        meeting_document.retain_source(con, mid, 'summary', {'source': source, 'markdown': clean_summary(markdown), 'model': model})
        if expected_revision != 'unchecked' and (previous['revision'] if previous else None) != expected_revision:
            # Retain the model proposal above, but never replace a late human edit.
            return False
        con.execute("insert into summaries(meeting_id,source,markdown,model,created_at) values(?,?,?,?,?) "
                    "on conflict(meeting_id,source) do update set markdown=excluded.markdown,model=excluded.model,"
                    "created_at=excluded.created_at,revision=summaries.revision+1",
                    (mid, source, clean_summary(markdown), model, time.time()))
        return True


def get_summaries(mid):
    from .summary_clean import clean_summary
    with connect() as con:
        return {r["source"]: {**dict(r), "markdown": clean_summary(r["markdown"])} for r in con.execute("select * from summaries where meeting_id=?", (mid,))}


def reindex(mid):
    """Rebuild the full-text index rows for one meeting."""
    with connect() as con:
        con.execute("delete from search_fts where meeting_id=?", (mid,))
        for s in con.execute("select * from segments where meeting_id=?", (mid,)):
            con.execute("insert into search_fts(meeting_id,kind,ref,speaker,text) values(?,?,?,?,?)",
                        (mid, "segment:" + s["source"], str(s["start_s"]), s["speaker"], s["text"]))
        from . import meeting_document, richdoc
        document = meeting_document.ensure(con, mid)
        for node in meeting_document.blocks(document['body']):
            con.execute("insert into search_fts(meeting_id,kind,ref,speaker,text) values(?,?,?,?,?)",
                        (mid, 'document', node.get('attrs', {}).get('blockId', ''), 'note',
                         richdoc.to_markdown({'type': 'doc', 'content': [node]}, plain=True)))
        # Original generated resources remain retrievable by reference; search
        # presents the editable canonical document rather than duplicate summaries.


def search(query, limit=20):
    # Quote each term so user input can't inject FTS operators.
    terms = [t.replace('"', "") for t in query.split() if t.strip('"')]
    if not terms:
        return []
    fts_q = " ".join(f'"{t}"' for t in terms)
    with connect() as con:
        return [dict(r) for r in con.execute(
            """select f.meeting_id, f.kind, f.ref, f.speaker,
                      snippet(search_fts, 4, '[', ']', ' … ', 24) as snippet,
                      m.title, m.rec_started_at, m.start_ts
               from search_fts f join meetings m on m.id = f.meeting_id
               where search_fts match ? and m.status != 'deleted' order by bm25(search_fts) limit ?""",
            (fts_q, limit))]


def slack_state(key, default=None):
    with connect() as con:
        row = con.execute("select value from slack_poll_state where key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default


def save_slack_state(key, value):
    with connect() as con:
        con.execute("insert into slack_poll_state values (?,?) on conflict(key) do update set value=excluded.value",
                    (key, json.dumps(value)))


def slack_seen(key):
    with connect() as con:
        return con.execute("select 1 from slack_receipts where message_key=?", (key,)).fetchone() is not None


def suggest_slack(message, items):
    """Commit all tasks and a durable receipt together, including negative/deduplicated results."""
    now = time.time()
    with connect() as con:
        con.execute("begin immediate")
        if con.execute("select 1 from slack_receipts where message_key=?", (message["key"],)).fetchone():
            return 0
        seen = {r[0].strip().casefold() for r in con.execute(
            "select title from todos where status in ('active','suggested')")}
        added = 0
        for idx, item in enumerate(items):
            title = item["title"]
            if title.casefold() in seen:
                continue
            seen.add(title.casefold())
            con.execute("insert into todos(id,title,body,status,source,source_message_key,source_task_index,"
                        "source_requester,source_url,position,created_at,updated_at,due_date,evidence_json)"
                        " values(?,?,?,'suggested','slack',?,?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, title, item["body"], message["key"], idx,
                         message["requester"], message["url"], added, now, now, validate_due_date(item.get("due_date")),
                         todo_evidence.encode(item.get('evidence'))))
            added += 1
        if message.get('user'):
            from . import knowledge, resolve
            from datetime import datetime, timezone
            resolve.remember_channel(con, message.get('channel'), message.get('channel_name'))
            knowledge.ingest_slack(con, {'id': message['user'], 'name': message['requester'],
                                        'team_id': message.get('team_id')}, 'slack:' + message['key'],
                                   datetime.fromtimestamp(float(message['ts']), timezone.utc).date().isoformat())
        from .workspace import classify
        for row in con.execute("select id,title from todos where source_message_key=? and workstream_id is null", (message["key"],)).fetchall():
            con.execute("update todos set workstream_id=? where id=?", (classify(row["title"]), row["id"]))
        from . import knowledge
        for row in con.execute('select id from todos where source_message_key=?', (message['key'],)).fetchall():
            knowledge.queue(con, 'todo:' + row['id'])
        con.execute("insert into slack_receipts values (?,?)", (message["key"], now))
        return added


# ---------------------------------------------------------------- todos
TODO_STATUSES = ("active", "suggested", "dismissed")


def list_todos(status):
    with connect() as con:
        return [todo_evidence.decode(r) for r in con.execute(
            "select t.*, m.title as meeting_title from todos t left join meetings m on m.id = t.meeting_id"
            " where t.status=? order by t.position, t.created_at", (status,))]


class TodoConflict(Exception):
    """The active TODO list changed since the version the caller started from."""

    def __init__(self, version):
        super().__init__(f"TODO list is at version {version}")
        self.version = version


def _todo_version(con):
    r = con.execute("select value from meta where key='todo_version'").fetchone()
    return r[0] if r else 0


def _bump_todo_version(con):
    v = _todo_version(con) + 1
    con.execute("insert into meta(key,value) values('todo_version',?) on conflict(key) do update set value=excluded.value", (v,))
    return v


def todo_version():
    with connect() as con:
        return _todo_version(con)


def save_todos(items, base_version=None):
    """Replace the active TODO document with `items` (ordered); suggestions are untouched.

    With base_version, refuse (TodoConflict) if another tab saved since that version, so a stale
    tab can never overwrite newer edits. Returns the new version.
    """
    if len({item['id'] for item in items}) != len(items):
        raise ValueError("Duplicate TODO IDs")
    for item in items:
        validate_due_date(item.get("due_date"))
    now = time.time()
    with connect() as con:
        con.execute("begin immediate")  # serialize concurrent saves
        if base_version is not None and base_version != _todo_version(con):
            raise TodoConflict(_todo_version(con))
        keep = [it["id"] for it in items]
        marks = ",".join("?" * len(keep)) or "''"
        con.execute(f"delete from todos where status='active' and id not in ({marks})", keep)
        for pos, it in enumerate(items):
            con.execute(
                "insert into todos(id,title,body,done,in_progress,snoozed_until,done_at,due_date,status,position,created_at,updated_at)"
                " values(?,?,?,?,?,?,?,?,'active',?,?,?)"
                " on conflict(id) do update set title=excluded.title, body=excluded.body, done=excluded.done,"
                " in_progress=excluded.in_progress, snoozed_until=excluded.snoozed_until, done_at=excluded.done_at,"
                " due_date=excluded.due_date, status='active', position=excluded.position, updated_at=excluded.updated_at",
                (it["id"], it["title"], it["body"], int(bool(it["done"])), int(bool(it.get("in_progress"))),
                 it.get("snoozed_until"), it.get("done_at") if it["done"] else None, it.get("due_date"), pos, now, now))
            from .workspace import require_stream, classify
            current = con.execute("select workstream_id,workstream_manual from todos where id=?", (it["id"],)).fetchone()
            stream_id = it.get("workstream_id") or current["workstream_id"] or classify(it["title"])
            require_stream(con, stream_id)
            manual = current['workstream_manual'] or (it.get('workstream_id') is not None and stream_id != current['workstream_id'])
            if stream_id != current['workstream_id']:
                from . import overview
                overview.queue(con, current['workstream_id'] or 'other')
                overview.queue(con, stream_id)
            con.execute("update todos set workstream_id=?,workstream_manual=? where id=?", (stream_id, int(manual), it["id"]))
        from . import knowledge
        for item in items:
            knowledge.queue(con, 'todo:' + item['id'])
        return _bump_todo_version(con)


def todo_snapshot():
    with connect() as con:
        con.execute("begin")
        def rows(status):
            return [todo_evidence.decode(row) for row in con.execute(
                "select t.*,m.title as meeting_title,w.name as workstream_name from todos t "
                "left join meetings m on m.id=t.meeting_id left join workstreams w on w.id=t.workstream_id "
                "where t.status=? order by t.position,t.created_at", (status,))]
        from . import workspace
        hidden = workspace.archived_ids(con)
        mark = lambda items: [{**item, "workstream_archived": item.get("workstream_id") in hidden} for item in items]
        return {"items": mark(rows("active")), "suggested": [item for item in mark(rows("suggested"))
                                                              if not item["workstream_archived"]],
                "version": _todo_version(con)}


def set_todo_status(tid, status):
    """Accept or dismiss a suggestion. Returns the TODO version, or None if it wasn't a suggestion."""
    with connect() as con:
        con.execute("begin immediate")
        pos = con.execute("select coalesce(max(position),0)+1 from todos where status='active'").fetchone()[0]
        n = con.execute("update todos set status=?, position=?, updated_at=? where id=? and status='suggested'",
                        (status, pos, time.time(), tid)).rowcount
        if n != 1:
            return None
        return _bump_todo_version(con) if status == "active" else _todo_version(con)


def suggest_todos(mid, items):
    """Offer task dictionaries (or legacy title/body pairs); preserve accepted/dismissed items."""
    now = time.time()
    with connect() as con:
        con.execute("delete from todos where meeting_id=? and status='suggested'", (mid,))
        seen = {r[0].strip().lower() for r in con.execute("select title from todos where meeting_id=?", (mid,))}
        added = 0
        for item in items:
            title, body = (item["title"], item["body"]) if isinstance(item, dict) else item
            due_date = validate_due_date(item.get("due_date")) if isinstance(item, dict) else None
            if title.strip().lower() in seen:
                continue
            seen.add(title.strip().lower())
            con.execute("insert into todos(id,title,body,status,meeting_id,position,created_at,updated_at,due_date,evidence_json)"
                        " values(?,?,?,'suggested',?,?,?,?,?,?)", (uuid.uuid4().hex, title, body, mid, added, now, now, due_date,
                        todo_evidence.encode(item.get('evidence')) if isinstance(item, dict) else None))
            added += 1
        inherited = con.execute("select workstream_id from meetings where id=?", (mid,)).fetchone()
        con.execute("update todos set workstream_id=? where meeting_id=? and workstream_id is null and workstream_manual=0", ((inherited[0] if inherited else None) or 'other', mid))
        from . import knowledge
        for row in con.execute('select id from todos where meeting_id=?', (mid,)).fetchall():
            knowledge.queue(con, 'todo:' + row['id'])
        return added
