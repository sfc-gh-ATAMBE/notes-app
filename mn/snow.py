"""Snowflake access: Cortex AI_COMPLETE for summaries/Q&A and Snowhouse Zoom transcripts.

Nothing is persisted in Snowflake. Transcript text is sent only as server-side bind
parameters (qmark style), so it does not appear in query text / query history.
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import snowflake.connector

from . import config

snowflake.connector.paramstyle = "qmark"

_lock = threading.Lock()
_connect_lock = threading.Lock()
_signin_lock = threading.Lock()
_signin_status = 'idle'
_query_lock = threading.Lock()
_priority_lock = threading.Lock()
_priority_waiters = 0  # User-facing callers (chat) waiting for the slot; background work yields.
_conns = {}


def _conn(role):
    cfg = config.load()
    # Connection establishment may wait on a browser. Never hold the state lock
    # during it: background Slack/session polling must remain responsive.
    with _connect_lock:
        with _lock:
            c = _conns.get(role)
        if c is None or c.is_closed():
            # Inside SPCS the service gets an OAuth token file instead of a named connection.
            spcs = Path("/snowflake/session/token")
            auth = (dict(host=os.environ["SNOWFLAKE_HOST"], account=os.environ["SNOWFLAKE_ACCOUNT"],
                         authenticator="oauth", token=spcs.read_text())
                    if spcs.exists() else dict(connection_name=cfg["snowflake_connection"]))
            c = snowflake.connector.connect(
                **auth,
                # Empty role/warehouse fall back to the connection's own defaults.
                **{k: v for k, v in (("role", role), ("warehouse", cfg["snowflake_warehouse"])) if v},
                client_store_temporary_credential=True,
                session_parameters={"QUERY_TAG": "meeting-notes"},
            )
            with _lock:
                _conns[role] = c
        return c


def _query(role, sql, params=()):
    cur = _conn(role).cursor()
    try:
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        cur.close()


class QueryBusy(TimeoutError):
    """The bounded existing-session query slot is occupied."""


class SessionRequired(RuntimeError):
    """Background work must wait for an interactively opened Snowflake session."""


def has_session():
    with _lock:
        conn = _conns.get(config.load()["snowflake_role"])
        return conn is not None and not conn.is_closed()


def session_status():
    if has_session():
        return {"status": "signed_in"}
    with _signin_lock:
        return {"status": 'idle' if _signin_status == 'signed_in' else _signin_status}


def start_signin():
    """Explicit local UI action only; opens the configured connection, sends no content."""
    global _signin_status
    if has_session():
        return {"status": "signed_in"}
    with _signin_lock:
        if _signin_status == 'signing_in':
            return {"status": _signin_status}
        _signin_status = 'signing_in'
    def connect():
        global _signin_status
        try:
            _conn(config.load()["snowflake_role"])
            status = 'signed_in'
        except Exception:
            # Never expose connector diagnostics, credentials, or account details.
            status = 'error'
        with _signin_lock:
            _signin_status = status
    try:
        threading.Thread(target=connect, daemon=True).start()
    except Exception:
        with _signin_lock:
            _signin_status = 'error'
    return session_status()


def complete_existing(prompt: str, model: str | None = None, max_tokens: int = 8192,
                      *, timeout: int | None = None, slot_wait: float | None = None, priority=False) -> str:
    try:
        return complete(prompt, model, max_tokens, existing_session_only=True, timeout=timeout,
                        slot_wait=slot_wait, priority=priority)
    except snowflake.connector.Error as exc:
        if str(getattr(exc, 'sqlstate', '')).startswith(('08', '28')) or getattr(exc, 'errno', None) in (390110, 390111, 390112, 390114):
            with _lock:
                _conns.pop(config.load()['snowflake_role'], None)
            raise SessionRequired('Sign in to Snowflake to resume background updates.') from exc
        raise


def complete(prompt: str, model: str | None = None, max_tokens: int = 8192,
             *, existing_session_only=False, timeout=None, slot_wait=None, priority=False) -> str:
    cfg = config.load()
    if existing_session_only:
        with _lock:
            conn = _conns.get(cfg["snowflake_role"])
            if conn is None or conn.is_closed():
                raise SessionRequired("Sign in to Snowflake to enable Slack suggestions.")
        query = lambda role, sql, params: _query_existing(conn, sql, params, timeout=timeout,
                                                                slot_wait=slot_wait, priority=priority)
    else:
        query = _query
    rows = query(
        cfg["snowflake_role"],
        "select AI_COMPLETE(model => ?, prompt => ?, model_parameters => parse_json(?))",
        (model or cfg["llm_model"], prompt, f'{{"temperature": 0.2, "max_tokens": {max_tokens}}}'),
    )
    out = rows[0][0]
    # AI_COMPLETE with model_parameters returns a JSON-encoded string.
    if isinstance(out, str) and out.startswith('"'):
        out = json.loads(out)
    return out


def _query_existing(conn, sql, params, *, timeout=None, slot_wait=None, priority=False):
    # Never reconnect here: even an expired session must fail without opening an SSO browser.
    # Background jobs give up quickly (5s); user-facing work like summaries may wait longer.
    # Priority callers (interactive chat) jump the queue: a background caller that wins the
    # lock while one is waiting hands it back instead of running.
    global _priority_waiters
    wait = slot_wait if slot_wait is not None else (min(timeout, 5) if timeout is not None else 5)
    if priority:
        with _priority_lock:
            _priority_waiters += 1
        try:
            acquired = _query_lock.acquire(timeout=wait)
        finally:
            with _priority_lock:
                _priority_waiters -= 1
        if not acquired:
            raise QueryBusy('Existing-session query slot is busy')
    else:
        if not _query_lock.acquire(timeout=wait):
            raise QueryBusy('Existing-session query slot is busy')
        if _priority_waiters:
            _query_lock.release()
            raise QueryBusy('Existing-session query slot yielded to interactive chat')
    cur = None
    try:
        cur = conn.cursor()
        if timeout is None:
            cur.execute(sql, params)
        else:
            cur.execute(sql, params, timeout=timeout)
        return cur.fetchall()
    finally:
        try:
            if cur is not None:
                cur.close()
        finally:
            _query_lock.release()


# ---------------------------------------------------------------- Zoom transcripts

_LINE = re.compile(r"^\s*([^:]{1,80}):\s*(.*)$", re.S)


def _hms(s):
    try:
        h, m, sec = s.split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        return None


def _object_name(name):
    """A configured DB.SCHEMA.OBJECT name, validated before it is put into SQL."""
    name = (name or "").strip()
    return name if re.fullmatch(r"[A-Za-z_][\w$]*(\.[A-Za-z_][\w$]*){0,2}", name) else ""


def find_zoom_transcript(start_ts: float, end_ts: float | None, title: str, my_names,
                         *, meeting_id=None, recording_start=None):
    """Read only a pinned meeting ID and unambiguous recording occurrence.

    Title/attendees/name matches are deliberately not selection evidence. Keep the
    existing arguments for callers, but never rank recordings by them. No SSO here.
    """
    from . import postmeeting
    if not isinstance(meeting_id, str) or not re.fullmatch(r'[A-Za-z0-9+/=_-]{1,200}', meeting_id):
        raise postmeeting.ImportUnavailable('exact_meeting_id_required')
    if end_ts is None or end_ts <= start_ts:
        raise postmeeting.ImportUnavailable('completed_meeting_interval_required')
    cfg = config.load()
    view = _object_name(cfg.get('zoom_transcript_view'))
    if not view:
        raise postmeeting.ImportUnavailable('zoom_transcripts_not_configured')
    with _lock:
        conn = _conns.get(cfg['zoom_role'])
        if conn is None or conn.is_closed():
            raise SessionRequired('Zoom transcript reader needs an already authorized existing session.')
    deadline = time.monotonic() + 60
    def read(sql, params):
        remaining = int(deadline - time.monotonic())
        if remaining < 1:
            raise postmeeting.ImportUnavailable('provider_read_deadline_exceeded')
        return _query_existing(conn, sql, params, timeout=min(15, remaining))
    start = datetime.fromtimestamp(start_ts, timezone.utc).replace(tzinfo=None)
    end = datetime.fromtimestamp(end_ts, timezone.utc).replace(tzinfo=None)
    # A bounded candidate inventory is not a title search. Prefer an already pinned
    # occurrence; otherwise inspect all candidate clocks and reject multiple overlaps.
    rows = read(f"""
        select meeting_id, recording_start_ts, max(snapshot_at)
        from {view}
        where meeting_id = ? and recording_start_ts between ? and ?
        group by 1, 2 order by recording_start_ts limit 21
    """, (meeting_id, start - timedelta(hours=12), end))
    if len(rows) > 20:
        raise postmeeting.ImportUnavailable('occurrence_inventory_budget_limited')
    matches = []
    for zid, rec_start, snap in rows:
        if str(zid) != meeting_id:
            raise postmeeting.ImportUnavailable('meeting_identity_mismatch')
        if recording_start is not None and postmeeting.epoch(rec_start) != postmeeting.epoch(recording_start):
            continue
        lines = read(f"""
            select transcript_start_time, transcript_end_time, transcript
            from {view}
            where meeting_id = ? and recording_start_ts = ? and snapshot_at = ?
            order by transcript_start_time, transcript_end_time limit 20001
        """, (zid, rec_start, snap))
        try:
            segments = postmeeting.zoom_segments(lines, recording_start=rec_start,
                local_start=start_ts, local_end=end_ts, occurrence=meeting_id, snapshot=snap)
        except postmeeting.ImportUnavailable as exc:
            if str(exc) == 'no_transcript_overlap':
                continue
            raise
        matches.append((str(zid), segments))
        if len(matches) > 1:
            raise postmeeting.ImportUnavailable('ambiguous_recording_occurrence')
    return matches[0] if matches else None


def find_zoom_summary(zoom_meeting_id: str, start_ts: float):
    """Zoom AI Companion summary for that occurrence, if Zoom generated one."""
    cfg = config.load()
    view = _object_name(cfg.get("zoom_summary_view"))
    if not view:
        return None
    start = datetime.fromtimestamp(start_ts, timezone.utc)
    rows = _query(cfg["zoom_role"], f"""
        select summary_overview, summary_details, next_steps, summary_content
        from {view}
        where id = ? and meeting_start_time between dateadd(minute, -30, ?::timestamp_tz) and dateadd(minute, 30, ?::timestamp_tz)
        order by summary_last_modified_time desc limit 1
    """, (zoom_meeting_id, start.isoformat(), start.isoformat()))
    return rows[0] if rows else None
