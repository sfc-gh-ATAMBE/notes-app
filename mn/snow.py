"""Snowflake access: Cortex AI_COMPLETE for summaries/Q&A and Snowhouse Zoom transcripts.

Nothing is persisted in Snowflake. Transcript text is sent only as server-side bind
parameters (qmark style), so it does not appear in query text / query history.
"""
import json
import re
import threading
from datetime import datetime, timedelta, timezone

import snowflake.connector

from . import config

snowflake.connector.paramstyle = "qmark"

_lock = threading.Lock()
_connect_lock = threading.Lock()
_signin_lock = threading.Lock()
_signin_status = 'idle'
_query_lock = threading.Lock()
_conns = {}


def _conn(role):
    cfg = config.load()
    # Connection establishment may wait on a browser. Never hold the state lock
    # during it: background Slack/session polling must remain responsive.
    with _connect_lock:
        with _lock:
            c = _conns.get(role)
        if c is None or c.is_closed():
            c = snowflake.connector.connect(
                connection_name=cfg["snowflake_connection"],
                role=role,
                warehouse=cfg["snowflake_warehouse"],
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
                      *, timeout: int | None = None) -> str:
    try:
        return complete(prompt, model, max_tokens, existing_session_only=True, timeout=timeout)
    except snowflake.connector.Error as exc:
        if str(getattr(exc, 'sqlstate', '')).startswith(('08', '28')) or getattr(exc, 'errno', None) in (390110, 390111, 390112, 390114):
            with _lock:
                _conns.pop(config.load()['snowflake_role'], None)
            raise SessionRequired('Sign in to Snowflake to resume background updates.') from exc
        raise


def complete(prompt: str, model: str | None = None, max_tokens: int = 8192,
             *, existing_session_only=False, timeout=None) -> str:
    cfg = config.load()
    if existing_session_only:
        with _lock:
            conn = _conns.get(cfg["snowflake_role"])
            if conn is None or conn.is_closed():
                raise SessionRequired("Sign in to Snowflake to enable Slack suggestions.")
        query = lambda role, sql, params: _query_existing(conn, sql, params, timeout=timeout)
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


def _query_existing(conn, sql, params, *, timeout=None):
    # Never reconnect here: even an expired session must fail without opening an SSO browser.
    wait = min(timeout, 5) if timeout is not None else 5
    if not _query_lock.acquire(timeout=wait):
        raise QueryBusy('Existing-session query slot is busy')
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


def find_zoom_transcript(start_ts: float, end_ts: float | None, title: str, my_names):
    """Find the Zoom recording overlapping this meeting. Returns (zoom_meeting_id, segments) or None.

    Candidates are recordings starting within the meeting window. A candidate wins if
    I appear as a speaker; otherwise the topic must match the calendar title.
    """
    cfg = config.load()
    start = datetime.fromtimestamp(start_ts, timezone.utc).replace(tzinfo=None)
    end = datetime.fromtimestamp(end_ts or start_ts + 3600, timezone.utc).replace(tzinfo=None)
    lo, hi = start - timedelta(minutes=20), end
    full_name = max(my_names, key=len)
    rows = _query(cfg["zoom_role"], """
        with cand as (
          select meeting_id, recording_start_ts, any_value(meeting_topic) topic,
                 count_if(startswith(transcript, ?)) my_lines, max(snapshot_at) snap
          from ZOOM_DB.ZOOM.TRANSCRIPT_VW
          where recording_start_ts between ? and ?
          group by 1, 2
        )
        select meeting_id, recording_start_ts, topic, my_lines, snap from cand
        where my_lines > 0 or lower(topic) = lower(?) or contains(lower(topic), lower(?))
        order by my_lines desc, abs(datediff('second', recording_start_ts, ?)) limit 1
    """, (full_name + ":", lo, hi, title, title[:40], start))
    if not rows:
        return None
    zid, rec_start, _topic, _mine, snap = rows[0]
    lines = _query(cfg["zoom_role"], """
        select transcript_start_time, transcript_end_time, transcript
        from ZOOM_DB.ZOOM.TRANSCRIPT_VW
        where meeting_id = ? and recording_start_ts = ? and snapshot_at = ?
        order by transcript_start_time
    """, (zid, rec_start, snap))
    # Offset Zoom times so they line up with my local recording clock.
    shift = (rec_start - start).total_seconds()
    segs = []
    for st, en, txt in lines:
        m = _LINE.match(txt or "")
        speaker, text = (m.group(1).strip(), m.group(2).strip()) if m else ("Unknown", (txt or "").strip())
        s0 = _hms(st) or 0.0
        e0 = _hms(en) or s0
        segs.append({"start": s0 + shift, "end": max(e0, s0) + shift, "speaker": speaker, "text": text})
    return zid, segs


def find_zoom_summary(zoom_meeting_id: str, start_ts: float):
    """Zoom AI Companion summary for that occurrence, if Zoom generated one."""
    cfg = config.load()
    start = datetime.fromtimestamp(start_ts, timezone.utc)
    rows = _query(cfg["zoom_role"], """
        select summary_overview, summary_details, next_steps, summary_content
        from ZOOM_DB.ZOOM.SUMMARY_VW
        where id = ? and meeting_start_time between dateadd(minute, -30, ?::timestamp_tz) and dateadd(minute, 30, ?::timestamp_tz)
        order by summary_last_modified_time desc limit 1
    """, (zoom_meeting_id, start.isoformat(), start.isoformat()))
    return rows[0] if rows else None
