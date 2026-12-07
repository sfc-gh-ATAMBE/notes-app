"""Bounded post-meeting contracts; no inferred connector, scope, identity or clock."""
import math
import re
from datetime import datetime, timezone

from . import nova

MAX_ENTRIES = 20000


class ImportUnavailable(ValueError):
    pass


def seconds(value):
    if isinstance(value, bool):
        raise ImportUnavailable('invalid_clock')
    if isinstance(value, str) and ':' in value:
        pieces = value.split(':')
        if len(pieces) != 3:
            raise ImportUnavailable('invalid_clock')
        try:
            hours, minutes, secs = map(float, pieces)
            if hours < 0 or not hours.is_integer() or not 0 <= minutes < 60 or not minutes.is_integer() or not 0 <= secs < 60:
                raise ValueError()
            value = hours * 3600 + minutes * 60 + secs
        except ValueError as exc:
            raise ImportUnavailable('invalid_clock') from exc
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ImportUnavailable('invalid_clock') from exc
    if not math.isfinite(number) or number < 0:
        raise ImportUnavailable('invalid_clock')
    return number


def epoch(value):
    if isinstance(value, datetime):
        # The pinned Snowhouse TIMESTAMP_NTZ convention is UTC; connector clocks
        # must instead be supplied as explicit offset-aware ISO strings.
        return value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp()
    if isinstance(value, str):
        if re.fullmatch(r'\d+(?:\.\d+)?', value):
            return seconds(value)  # locally pinned epoch persisted in SQLite TEXT
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                raise ValueError()
            return parsed.timestamp()
        except ValueError as exc:
            raise ImportUnavailable('unanchored_clock') from exc
    return seconds(value)


def zoom_segments(lines, *, recording_start, local_start, local_end, occurrence, snapshot=None):
    """Normalize the existing Snowhouse line contract with immutable occurrence evidence."""
    if (not lines or len(lines) > MAX_ENTRIES
            or sum(len(str(item).encode('utf-8')) for item in lines) > 2_000_000):
        raise ImportUnavailable('empty_or_budget_limited_transcript')
    anchor, start, end = epoch(recording_start), epoch(local_start), epoch(local_end)
    if end <= start:
        raise ImportUnavailable('invalid_meeting_interval')
    output = []
    for index, (begin, finish, raw) in enumerate(lines):
        begin, finish = seconds(begin), seconds(finish)
        if finish < begin or not isinstance(raw, str) or len(raw) > 20000:
            raise ImportUnavailable('invalid_transcript_entry')
        offset_start, offset_end = anchor + begin - start, anchor + finish - start
        if offset_end < 0 or offset_start > end - start:
            continue
        match = re.fullmatch(r'\s*([^:\n]{1,80}):\s*(.*)', raw, re.S)
        name, text = (match[1].strip(), match[2].strip()) if match else ('Unknown', raw.strip())
        if not text:
            continue
        output.append({'start': offset_start, 'end': offset_end, 'speaker': name or 'Unknown', 'text': text,
                       'audio_channel': 'platform', 'speaker_id': None, 'speaker_confidence': None,
                       'speaker_provenance': 'platform_display_name' if match else 'unknown',
                       'speaker_evidence': {'provider': 'zoom', 'occurrence': str(occurrence),
                           'recording_start': anchor, 'local_start': start, 'clock': 'recording_relative_seconds',
                           'provider_start': begin, 'provider_end': finish, 'entry': index,
                           'snapshot': str(snapshot) if snapshot is not None else None, 'identity_verified': False}})
    if not output:
        raise ImportUnavailable('no_transcript_overlap')
    return output


def recording_resource(payload, *, occurrence, recording_start, local_start, local_end):
    """Actual Desktop Zoom timeline contract: no display_name/participant field promised.

    An exact occurrence and recording clock must be pinned independently; this
    parser does not turn Desktop MCP availability into app-owned authentication.
    """
    if not isinstance(occurrence, str) or not occurrence or occurrence.isdigit():
        raise ImportUnavailable('exact_occurrence_required')
    transcripts = payload.get('transcripts') if isinstance(payload, dict) else None
    if not isinstance(transcripts, list) or len(transcripts) != 1:
        raise ImportUnavailable('exact_recording_clip_required')
    if not isinstance(transcripts[0], dict):
        raise ImportUnavailable('unsupported_recording_response')
    timeline = transcripts[0].get('timeline')
    if not isinstance(timeline, list) or len(timeline) > MAX_ENTRIES:
        raise ImportUnavailable('unsupported_recording_response')
    lines = []
    for item in timeline:
        if not isinstance(item, dict):
            raise ImportUnavailable('unsupported_recording_response')
        # Text containing "Name:" is content, not promised identity metadata.
        text = item.get('text')
        if not isinstance(text, str):
            raise ImportUnavailable('unsupported_recording_response')
        lines.append((item.get('ts'), item.get('end_ts'), 'Unknown: ' + text))
    segments = zoom_segments(lines, recording_start=recording_start, local_start=local_start,
                             local_end=local_end, occurrence=occurrence)
    for segment in segments:
        segment['speaker_provenance'] = 'unknown'
    return segments


def capabilities():
    """Local status only: no silent connector discovery, login, media or private reads."""
    from . import integrations
    return {'local': {'status': 'channel_only', 'reason': 'Capture tracks do not identify people.'},
            'meet': {'status': 'connector_absent', 'reason': 'Configured Nova Calendar/Drive expose no Meet participant/transcript reader.'},
            'zoom_connector': {'status': 'connector_absent' if not integrations.connected('zoom') else 'unverified',
                               'reason': 'Desktop Zoom MCP does not grant the app its credentials or callbacks.'},
            'zoom_snowhouse': {'status': 'requires_existing_session_and_exact_occurrence',
                               'reason': 'Pinned view access is checked by the existing reader; a meeting ID and unique recording overlap are required.'},
            'live_platform': {'status': 'not_integrated', 'reason': 'RTMS requires separately deployed app and host/admin consent; no capture or scopes enabled.'}}
