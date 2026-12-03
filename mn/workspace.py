"""Local workspace storage. All mutations and revision checks share one transaction."""
import json
import os
import re
import time
import uuid

from . import db, richdoc

def seeds():
    """Workstreams created in a new workspace: config ``workstreams`` plus "Other"."""
    from . import config
    names = [n.strip() for n in config.peek().get("workstreams") or [] if n.strip()]
    pairs = [(re.sub(r"[^a-z0-9]+", "-", n.casefold()).strip("-"), n) for n in names]
    return tuple(p for p in pairs if p[0] and p[0] != "other") + (("other", "Other"),)
STATUSES = ("Not started", "In progress", "Blocked", "Done")


class Conflict(Exception):
    def __init__(self, snapshot):
        self.snapshot = snapshot


def classify(title):
    title = re.sub(r"[^a-z0-9]+", " ", str(title).casefold()).strip()
    matches = {key for key, name in seeds() if re.search(r"\b" + re.escape(name.casefold()) + r"\b", title)}
    return next(iter(matches)) if len(matches) == 1 else "other"


def migrate(con):
    con.execute("begin immediate")
    con.execute("""create table if not exists workstreams (
        id text primary key, name text not null, parent_id text references workstreams(id),
        archived integer not null default 0, status text not null default 'Not started',
        explanation text not null default '', summary text not null default '', revision integer not null default 0,
        created_at real not null, updated_at real not null)""")
    con.execute("""create table if not exists note_pages (
        id text primary key, title text not null, body_json text not null, body_version integer not null default 1,
        workstream_id text not null references workstreams(id), pinned integer not null default 0,
        pin_order integer not null default 0, revision integer not null default 0,
        created_at real not null, updated_at real not null)""")
    for table, columns in {
        "note_pages": {"deliverable": "integer not null default 0",
                       # A presentation is a Document shown as landscape slides (one per heading).
                       "presentation": "integer not null default 0"},
        "meetings": {"workstream_id": "text", "workstream_manual": "integer not null default 0", "revision": "integer not null default 0"},
        "todos": {"workstream_id": "text", "workstream_manual": "integer not null default 0"},
        "notes": {"workstream_id": "text", "body_json": "text", "body_version": "integer not null default 1",
                  "revision": "integer not null default 0", "updated_at": "real"},
    }.items():
        existing = {row["name"] for row in con.execute(f"pragma table_info({table})")}
        for column, definition in columns.items():
            if column not in existing:
                con.execute(f"alter table {table} add column {column} {definition}")
    from . import overview
    overview.migrate(con)
    # A marker avoids reseeding defaults which a PM has renamed or archived.
    if con.execute("select 1 from meta where key='workspace_v1'").fetchone():
        return
    now = time.time()
    for key, name in seeds():
        con.execute("insert or ignore into workstreams(id,name,created_at,updated_at) values(?,?,?,?)", (key, name, now, now))
    for row in con.execute("select id,title from meetings where workstream_id is null and workstream_manual=0").fetchall():
        con.execute("update meetings set workstream_id=? where id=?", (classify(row["title"]), row["id"]))
    for row in con.execute("select t.id,t.title,m.workstream_id as inherited from todos t left join meetings m on m.id=t.meeting_id where t.workstream_id is null and t.workstream_manual=0").fetchall():
        con.execute("update todos set workstream_id=? where id=?", (row["inherited"] or classify(row["title"]), row["id"]))
    # Existing note text is deliberately untouched; structured conversion happens on read/save.
    con.execute("insert into meta values('workspace_v1',1)")


def require_stream(con, stream_id):
    if not isinstance(stream_id, str) or not con.execute("select 1 from workstreams where id=?", (stream_id,)).fetchone():
        raise ValueError("Workstream not found")
    return stream_id


def descendants(con, stream_id):
    require_stream(con, stream_id)
    return [row[0] for row in con.execute("""with recursive branch(id) as (
        select id from workstreams where id=? union select w.id from workstreams w join branch b on w.parent_id=b.id
        ) select id from branch""", (stream_id,))]


def archived_ids(con):
    """Archived workstreams plus every descendant; archiving a parent hides its branch."""
    return {row[0] for row in con.execute("""with recursive branch(id) as (
        select id from workstreams where archived=1 union
        select w.id from workstreams w join branch b on w.parent_id=b.id) select id from branch""")}


