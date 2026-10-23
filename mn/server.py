"""Local web app: recorder + notepad + meeting history. Binds to 127.0.0.1 only."""
import logging
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import calendar_cloud, calendar_sync, calendar_watch, config, db, pipeline, summarize

log = logging.getLogger("mn")
STATIC = Path(__file__).parent / "static"
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def local_only(request: Request, call_next):
    # Block DNS-rebinding and cross-site requests from other web pages.
    port = config.load()["port"]
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if request.headers.get("host") not in allowed:
        return JSONResponse({"detail": "forbidden host"}, status_code=403)
    origin = request.headers.get("origin")
    if request.method != "GET" and origin and origin.removeprefix("http://") not in allowed:
        return JSONResponse({"detail": "forbidden origin"}, status_code=403)
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


class NewMeeting(BaseModel):
    title: str = ""  # blank -> placeholder, replaced by a generated title after the summary
    start_recording: bool = True
    cal_uid: str | None = None
    start_ts: float | None = None
    end_ts: float | None = None
    attendees: str = ""
    location: str = ""
    join: bool = False  # also launch the meeting link, if the invite has one


class StartOpts(BaseModel):
    join: bool = False


class Note(BaseModel):
    text: str


class Question(BaseModel):
    question: str


class TodoItem(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    title: str = Field("", max_length=2000)
    body: str = Field("", max_length=20000)
    done: bool = False


class TodoDoc(BaseModel):
    base_version: int | None = None  # version this tab last loaded/saved; stale saves get a 409
    items: list[TodoItem] = Field(max_length=2000)


def _must(mid):
    m = db.get_meeting(mid)
    if not m:
        raise HTTPException(404, "meeting not found")
    return m


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/static/{name}")
def static(name: str):
    p = (STATIC / name).resolve()
    if p.parent != STATIC.resolve() or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, headers={"Cache-Control": "no-cache"})


@app.get("/api/state")
def state():
    try:
        events = calendar_watch.upcoming()
        cal_error = None
        if not config.load()["ics_url"] and not calendar_sync.SNAPSHOT.exists():
            cal_error = "Calendar not synced yet: the hourly CoCo Desktop automation \"Meeting Notes calendar sync\" hasn't run."
    except Exception as e:
        events, cal_error = [], f"Calendar fetch failed: {e}"
    return {"recording": pipeline.recorder.active, "recorder": pipeline.recorder.status(), "upcoming": events,
            "calendar_error": cal_error, "meetings": db.list_meetings(100)}


@app.post("/api/meetings")
def new_meeting(body: NewMeeting):
    mid = db.create_meeting(body.title, body.start_ts or time.time(),
                            body.end_ts, body.cal_uid, body.attendees, body.location)
    if body.start_recording:
        _start(mid, body.join)
    return {"id": mid}


@app.get("/api/meetings/{mid}")
def meeting(mid: str):
    m = _must(mid)
    return {"meeting": m, "notes": db.get_notes(mid), "segments": db.get_segments(mid),
            "summaries": db.get_summaries(mid), "recording": pipeline.recorder.active == mid,
            "recorder": pipeline.recorder.status(),
            "folder": str(config.meeting_dir(mid)), "my_names": config.load()["my_names"],
            "join_url": calendar_watch.join_url(m["location"])}


def _start(mid, join=False):
    """Start recording; with join, also launch the meeting's video link (Zoom/Meet/Teams/Webex only)."""
    try:
        pipeline.recorder.start(mid)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    if join:
        calendar_watch.open_join(calendar_watch.join_url((db.get_meeting(mid) or {}).get("location")))


@app.post("/api/meetings/{mid}/start")
def start(mid: str, opts: StartOpts | None = None):
    _must(mid)
    _start(mid, (opts or StartOpts()).join)
    return {"ok": True}


@app.post("/api/meetings/{mid}/stop")
def stop(mid: str):
    if pipeline.recorder.active != mid:
        raise HTTPException(409, "not recording this meeting")
    pipeline.recorder.stop()
    return {"ok": True}


@app.post("/api/meetings/{mid}/notes")
def note(mid: str, body: Note):
    m = _must(mid)
    base = m["rec_started_at"] or time.time()
    nid = db.add_note(mid, body.text.strip(), max(0.0, time.time() - base))
    if m["status"] == "done":
        db.reindex(mid)
        summarize.export_markdown(mid)
    return {"id": nid}


@app.post("/api/meetings/{mid}/reprocess")
def reprocess(mid: str):
    _must(mid)
    pipeline.jobs.put(("process", mid))
    return {"ok": True}


@app.post("/api/meetings/{mid}/zoom")
def zoom(mid: str):
    _must(mid)
    pipeline.jobs.put(("zoom", mid))
    return {"ok": True}


@app.post("/api/meetings/{mid}/ask")
def ask(mid: str, body: Question):
    _must(mid)
    return {"answer": summarize.ask(mid, body.question)}


@app.get("/api/search")
def search(q: str):
    return db.search(q, 30)


@app.get("/api/todos")
def todos():
    return {"items": db.list_todos("active"), "suggested": db.list_todos("suggested"), "version": db.todo_version()}


def _export_todos():
    lines = ["# TODO", ""]
    for t in db.list_todos("active"):
        lines.append(f"- [{'x' if t['done'] else ' '}] {t['title']}")
        lines += [f"  {b}" for b in t["body"].splitlines() if b.strip()]
    p = config.DATA_DIR / "todos.md"
    p.write_text("\n".join(lines) + "\n")
    p.chmod(0o600)


@app.put("/api/todos")
def save_todos(doc: TodoDoc):
    try:
        version = db.save_todos([i.model_dump() for i in doc.items], doc.base_version)
    except db.TodoConflict as e:
        # Another tab saved first: hand back the latest list so this tab can merge its edits.
        return JSONResponse(status_code=409, content={"conflict": True, "version": e.version,
                                                      "items": db.list_todos("active")})
    _export_todos()
    return {"ok": True, "version": version}


@app.post("/api/todos/{tid}/{action}")
def todo_action(tid: str, action: str):
    if action not in ("accept", "dismiss"):
        raise HTTPException(404)
    version = db.set_todo_status(tid, "active" if action == "accept" else "dismissed")
    if version is None:
        raise HTTPException(404, "suggestion not found")
    _export_todos()
    return {"ok": True, "version": version}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("snowflake").setLevel(logging.WARNING)
    cfg = config.load()
    db.init()
    pipeline.recover()
    threading.Thread(target=pipeline.worker, daemon=True).start()
    threading.Thread(target=pipeline.recorder.monitor, daemon=True).start()
    threading.Thread(target=calendar_watch.watch, daemon=True).start()
    threading.Thread(target=calendar_cloud.watch, daemon=True).start()
    log.info("Meeting Notes on http://127.0.0.1:%s", cfg["port"])
    uvicorn.run(app, host="127.0.0.1", port=cfg["port"], log_level="warning")
    pipeline.recorder.shutdown()


if __name__ == "__main__":
    main()
