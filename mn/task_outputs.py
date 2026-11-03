"""Bounded run-local draft storage. Descriptor-relative paths, never native tool access.

SQLite receipts are the authority for downloads; unreceipted crash leftovers are
not exposed. Files and SQLite cannot form one atomic transaction: mismatches fail
closed and require manual review, never automatic replay.
"""
import hashlib
import os
import re
import stat
import uuid
from contextlib import contextmanager

from . import config

MAX_CONTENT_BYTES = 8000
MAX_TOTAL_BYTES = 128000
MAX_REVISIONS = 16
MIME = {'.md': 'text/markdown', '.txt': 'text/plain', '.json': 'application/json', '.csv': 'text/csv'}


def validate(args):
    if not isinstance(args, dict) or set(args) != {'filename', 'content', 'operation', 'expected_hash'}:
        raise ValueError('Draft requires filename, content, operation and expected_hash')
    name = args['filename']
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(md|txt|json|csv)', name):
        raise ValueError('Draft filename must be a single safe .md, .txt, .json or .csv filename')
    content = args['content']
    if not isinstance(content, str) or '\x00' in content:
        raise ValueError('Invalid draft content')
    try:
        data = content.encode('utf-8', errors='strict')
    except UnicodeError as exc:
        raise ValueError('Invalid UTF-8 draft') from exc
    if not 1 <= len(data) <= MAX_CONTENT_BYTES:
        raise ValueError('Draft content exceeds byte bound or is empty')
    if args['operation'] not in ('create', 'update'):
        raise ValueError('Draft operation must be create or update')
    digest = args['expected_hash']
    if args['operation'] == 'create' and digest is not None:
        raise ValueError('Create requires null expected_hash')
    if args['operation'] == 'update' and (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
        raise ValueError('Update requires exact existing content hash')
    return data


def migrate(con):
    con.execute('''create table if not exists task_run_outputs (
        id text primary key, run_id text not null, filename text not null,
        revision integer not null, content_hash text not null, bytes integer not null,
        mime text not null, provenance_json text not null, created_at real not null,
        unique(run_id,filename,revision))''')
    for action in ('update', 'delete'):
        con.execute(f'''create trigger if not exists task_run_outputs_no_{action}
            before {action} on task_run_outputs begin select raise(abort,'Immutable output receipt'); end''')


@contextmanager
def directory(run_id, create=False):
    if not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id):
        raise ValueError('Invalid run identity')
    # Open every component without following symlinks, including DATA_DIR ancestors.
    path = config.DATA_DIR.absolute() / 'execution' / run_id / 'outputs'
    descriptor = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, component in enumerate(path.parts[1:]):
            if component in ('.', '..'):
                raise ValueError('Invalid output root')
            if create and index == len(path.parts) - 2:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_fd
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Output directory must be private and owned by this user')
        yield descriptor
    except OSError as exc:
        raise ValueError('Unsafe or missing output directory') from exc
    finally:
        os.close(descriptor)


def read_at(descriptor, filename):
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > MAX_CONTENT_BYTES:
            raise ValueError('Unsafe output file')
        data = bytearray()
        while len(data) <= MAX_CONTENT_BYTES:
            part = os.read(fd, min(4096, MAX_CONTENT_BYTES + 1 - len(data)))
            if not part:
                break
            data.extend(part)
        if len(data) > MAX_CONTENT_BYTES:
            raise ValueError('Output byte bound exceeded')
        return bytes(data), info
    finally:
        os.close(fd)


def write(con, run, args, permission_id, check_cancel=lambda: None):
    import json
    import time
    check_cancel()
    data = validate(args)
    previous = con.execute('select * from task_run_outputs where run_id=? and filename=? order by revision desc limit 1',
                           (run['id'], args['filename'])).fetchone()
    if args['operation'] == 'create' and previous or args['operation'] == 'update' and (not previous or previous['content_hash'] != args['expected_hash']):
        raise ValueError('Output changed or operation does not match existing receipt')
    count, total = con.execute('select count(*),coalesce(sum(bytes),0) from task_run_outputs where run_id=?', (run['id'],)).fetchone()
    if count >= MAX_REVISIONS or total + len(data) > MAX_TOTAL_BYTES:
        raise ValueError('Run output budget exceeded')
    identifier = uuid.uuid4().hex
    storage_name = identifier + '-' + args['filename']
    temporary = '.draft-' + uuid.uuid4().hex
    with directory(run['id'], create=True) as descriptor:
        if previous:
            current, _ = read_at(descriptor, previous['id'] + '-' + args['filename'])
            if hashlib.sha256(current).hexdigest() != args['expected_hash']:
                raise ValueError('Existing output bytes changed; renewed exact approval required')
        check_cancel()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=descriptor)
        try:
            with os.fdopen(fd, 'wb') as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            # Revisions are immutable, atomically created without replacing any
            # pathname. A symlink/race cannot redirect a write or clobber old bytes.
            check_cancel()
            os.link(temporary, storage_name, src_dir_fd=descriptor, dst_dir_fd=descriptor, follow_symlinks=False)
            os.unlink(temporary, dir_fd=descriptor)
            os.fsync(descriptor)
        finally:
            try:
                os.unlink(temporary, dir_fd=descriptor)
            except FileNotFoundError:
                pass
    contract = json.loads(run['contract_json'])
    provenance = {key: contract[key] for key in ('plan_revision', 'plan_hash', 'snapshot_hash')}
    provenance.update(run_id=run['id'], todo_id=run['todo_id'], permission_id=permission_id,
                      citations=contract['plan'].get('citations', []), operation=args['operation'])
    con.execute('insert into task_run_outputs values(?,?,?,?,?,?,?,?,?)',
                (identifier, run['id'], args['filename'], previous['revision'] + 1 if previous else 1,
                 hashlib.sha256(data).hexdigest(), len(data), MIME[os.path.splitext(args['filename'])[1]], json.dumps(provenance), time.time()))
    return dict(con.execute('select * from task_run_outputs where id=?', (identifier,)).fetchone())


def listing(con, run_id):
    import json
    rows = con.execute('''select o.* from task_run_outputs o where run_id=? and revision=
        (select max(revision) from task_run_outputs where run_id=o.run_id and filename=o.filename)
        order by created_at,id''', (run_id,)).fetchall()
    return [{**{key: row[key] for key in ('id', 'filename', 'revision', 'content_hash', 'bytes', 'mime', 'created_at')},
             'provenance': json.loads(row['provenance_json'])} for row in rows]


def download(con, tid, run_id, output_id):
    if not con.execute('select 1 from task_runs where id=? and todo_id=?', (run_id, tid)).fetchone():
        raise KeyError('Run not found')
    row = next((row for row in listing(con, run_id) if row['id'] == output_id), None)
    if not row:
        raise KeyError('Current output not found')
    with directory(run_id) as descriptor:
        data, _ = read_at(descriptor, row['id'] + '-' + row['filename'])
    if len(data) != row['bytes'] or hashlib.sha256(data).hexdigest() != row['content_hash']:
        raise ValueError('Output differs from durable receipt; download denied')
    return row, data