def decode(row):
    if row is None:
        raise KeyError("Document not found")
    result = dict(row)
    if "body_json" in result:
        result["body"] = json.loads(result.pop("body_json")) if result["body_json"] else richdoc.from_markdown(result.get("text", ""))
    return result


def stream_list():
    with db.connect() as con:
        hidden = archived_ids(con)
        return [{**dict(row), "archived_effective": row["id"] in hidden}
                for row in con.execute("select * from workstreams order by created_at,id")]


def create_stream(name, parent_id=None):
    name = checked_text(name, 200, required=True)
    with db.connect() as con:
        con.execute("begin immediate")
        if parent_id:
            require_stream(con, parent_id)
        key, now = uuid.uuid4().hex, time.time()
        con.execute("insert into workstreams(id,name,parent_id,created_at,updated_at) values(?,?,?,?,?)", (key, name, parent_id, now, now))
        return dict(con.execute("select * from workstreams where id=?", (key,)).fetchone())


def checked_text(value, limit, required=False):
    if not isinstance(value, str) or len(value) > limit or required and not value.strip():
        raise ValueError("Invalid text length")
    return value.strip() if required else value


def update_stream(key, revision, fields):
    allowed = {"name", "parent_id", "archived", "status", "explanation", "summary"}
    if set(fields) - allowed:
        raise ValueError("Unsupported workstream fields")
    with db.connect() as con:
        con.execute("begin immediate")
        current = decode(con.execute("select * from workstreams where id=?", (key,)).fetchone())
        if current["revision"] != revision:
            raise Conflict(current)
        if key == "other" and any(field in fields and fields[field] != current[field] for field in ("name", "parent_id", "archived")):
            raise ValueError("Other cannot be renamed, moved or archived")
        if "parent_id" in fields and fields["parent_id"] is not None:
            require_stream(con, fields["parent_id"])
            if fields["parent_id"] in descendants(con, key):
                raise ValueError("A workstream cannot be its own ancestor")
        for field in ("name", "explanation", "summary"):
            if field in fields:
                fields[field] = checked_text(fields[field], 200 if field == "name" else 40002 if field == "summary" else 20000, field == "name")
        if "status" in fields:
            fields["status"] = checked_text(fields["status"], 400, required=True)
        if "archived" in fields and type(fields["archived"]) is not bool:
            raise ValueError("Invalid archive state")
        # Authored summaries (including explicit clearing) are initialized permanently.
        # Status remains editable, but the next automatic job may replace it.
        if set(fields) & {'summary', 'explanation'}:
            fields['summary_initialized'] = 1
            con.execute('update overview_jobs set refresh_summary=0 where workstream_id=?', (key,))
        fields['overview_manual'] = '[]'
        if 'parent_id' in fields and fields['parent_id'] != current['parent_id']:
            from . import overview
            if current['parent_id']:
                overview.queue(con, current['parent_id'])
            overview.queue(con, fields['parent_id'] or key)
        fields.update(revision=revision + 1, updated_at=time.time())
        con.execute("update workstreams set " + ",".join(f"{field}=?" for field in fields) + " where id=?", (*fields.values(), key))
        return decode(con.execute("select * from workstreams where id=?", (key,)).fetchone())


def read_page(key):
    with db.connect() as con:
        return decode(con.execute("select * from note_pages where id=?", (key,)).fetchone())


def create_page(title, stream_id, body, deliverable=False, presentation=False):
    title = checked_text(title, 500, True)
    # A Document is a deliverable Note page; classification is set atomically at creation.
    if not isinstance(deliverable, bool) or not isinstance(presentation, bool):
        raise ValueError('Deliverable must be a boolean')
    deliverable = deliverable or presentation
    richdoc.validate(body)
    key, now = uuid.uuid4().hex, time.time()
    with db.connect() as con:
        con.execute("begin immediate")
        require_stream(con, stream_id)
        from . import context_refs
        context_refs.validate_links(con, body)
        con.execute("insert into note_pages(id,title,body_json,workstream_id,deliverable,presentation,created_at,updated_at) values(?,?,?,?,?,?,?,?)",
                    (key, title, json.dumps(body), stream_id, int(deliverable), int(presentation), now, now))
        con.execute('update note_pages set workstream_manual=? where id=?', (int(stream_id != 'other'), key))
        context_refs.replace_index(con, 'page:' + key, body)
        return decode(con.execute("select * from note_pages where id=?", (key,)).fetchone())


