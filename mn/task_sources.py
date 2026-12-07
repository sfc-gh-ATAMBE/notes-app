"""Provider-specific, bounded reference reads using existing Nova authentication.

No URLs are fetched, no provider writes or interactive authentication are offered.
Responses are untrusted evidence. Unknown response shapes never imply completeness.
"""
import base64
import io
import json
import re
import time
import zipfile
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

from . import context_refs as refs, integrations, nova

MAX_BYTES = 2_000_000
MAX_SECTIONS = 1000
MAX_FILE = 1_000_000
ALLOWED = {
    'drive': {'get_file', 'get_doc_content', 'list_doc_tabs', 'get_presentation',
              'get_page', 'get_spreadsheet_info', 'read_sheet_full', 'download_file', 'list_files'},
    'slack': {'slack_read_thread', 'slack_search_public'},
}


class BudgetExceeded(Exception):
    pass


class Reader:
    def __init__(self, *, seconds=60, pages=8, bytes_limit=MAX_BYTES, cancelled=lambda: False):
        self.deadline = time.monotonic() + seconds
        self.pages = pages
        self.remaining_bytes = bytes_limit
        self.cancelled = cancelled
        self.sessions = {}

    def check(self):
        if self.cancelled() or time.monotonic() >= self.deadline or self.pages <= 0:
            raise BudgetExceeded()

    def call(self, provider, name, args):
        self.check()
        if name not in ALLOWED.get(provider, set()):
            raise ValueError('Provider operation denied')
        if provider not in self.sessions:
            self.sessions[provider] = integrations.session(provider, timeout=min(15, max(1, self.deadline - time.monotonic())),
                                                   max_bytes=MAX_BYTES, deadline=self.deadline)
        session = self.sessions[provider]
        self.check()
        tool = session.tools().get(name)
        schema = (tool or {}).get('inputSchema', {})
        properties = schema.get('properties', {})
        if not tool or not session.read_only(name) or schema.get('type') != 'object':
            raise ValueError('Supported read-only provider schema unavailable')
        if set(args) - set(properties) or set(schema.get('required', [])) - set(args):
            raise ValueError('Provider input schema changed')
        types = {'string': str, 'boolean': bool, 'integer': int, 'number': (int, float), 'array': list}
        for key, value in args.items():
            kind = properties[key].get('type')
            if kind not in types or not isinstance(value, types[kind]) or (kind in ('integer', 'number') and isinstance(value, bool)):
                raise ValueError('Provider argument type changed')
            if kind == 'string' and len(value) > 2000 or kind == 'array' and len(value) > 20:
                raise ValueError('Provider argument exceeds bound')
            if 'enum' in properties[key] and value not in properties[key]['enum']:
                raise ValueError('Provider argument enum changed')
        self.pages -= 1
        raw = session.call(name, args, timeout=min(15, max(1, self.deadline - time.monotonic())))
        if not isinstance(raw, str):
            raise ValueError('Unsupported provider response')
        size = len(raw.encode('utf-8'))
        if size > self.remaining_bytes:
            raise BudgetExceeded()
        self.remaining_bytes -= size
        self.check_time()
        try:
            value = json.loads(raw)
        except ValueError:
            # Text is still usable evidence but does not prove inventory/pagination.
            value = {'text': raw, 'structure_unverified': True}
        if not isinstance(value, (dict, list)):
            raise ValueError('Unsupported provider response')
        return value

    def check_time(self):
        if self.cancelled() or time.monotonic() >= self.deadline:
            raise BudgetExceeded()


def identity(metadata):
    ref = metadata['requested_ref']
    if ref.startswith('slack:'):
        _, channel, timestamp = ref.split(':')
        return {'provider': 'slack', 'kind': 'thread', 'id': channel, 'timestamp': timestamp,
                'identity': ref, 'url': metadata.get('navigation_url')}
    value = metadata.get('metadata', {})
    if value.get('private_access_required'):
        raise ValueError('Protected resource requires separate explicit access; no secret access')
    parsed = urlsplit(value.get('url', ''))
    if any(key not in ('tab', 'heading', 'gid', 'slide') for key, _ in parse_qsl(parsed.query)):
        raise ValueError('Protected provider query denied')
    if parsed.scheme != 'https' or parsed.port is not None or parsed.username or parsed.password:
        raise ValueError('Unsupported provider URL')
    match = re.fullmatch(r'/(document|presentation|spreadsheets)/d/([A-Za-z0-9_-]{1,200})(?:/(?:edit|view|preview))?/?', parsed.path) if parsed.hostname == 'docs.google.com' else None
    if match:
        kind, key = match.groups()
    elif parsed.hostname == 'drive.google.com' and (match := re.fullmatch(r'/file/d/([A-Za-z0-9_-]{1,200})(?:/view)?/?', parsed.path)):
        kind, key = 'file', match[1]
    else:
        raise ValueError('Unsupported resource; only known Drive objects and explicit Slack threads')
    return {'provider': 'drive', 'kind': kind, 'id': key, 'identity': 'drive:' + key, 'url': value['url']}


