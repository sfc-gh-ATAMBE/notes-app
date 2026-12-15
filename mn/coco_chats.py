"""Cortex Code (CoCo) desktop chats as a search source.

Reads ~/.snowflake/cortex/conversations/**/<session>.json (title, dates) and the
matching .history.jsonl. Indexes user and assistant text with system reminders
stripped, plus URLs found in tool results, since links to things CoCo built
(deployed apps, docs, PRs) often appear only there. Fingerprints use file
mtime/size, so an unchanged chat costs one stat per sync.
"""
import ast
import json
import os
import re
from pathlib import Path

from . import config

REMINDER = re.compile(r'<(system-reminder|coco-memory-recall)[^>]*>.*?</\1>', re.S)
URL = re.compile(r'https?://[^\s\'"<>`)\]\\]+')
SKIP_URL = re.compile(r'(snowbiz\.okta|mcp\.nova\.cortex|\.well-known/|/oauth/|SAMLRequest|/api/|localhost|127\.0\.0\.1|docs\.snowflake\.com)', re.I)
MAX_TEXT = 400_000  # per chat; the longest sessions are mostly tool chatter


def root():
    configured = config.load().get('coco_conversations_dir')
    return Path(os.path.expanduser(configured)) if configured else Path.home() / '.snowflake' / 'cortex' / 'conversations'


def sessions(base=None):
    base = Path(base) if base else root()
    if not base.exists():
        return
    for history in base.rglob('*.history.jsonl'):
        meta = history.with_name(history.name[:-len('.history.jsonl')] + '.json')
        try:
            st = history.stat()
            info = json.loads(meta.read_text()) if meta.exists() else {}
        except (OSError, ValueError):
            continue
        if info.get('isEmpty') in (True, 'True'):
            continue
        sid = info.get('session_id') or history.name.split('.')[0]
        ts = _ms(info.get('lastMessageDate')) or st.st_mtime
        yield {'id': sid, 'title': info.get('title') or 'CoCo chat', 'path': history, 'ts': ts,
               'fingerprint': f'{st.st_mtime_ns}:{st.st_size}:{info.get("title")}'}


def _ms(value):
    try:
        return float(value) / 1000
    except (TypeError, ValueError):
        return None


def _blocks(content):
    if isinstance(content, str):
        try:
            content = ast.literal_eval(content) if content.startswith('[') else content
        except (ValueError, SyntaxError):
            pass
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    return [b for b in content or [] if isinstance(b, dict)]


def transcript(path):
    """(text, urls): readable 'User:/CoCo:' turns plus unique URLs from tool output."""
    turns, urls, size = [], [], 0
    with open(path, errors='replace') as lines:
        records = list(lines)
    for line in records:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        role = msg.get('role')
        for block in _blocks(msg.get('content')):
            kind = block.get('type')
            if kind == 'text' and role in ('user', 'assistant'):
                text = REMINDER.sub('', block.get('text') or '').strip()
                if text and size < MAX_TEXT:
                    turns.append(('User: ' if role == 'user' else 'CoCo: ') + text)
                    size += len(text)
                if role == 'assistant':
                    urls += URL.findall(text)  # unwrapped, so these are the complete links
            elif kind == 'tool_result':
                urls += URL.findall(json.dumps(block.get('tool_result'))[:200_000])
    seen = []
    for u in urls:
        u = u.rstrip('.,;:')
        if u not in seen and not SKIP_URL.search(u):
            seen.append(u)
    # Tool output is wrapped at ~80 columns, so a URL also appears cut short; keep only the longest.
    seen = [u for u in seen if not any(o != u and o.startswith(u) for o in seen)][:200]
    return '\n\n'.join(turns), seen


CHANNEL = re.compile(r'Channel: (#?[A-Za-z0-9_ .-]{2,80}?) \(ID: ([CDG][A-Z0-9]{8,11})\)')


def channels(path):
    """(channel_id, name) pairs seen in Slack tool output, so channels can be found by name later."""
    with open(path, errors='replace') as f:
        raw = f.read()
    found = {}
    for name, cid in CHANNEL.findall(raw):
        if name not in ('Group DM', 'DM'):
            found[cid] = name.lstrip('#')
    return list(found.items())