def update_page(key, revision, fields):
    if set(fields) - {"title", "body", "workstream_id", "pinned", "pin_order", "deliverable", "presentation"}:
        raise ValueError("Unsupported page fields")
    if "body" in fields:
        richdoc.validate(fields["body"])
        fields["body_json"] = json.dumps(fields.pop("body"))
    if "title" in fields:
        fields["title"] = checked_text(fields["title"], 500, True)
    for field in ("pinned", "deliverable", "presentation"):
        if field in fields and type(fields[field]) is not bool:
            raise ValueError(f"Invalid {field} state")
    if "pin_order" in fields and (type(fields["pin_order"]) is not int or not 0 <= fields["pin_order"] <= 100000):
        raise ValueError("Invalid pin order")
    with db.connect() as con:
        con.execute("begin immediate")
        current = decode(con.execute("select * from note_pages where id=?", (key,)).fetchone())
        if current["revision"] != revision:
            raise Conflict(current)
        from . import context_refs
        body = json.loads(fields['body_json']) if 'body_json' in fields else current['body']
        context_refs.validate_links(con, body, current['body'])
        if "workstream_id" in fields:
            require_stream(con, fields["workstream_id"])
            if fields['workstream_id'] != current['workstream_id']:
                from . import overview
                overview.queue(con, current['workstream_id'])
                overview.queue(con, fields['workstream_id'])
                fields['workstream_manual'] = 1
        fields.update(revision=revision + 1, updated_at=time.time())
        # A saved revision ends any unsaved-editing lease guarding agent applies.
        con.execute('update page_editor_activity set until=0 where page_id=?', (key,))
        con.execute("update note_pages set " + ",".join(f"{field}=?" for field in fields) + " where id=?", (*fields.values(), key))
        context_refs.replace_index(con, 'page:' + key, body)
        return decode(con.execute("select * from note_pages where id=?", (key,)).fetchone())


def note_row(con, mid, nid):
    from . import meeting_document
    return meeting_document.alias(con, mid, nid)


def read_note(mid, nid):
    with db.connect() as con:
        return note_row(con, mid, nid)


def update_note(mid, nid, revision, body, stream_id):
    from . import meeting_document
    return meeting_document.edit_alias(mid, nid, revision, body, stream_id)


def assign_meeting(mid, revision, stream_id):
    with db.connect() as con:
        con.execute("begin immediate")
        current = decode(con.execute("select * from meetings where id=?", (mid,)).fetchone())
        if current["revision"] != revision:
            raise Conflict(current)
        require_stream(con, stream_id)
        from . import overview
        if current['status'] == 'done':
            overview.queue(con, current['workstream_id'] or 'other')
            overview.queue(con, stream_id)
        con.execute("update meetings set workstream_id=?,workstream_manual=1,revision=revision+1 where id=?", (stream_id, mid))
        con.execute("update overview_sources set workstream_id=? where id in (select 'note:' || meeting_id || ':' || id from meeting_note_aliases where meeting_id=? and workstream_id is null)", (stream_id, mid))
        con.execute("update overview_sources set workstream_id=? where id=?", (stream_id, 'document:' + mid))
        changed = con.execute("update todos set workstream_id=? where meeting_id=? and workstream_manual=0", (stream_id, mid)).rowcount
        if changed:
            db._bump_todo_version(con)
        return decode(con.execute("select * from meetings where id=?", (mid,)).fetchone())