def text_of(value):
    """Readable text preserving the provider JSON as the full-content authority."""
    if isinstance(value, (dict, list)):
        from . import task_acp
        value = task_acp.filtered(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            decoded = None
        if isinstance(decoded, (dict, list)):
            from . import task_acp
            return json.dumps(task_acp.filtered(decoded), ensure_ascii=False, sort_keys=True)
        return value
    if isinstance(value, list):
        return '\n'.join(text_of(item) for item in value)
    if isinstance(value, dict):
        pieces = []
        for key, item in value.items():
            if key in ('text', 'content', 'textRun', 'elements', 'body', 'table', 'tableRows',
                       'tableCells', 'paragraph', 'pageElements', 'shape', 'textElements',
                       'messages', 'values', 'sheets', 'data', 'rowData', 'formattedValue', 'textContent'):
                pieces.append(text_of(item))
        return '\n'.join(pieces) or json.dumps(value, ensure_ascii=False, sort_keys=True)
    return '' if value is None else str(value)


def sections(reader, source):
    kind, key = source['kind'], source['id']
    if kind == 'thread':
        return [{'id': 'thread', 'locator': {'channel_id': key, 'message_ts': source['timestamp']}}], None
    if kind == 'document':
        value = reader.call('drive', 'get_doc_content', {'documentId': key})
        session = reader.sessions['drive']
        if 'list_doc_tabs' in session.tools():
            value = reader.call('drive', 'list_doc_tabs', {'documentId': key})
        tabs = value.get('tabs') if isinstance(value, dict) else value
        inventory = []
        def visit(items, depth=0):
            if depth > 20 or len(inventory) > MAX_SECTIONS:
                raise ValueError('Document tab inventory exceeds bound')
            if not isinstance(items, list):
                raise ValueError('Document tab inventory unavailable; first tab is not a complete document')
            for item in items:
                if not isinstance(item, dict) or len(inventory) >= MAX_SECTIONS:
                    raise ValueError('Invalid or excessive document tab inventory')
                props = item.get('tabProperties', item)
                tab = props.get('tabId')
                if not isinstance(tab, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', tab):
                    raise ValueError('Invalid document tab inventory')
                inventory.append({'id': tab, 'title': props.get('title', tab), 'locator': {'tabId': tab}})
                if item.get('childTabs'):
                    visit(item['childTabs'], depth + 1)
        visit(tabs)
    elif kind == 'presentation':
        value = reader.call('drive', 'get_presentation', {'presentationId': key})
        slides = value.get('slides') if isinstance(value, dict) else None
        if not isinstance(slides, list):
            raise ValueError('Slide inventory unavailable')
        inventory = [{'id': item['objectId'], 'title': 'Slide ' + str(index + 1),
                      'locator': {'pageObjectId': item['objectId'], 'slide_number': index + 1}}
                     for index, item in enumerate(slides)]
    elif kind == 'spreadsheets':
        value = reader.call('drive', 'get_spreadsheet_info', {'spreadsheetId': key})
        sheets = value.get('sheets') if isinstance(value, dict) else None
        if not isinstance(sheets, list):
            raise ValueError('Sheet inventory unavailable')
        inventory = []
        for item in sheets:
            props = item.get('properties', item)
            grid = props.get('gridProperties', props)
            rows, columns = grid.get('rowCount'), grid.get('columnCount')
            if type(rows) is not int or type(columns) is not int or not 1 <= rows <= 1_000_000 or not 1 <= columns <= 500:
                raise ValueError('Sheet dimensions unavailable or exceed bounded range support')
            name = props['title']
            end_column = ''
            number = columns
            while number:
                number, digit = divmod(number - 1, 26)
                end_column = chr(65 + digit) + end_column
            # Bounded cell blocks, including empty grid cells. Never evaluate formulas.
            block = max(1, min(200, 10000 // columns))
            for start in range(1, rows + 1, block):
                locator = "'" + name.replace("'", "''") + "'!A" + str(start) + ':' + end_column + str(min(rows, start + block - 1))
                inventory.append({'id': locator, 'title': name, 'locator': {'range': locator, 'sheetId': props.get('sheetId')}})
                size = sum(len(json.dumps(entry, ensure_ascii=True)) for entry in inventory)
                if len(inventory) > MAX_SECTIONS or size > 200000:
                    raise ValueError('Sheet inventory exceeds section limit; narrower attached source required')
    elif kind == 'file':
        value = reader.call('drive', 'get_file', {'fileId': key})
        if not isinstance(value, dict):
            raise ValueError('File metadata unavailable')
        mime = value.get('mimeType')
        if mime not in ('text/plain', 'text/markdown', 'text/csv', 'application/json',
                        'application/vnd.openxmlformats-officedocument.wordprocessingml.document'):
            raise ValueError('Unsupported uploaded file format; no external conversion')
        size = value.get('size')
        if size is None or not str(size).isdigit() or int(size) > MAX_FILE:
            raise ValueError('File size unavailable or exceeds limit')
        inventory = [{'id': 'file', 'locator': {'fileId': key}, 'mime': mime}]
    else:
        raise ValueError('Unsupported provider format')
    if not inventory or len(inventory) > MAX_SECTIONS or len({item['id'] for item in inventory}) != len(inventory):
        raise ValueError('Invalid or excessive section inventory')
    for item in inventory:
        if not isinstance(item['id'], str) or len(item['id']) > 1000:
            raise ValueError('Invalid section identity')
    return inventory, value


def file_text(value, mime):
    if not isinstance(value, dict) or value.get('structure_unverified'):
        raise ValueError('File encoding/completeness unavailable')
    if isinstance(value.get('content'), str) and (mime.startswith('text/') or mime == 'application/json'):
        if len(value['content'].encode('utf-8')) > MAX_FILE:
            raise ValueError('Uploaded file exceeds limit')
        return value['content']
    encoded = value.get('data') or value.get('base64')
    if not isinstance(encoded, str) or len(encoded) > MAX_FILE * 2:
        raise ValueError('File content encoding unavailable')
    data = base64.b64decode(encoded, validate=True)
    if len(data) > MAX_FILE:
        raise ValueError('Uploaded file exceeds limit')
    if mime != 'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
        return data.decode('utf-8')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 500 or sum(item.file_size for item in members) > MAX_BYTES:
            raise ValueError('Expanded document exceeds limit')
        xml = archive.read('word/document.xml')
        if b'<!DOCTYPE' in xml or b'<!ENTITY' in xml:
            raise ValueError('Document XML entities denied')
        root = ElementTree.fromstring(xml)
        return '\n'.join(''.join(node.itertext()) for node in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t'))


def read_section(reader, source, section, cursor=None):
    kind, key, locator = source['kind'], source['id'], section['locator']
    if kind == 'document':
        value = reader.call('drive', 'get_doc_content', {'documentId': key, 'tabId': locator['tabId']})
    elif kind == 'presentation':
        value = reader.call('drive', 'get_page', {'presentationId': key, 'pageObjectId': locator['pageObjectId']})
    elif kind == 'spreadsheets':
        value = reader.call('drive', 'read_sheet_full', {'spreadsheetId': key, 'range': locator['range']})
    elif kind == 'file':
        value = reader.call('drive', 'download_file', {'fileId': key})
        return {'content': value, 'text': file_text(value, section['mime']), 'next_cursor': None, 'verified': True}
    else:
        args = {'channel_id': key, 'message_ts': source['timestamp'], 'limit': 100}
        if cursor:
            args['cursor'] = cursor
        value = reader.call('slack', 'slack_read_thread', args)
        if not isinstance(value, dict):
            raise ValueError('Slack pagination unavailable')
        pagination = value.get('pagination_info', value.get('response_metadata', value))
        next_cursor = pagination.get('next_cursor')
        has_more = value.get('has_more', pagination.get('has_more'))
        verified = not value.get('structure_unverified') and ('next_cursor' in pagination or type(has_more) is bool)
        if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 2000):
            raise ValueError('Invalid Slack cursor')
        if has_more is True and not next_cursor:
            verified = False
        return {'content': value, 'text': text_of(value), 'next_cursor': next_cursor or None, 'verified': verified}
    if kind == 'document':
        verified = (isinstance(value, dict) and isinstance(value.get('body'), (dict, list))
                    and isinstance(value.get('tabs'), list)
                    and any(tab.get('tabId', tab.get('tabProperties', {}).get('tabId')) == locator['tabId'] for tab in value['tabs']))
    elif kind == 'presentation':
        verified = isinstance(value, dict) and value.get('objectId') == locator['pageObjectId'] and isinstance(value.get('elements', value.get('pageElements')), list)
    else:
        verified = (isinstance(value, dict) and value.get('range') == locator['range']
                    and any(isinstance(value.get(field), list) for field in ('sheets', 'data', 'values', 'rows', 'cells')))
    verified = verified and not value.get('structure_unverified') and not value.get('isTruncated') and not value.get('truncated')
    return {'content': value, 'text': text_of(value), 'next_cursor': None, 'verified': verified}
