"""Local web app: recorder + notepad + meeting history. Binds to 127.0.0.1 only."""
import asyncio
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from .deadlines import validate_due_date

from . import audio_retention, calendar_insights, calendar_nova, calendar_sync, calendar_watch, config, db, live, pipeline, prep, slack_todos, summarize

from . import chat, chat_agent, chat_api, nova, richdoc, snow, workspace, workspace_api

log = logging.getLogger("mn")
SPCS = os.environ.get("MN_RUNTIME") == "spcs"
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app):
    from . import knowledge, task_plans, task_runs
    # The CLI initializes schema before serving. Recovery never replays work.
    task_plans.recover()
    task_runs.recover()
    prior_chat = getattr(app.state, 'chat_worker', None)
    if prior_chat and not prior_chat.stop(timeout=0):
        raise RuntimeError('Previous chat worker still stopping; refusing replacement')
    chat.transaction(chat.recover)
    chat_worker = chat_agent.Worker()
    app.state.chat_worker = chat_worker
    app.state.chat_shutdown_complete = False
    chat_worker.start()
    stop = threading.Event()
    worker = threading.Thread(target=task_plans.watch, args=(stop,), daemon=True)
    execution_worker = threading.Thread(target=task_runs.watch, args=(stop,), daemon=True)
    try:
        worker.start()
        execution_worker.start()
        knowledge.start_worker()
        yield
    finally:
        stop.set()
        app.state.chat_shutdown_complete = await asyncio.to_thread(chat_worker.stop)
        if not app.state.chat_shutdown_complete:
            log.error('Chat worker join timed out; shutdown is incomplete, no replacement allowed')
        await asyncio.to_thread(knowledge.stop_worker)
        await asyncio.to_thread(task_plans.recover)
        await asyncio.to_thread(task_runs.recover)
        await asyncio.to_thread(worker.join, 2)
        await asyncio.to_thread(execution_worker.join, 3)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.include_router(workspace_api.router)
app.include_router(chat_api.router)
from . import settings_api  # noqa: E402 - after app creation, like the routers above
app.include_router(settings_api.router)
from . import resolve_api  # noqa: E402
app.include_router(resolve_api.router)


from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    if request.url.path.startswith('/api/local-graph/'):
        # Validation input/error contexts can echo mistakenly supplied secrets.
        return JSONResponse({'detail': 'Invalid local graph request'}, status_code=422)
    return await request_validation_exception_handler(request, exc)


@app.middleware("http")
async def local_only(request: Request, call_next):
    # Block DNS-rebinding and cross-site requests from other web pages.
    port = config.load()["port"]
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
    # SPCS: the public endpoint host (behind Snowflake-auth ingress), e.g. MN_ALLOWED_HOSTS=abc-xyz.snowflakecomputing.app
    extra = {h.strip() for h in os.environ.get("MN_ALLOWED_HOSTS", "").split(",") if h.strip()}
    if request.headers.get("host") not in allowed | extra:
        return JSONResponse({"detail": "forbidden host"}, status_code=403)
    origin = request.headers.get("origin")
    if origin and origin not in {f"http://{host}" for host in allowed} | {f"https://{host}" for host in extra}:
        return JSONResponse({"detail": "forbidden origin"}, status_code=403)
    resp = await call_next(request)
    if request.url.path.startswith('/api/local-graph/resources/') and request.url.path.endswith('/access'):
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['Pragma'] = 'no-cache'
    if 'Content-Security-Policy' not in resp.headers:
        resp.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self' 'unsafe-inline'"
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
    workstream_id: str | None = Field(None, max_length=200)
    join: bool = False  # reserve launch until the notes page acknowledges readiness


class StartOpts(BaseModel):
    join: bool = False
    resume: bool = False  # explicit intent to continue a finished meeting's transcript


class CaptureRequest(BaseModel):
    url: str = Field(min_length=8, max_length=4000)
    target: str | None = Field(None, max_length=300)       # session name to open on the page
    passcode: str | None = Field(None, max_length=200)     # used once, never stored
    description: str | None = Field(None, max_length=5000)
    title: str | None = Field(None, max_length=300)
    force: bool = False   # capture again even if this URL + target already has a meeting