def contents(stream_id):
    with db.connect() as con:
        con.execute("begin")
        ids = descendants(con, stream_id)
        marks = ",".join("?" for _ in ids)
        stream = decode(con.execute("select * from workstreams where id=?", (stream_id,)).fetchone())
        pages = [decode(row) for row in con.execute(f"select p.*,w.name as workstream_name from note_pages p join workstreams w on w.id=p.workstream_id where p.workstream_id in ({marks}) order by pinned desc,pin_order,updated_at desc", ids)]
        meetings = [dict(row) for row in con.execute(f"select m.*,w.name as workstream_name from meetings m join workstreams w on w.id=m.workstream_id where m.workstream_id in ({marks}) and m.status != 'deleted' order by coalesce(m.rec_started_at,m.start_ts,m.created_at) desc", ids)]
        for meeting in meetings:
            # Revision-zero documents were materialized by migration, not authored then.
            stamps = [row[0] for row in con.execute('''select max(created_at,updated_at) from meeting_documents
                where meeting_id=? and revision>0
                union all select coalesce(updated_at,created_at) from notes where meeting_id=?
                union all select max(created_at,coalesce(updated_at,created_at)) from summaries where meeting_id=?''',
                (meeting['id'], meeting['id'], meeting['id'])) if row[0] is not None]
            meeting['notes_updated_at'] = max(stamps) if stamps else (meeting['rec_started_at'] or meeting['start_ts'] or meeting['created_at'])
        from . import meeting_document
        notes = []
        for row in con.execute('select id,meeting_id from meeting_note_aliases order by created_at desc').fetchall():
            note = meeting_document.alias(con, row['meeting_id'], row['id'])
            if note['effective_workstream_id'] in ids:
                notes.append(note)
        return {"workstream": stream, "descendant_ids": ids, "pages": pages, "meetings": meetings, "notes": notes}


def update_summary(mid, source, revision, markdown):
    from .summary_clean import clean_summary
    markdown = clean_summary(checked_text(markdown, 200000))
    with db.connect() as con:
        con.execute('begin immediate')
        current = decode(con.execute('select * from summaries where meeting_id=? and source=?', (mid, source)).fetchone())
        if current['revision'] != revision:
            raise Conflict({**current, 'markdown': clean_summary(current['markdown'])})
        from . import meeting_document
        meeting_document.retain_source(con, mid, 'summary', current)
        meeting_document.retain_source(con, mid, 'summary', {'source': source, 'markdown': markdown, 'kind': 'manual_edit'})
        con.execute('update summaries set markdown=?,revision=revision+1,updated_at=? where meeting_id=? and source=?', (markdown, time.time(), mid, source))
        return decode(con.execute('select * from summaries where meeting_id=? and source=?', (mid, source)).fetchone())


def export_page(page):
    # Stable IDs alone determine paths; titles cannot escape the local export directory.
    directory = db.config.DATA_DIR / "note_pages"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (page["id"] + ".md")
    asset_paths = export_assets(directory, page["body"])
    text = f"# {page['title'].replace(chr(10), ' ')}\n\n<!-- note-page:{page['id']} revision:{page['revision']} workstream:{page['workstream_id']} -->\n\n" + richdoc.to_markdown(page["body"], asset_paths=asset_paths) + "\n"
    # Endnotes, then Sources consulted last, from the same citation model as the UI.
    from . import chat_apply
    with db.connect() as con:
        sections = chat_apply.markdown_sections(con, 'page:' + page['id'])
    if sections:
        text += "\n" + sections + "\n"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text)
    temporary.chmod(0o600)
    temporary.replace(path)
    return path


def export_assets(directory, body):
    """Private copies beside the local export so `assets/<id>.<ext>` resolves; never staged elsewhere."""
    from . import assets
    ids = list(dict.fromkeys(assets.image_ids(body)))
    if not ids:
        return {}
    target = directory / "assets"
    target.mkdir(mode=0o700, exist_ok=True)
    if target.is_symlink() or not target.is_dir():
        raise ValueError("Unsafe export asset directory")
    paths = {}
    with db.connect() as con:
        for asset_id in ids:
            try:
                row, data = assets.read(con, asset_id)
            except (KeyError, ValueError, OSError):
                continue  # Missing bytes keep the reference; export never invents content.
            name = f"{row['id']}.{assets.MIMES[row['mime']]}"
            paths[asset_id] = "assets/" + name
            final = target / name
            if final.exists() and not final.is_symlink() and final.stat().st_size == len(data):
                continue
            temporary = target / (".tmp-" + uuid.uuid4().hex)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(temporary, final)
    return paths