class CaptureRetry(BaseModel):
    passcode: str | None = Field(None, max_length=200)


class NotesReady(BaseModel):
    join_token: str = Field(min_length=1, max_length=128)


class Note(BaseModel):
    text: str = Field("", max_length=200000)
    body: dict | None = None

    @field_validator("body")
    @classmethod
    def valid_body(cls, value):
        return richdoc.validate(value) if value is not None else None


class Question(BaseModel):
    question: str


class TodoItem(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    title: str = Field("", max_length=2000)
    body: str = Field("", max_length=20000)
    done: bool = False
    in_progress: bool = False
    snoozed_until: float | None = None  # epoch seconds; hidden from the main list until then
    done_at: float | None = None        # when it was checked off (sorts the Completed section)
    workstream_id: str | None = None
    due_date: str | None = None

    model_config = {"allow_inf_nan": False}

    @field_validator("due_date", mode="before")
    @classmethod
    def valid_due_date(cls, value):
        return validate_due_date(value)


class TodoDoc(BaseModel):
    base_version: int | None = None  # version this tab last loaded/saved; stale saves get a 409
    items: list[TodoItem] = Field(max_length=2000)


def _must(mid):
    m = db.get_meeting(mid)
    if not m or m["status"] == "deleted":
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


@app.get("/files/{name}")
def resource_file(name: str):
    from . import resource_files
    p = resource_files.resolve(name)
    if not p:
        raise HTTPException(404)
    # Sandbox: an attached HTML file renders but cannot script the app origin/API.
    return FileResponse(p, headers={"Content-Security-Policy": "sandbox; default-src 'self' data: 'unsafe-inline'",
                                    "Cache-Control": "no-cache"})


@app.get("/api/state")
def state():
    presented = {'hidden_upcoming': []}
    try:
        from . import upcoming
        presented = upcoming.presentation(upcoming.current())
        events = presented['upcoming']
        cal_error = None
        if not config.load()["ics_url"] and not calendar_sync.SNAPSHOT.exists():
            cal_error = "Calendar not connected yet: run `mn calendar-login` once."
    except Exception as e:
        events, cal_error = [], f"Calendar fetch failed: {e}"
    return {"recording": pipeline.recorder.active, "recorder": pipeline.recorder.status(), "upcoming": events,
            "hidden_upcoming": presented['hidden_upcoming'],
            "calendar_error": cal_error, "meetings": db.list_meetings(100)}


@app.get("/api/calendar/insights")
def calendar_insight_status():
    return calendar_insights.current()


@app.post("/api/meetings")
def new_meeting(body: NewMeeting):
    try:
        mid = db.create_meeting(body.title, body.start_ts or time.time(),
                                body.end_ts, body.cal_uid, body.attendees, body.location,
                                workstream_id=body.workstream_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    token = _start(mid, body.join) if body.start_recording else None
    return {"id": mid, **({"join_token": token} if token else {})}


@app.get("/api/meetings/{mid}/live")
async def live_stream(mid: str, after: int = -1):
    """Server-Sent Events: live transcript while recording.

    Each event: {"committed": [segments with idx > after], "provisional": [...], "recording": bool}.
    Sent only when something changed; ends shortly after the recording stops.
    """
    _must(mid)

    async def events():
        last_idx, last_ver, idle = after, None, 0
        while True:
            sess = live.get(mid)
            new = [s for s in db.get_segments(mid, "live") if s["idx"] > last_idx]
            ver = (sess.version if sess else None, len(new))
            if new or ver != last_ver:
                if new:
                    last_idx = new[-1]["idx"]
                payload = {"committed": new, "provisional": sess.provisional() if sess else [],
                           "recording": pipeline.recorder.active == mid}
                yield f"data: {json.dumps(payload)}\n\n"
                last_ver = ver
            idle = idle + 1 if not sess else 0
            if idle > 5:  # recording over and nothing more to send
                yield "event: end\ndata: {}\n\n"
                return
            await asyncio.sleep(1)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/meetings/{mid}")
def meeting(mid: str):
    m = _must(mid)
    recording = pipeline.recorder.active == mid
    segs = db.get_segments(mid, "live") if recording else db.get_segments(mid)
    from . import postmeeting
    return {"transcript_capabilities": postmeeting.capabilities(), "meeting": m, "notes": db.get_notes(mid), "document": db.get_meeting_document(mid), "segments": segs, "live": recording,
            "audio_available": audio_retention.audio_available(m),
            "summaries": db.get_summaries(mid), "recording": pipeline.recorder.active == mid,
            "recorder": pipeline.recorder.status(),
            "folder": str(config.meeting_dir(mid)), "my_names": config.load()["my_names"],
            "join_url": calendar_watch.join_url(m["location"])}


class PrepEdit(BaseModel):
    bullets: str = Field(max_length=4000)


def _prep_event(mid):
    """Calendar event for a meeting (from the snapshot), or None for ad-hoc meetings."""
    m = _must(mid)
    if not m["cal_uid"]:
        return m, None
    return m, prep.event(m["cal_uid"])


@app.get("/api/meetings/{mid}/prep")
def get_prep(mid: str):
    m = _must(mid)
    p = prep.get(m["cal_uid"]) if m["cal_uid"] else None
    return {"prep": p, "available": bool(m["cal_uid"]), "signed_in": prep.signed_in()}


@app.post("/api/meetings/{mid}/prep")
def build_prep(mid: str, signin: bool = False):
    """(Re)build the Background. signin=true may open the Snowflake SSO browser (user clicked)."""
    m, ev = _prep_event(mid)
    if not ev:
        raise HTTPException(409, "This meeting isn't on the calendar (or is too far in the past).")
    threading.Thread(target=prep.build, args=(ev, signin), daemon=True).start()
    return {"started": True}


@app.put("/api/meetings/{mid}/prep")
def edit_prep(mid: str, body: PrepEdit):
    m = _must(mid)
    if not m["cal_uid"]:
        raise HTTPException(409, "No calendar event for this meeting.")
    prep.save_edit(m["cal_uid"], body.bullets)
    return {"ok": True}


def _start(mid, join=False):
    """Start recording; joining waits for the client to render the notes editor."""
    try:
        pipeline.recorder.start(mid)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    if join:
        return calendar_watch.pending_join(mid, calendar_watch.join_url((db.get_meeting(mid) or {}).get("location")))


@app.post("/api/meetings/{mid}/start")
def start(mid: str, opts: StartOpts | None = None):
    opts = opts or StartOpts()
    m = _must(mid)
    if m.get("status") in ("done", "error") and not opts.resume and m.get("audio_deleted_at") is None:
        raise HTTPException(409, "This meeting has finished; use Resume recording to continue its transcript.")
    token = _start(mid, opts.join)
    return {"ok": True, **({"join_token": token} if token else {})}


@app.post("/api/meetings/{mid}/notes-ready")
def notes_ready(mid: str, body: NotesReady):
    _must(mid)
    try:
        joined = calendar_watch.join_notes_ready(mid, body.join_token)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        # The notes and recording remain available even if macOS rejects the launch.
        log.exception("meeting launch failed")
        raise HTTPException(502, "Could not launch meeting; notes and recording are preserved.") from e
    return {"ok": True, "joined": joined}


@app.post("/api/meetings/{mid}/stop")
def stop(mid: str):
    if pipeline.recorder.active != mid:
        raise HTTPException(409, "not recording this meeting")
    pipeline.recorder.stop()
    return {"ok": True}


@app.post("/api/meetings/{mid}/read")
def mark_read(mid: str):
    _must(mid)
    db.update_meeting(mid, unread=0)
    return {"ok": True}


@app.delete("/api/meetings/{mid}")
def delete_meeting(mid: str):
    """Remove a meeting from the app. Its folder (audio, exports) moves to the macOS Trash."""
    with pipeline.recorder.lock:
        m = _must(mid)
        if m["status"] in ("recording", "processing", "capturing") or pipeline.recorder.active == mid:
            raise HTTPException(409, "This meeting is recording or processing; stop it first.")
        db.delete_meeting(mid)
    trashed = _trash(config.meeting_dir(mid))
    log.info("deleted meeting %s (folder trashed: %s)", mid, trashed)
    return {"ok": True, "trashed": trashed}


def _trash(path):
    """Move a meeting folder to ~/.Trash (recoverable) instead of unlinking it."""
    import shutil
    if not path.exists():
        return False
    trash = Path.home() / ".Trash"
    trash.mkdir(exist_ok=True)
    dest = trash / f"MeetingNotes-{path.name}"
    n = 1
    while dest.exists():
        n += 1
        dest = trash / f"MeetingNotes-{path.name}-{n}"
    shutil.move(str(path), str(dest))
    return True


@app.post("/api/capture-url")
def capture_url(body: CaptureRequest):
    from . import url_capture
    try:
        return url_capture.submit(body.url, target=body.target, passcode=body.passcode,
                                  description=body.description, title=body.title, force=body.force)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/capture/{mid}/retry")
def capture_retry(mid: str, body: CaptureRetry | None = None):
    from . import url_capture
    try:
        return url_capture.retry(mid, passcode=body.passcode if body else None)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/capture")
def capture_list():
    from . import url_capture
    return {"jobs": url_capture.list_jobs()}


@app.get("/api/capture/{key}")
def capture_status(key: str):
    from . import url_capture
    s = url_capture.status(key)
    if not s:
        raise HTTPException(404, "capture not found")
    return s


@app.post("/api/meetings/{mid}/notes")
def note(mid: str, body: Note):
    m = _must(mid)
    base = m["rec_started_at"] or time.time()
    try:
        text = richdoc.to_markdown(body.body) if body.body is not None else body.text.strip()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    from . import meeting_document
    nid = meeting_document.add(mid, text, max(0.0, time.time() - base), body.body)
    if m["status"] == "done":
        db.reindex(mid)
        summarize.export_markdown(mid)
    return workspace.read_note(mid, nid)


@app.post("/api/meetings/{mid}/reprocess")
def reprocess(mid: str):
    with pipeline.recorder.lock:
        m = _must(mid)
        if m["status"] in ("recording", "processing", "capturing") or pipeline.recorder.active == mid:
            raise HTTPException(409, "This meeting is recording or processing.")
        if not audio_retention.audio_available(m):
            raise HTTPException(409, "Recording audio expired or is missing. Transcript and notes are preserved.")
        # Reserve before enqueue so retention cannot select this meeting in between.
        db.update_meeting(mid, status="processing", progress="Queued")
        pipeline.jobs.put(("process", mid))
    return {"ok": True}


class SpeakerName(BaseModel):
    cluster: str = Field(max_length=40)
    name: str = Field(default="", max_length=120)


class MicOwner(BaseModel):
    owner: str = Field(pattern="^(me|room|auto)$")


def _idle_done(mid):
    m = _must(mid)
    if m["status"] != "done" or pipeline.recorder.active == mid:
        raise HTTPException(409, "Speakers can be changed once the meeting has finished processing.")
    return m


@app.get("/api/meetings/{mid}/speakers")
def meeting_speakers(mid: str):
    m = _must(mid)
    from . import attribution
    return {"mic_owner": m.get("mic_override") or m.get("mic_owner"), "mic_reason": m.get("mic_reason"),
            "mic_override": m.get("mic_override"), "speakers": attribution.speakers_for(mid),
            # Invitees and remembered voices are autocomplete hints only, never auto-assigned.
            "name_hints": sorted({n.strip() for n in (m.get("attendees") or "").split(",") if n.strip() and "@" not in n}
                                 | {v["name"] for v in attribution.voices()})[:80]}


@app.post("/api/meetings/{mid}/speakers")
def rename_speaker(mid: str, body: SpeakerName):
    _idle_done(mid)
    from . import attribution
    try:
        attribution.name_speaker(mid, body.cluster, body.name)
    except KeyError:
        raise HTTPException(404, "Unknown speaker")
    pipeline.jobs.put(("speakers", mid))
    return {"ok": True}


@app.post("/api/meetings/{mid}/mic")
def mic_owner(mid: str, body: MicOwner):
    m = _idle_done(mid)
    override = None if body.owner == "auto" else body.owner
    db.update_meeting(mid, mic_override=override)
    # Going to "room" needs the mic track split into voices; "me" only relabels.
    before = m.get("mic_override") or m.get("mic_owner")
    after = override or m.get("mic_owner")
    pipeline.jobs.put(("speakers_split" if before != after else "speakers", mid))
    return {"ok": True}


@app.get("/api/voices")
def list_voices():
    from . import attribution
    return {"voices": attribution.voices()}


@app.delete("/api/voices/{name}")
def delete_voice(name: str):
    from . import attribution
    attribution.forget_voice(name)
    return {"ok": True}


@app.post("/api/meetings/{mid}/zoom")
def zoom(mid: str):
    m = _must(mid)
    if m['status'] != 'done' or pipeline.recorder.active == mid:
        raise HTTPException(409, 'Post-meeting transcripts require a completed, idle meeting.')
    pipeline.jobs.put(("zoom", mid))
    return {"ok": True}


@app.post("/api/meetings/{mid}/ask")
def ask(mid: str, body: Question):
    _must(mid)
    return {"answer": summarize.ask(mid, body.question)}


@app.get('/api/transcripts/capabilities')
def transcript_capabilities():
    from . import postmeeting
    return postmeeting.capabilities()


@app.get("/api/search")
def search(q: str):
    from . import search_index
    return search_index.query(q, 30)


@app.get('/api/snowflake/session')
def snowflake_session():
    return snow.session_status()


@app.post('/api/snowflake/signin')
def snowflake_signin():
    return snow.start_signin()


@app.get('/api/signin/status')
def signin_status():
    from . import integrations, llm
    snowflake = snow.session_status()
    if not llm.uses_snowflake():
        # Nothing configured needs Snowflake: don't ask the user to sign in to it.
        snowflake = {"status": "signed_in", "not_needed": True}
    return {"snowflake": snowflake, **integrations.signin_status()}


@app.post('/api/signin/{service}')
def service_signin(service: str):
    from . import integrations
    if service not in integrations.SERVICES:
        raise HTTPException(404, 'unsupported sign-in service')
    return integrations.start_signin(service)


@app.get("/api/todos")
def todos():
    return {**db.todo_snapshot(), "slack_poll": slack_todos.status()}


def _export_todos():
    lines = ["# TODO", ""]
    from . import workspace
    with db.connect() as con:
        hidden = workspace.archived_ids(con)
    for t in db.list_todos("active"):
        if t.get("workstream_id") in hidden:
            continue
        lines.append(f"- [{'x' if t['done'] else ' '}] {t['title']}"
                     + (" (in progress)" if t.get("in_progress") and not t["done"] else "")
                     + (f" (due {t['due_date']})" if t.get("due_date") else "")
                     + (f" (snoozed until {time.strftime('%b %d', time.localtime(t['snoozed_until']))})"
                        if (t.get("snoozed_until") or 0) > time.time() else ""))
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
        return JSONResponse(status_code=409, content={"conflict": True, **db.todo_snapshot()})
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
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
    prep.init()
    pipeline.recover()
    from . import url_capture
    url_capture.recover()
    threading.Thread(target=pipeline.worker, daemon=True).start()
    if not SPCS:  # no microphone/screen capture in a container
        threading.Thread(target=pipeline.recorder.monitor, daemon=True).start()
    threading.Thread(target=calendar_watch.watch, daemon=True).start()
    threading.Thread(target=calendar_nova.watch, daemon=True).start()
    threading.Thread(target=prep.watch, daemon=True).start()
    from . import search_index
    threading.Thread(target=search_index.watch, daemon=True).start()
    host = os.environ.get("MN_BIND_HOST", "127.0.0.1")
    log.info("Meeting Notes on http://%s:%s", host, cfg["port"])
    from . import notify
    notify.startup()
    uvicorn.run(app, host=host, port=cfg["port"], log_level="warning")
    notify.shutdown()
    pipeline.recorder.shutdown()


if __name__ == "__main__":
    main()
