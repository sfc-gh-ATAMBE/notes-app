"""Private local image assets: bytes outside SQLite/Git, verified metadata in SQLite.

No image library is installed, so formats are verified by strict structural
decoding without new dependencies:
- PNG: every chunk CRC, IHDR semantics and the complete zlib image stream are
  decoded (streamed, bounded) and the exact scanline byte count and filter bytes
  are verified. Ancillary metadata chunks (eXIf, tEXt/zTXt/iTXt, tIME, unknown)
  are removed; animation (APNG) is rejected.
- JPEG: marker/segment structure, SOF (baseline/extended/progressive, 8-bit),
  DQT/DHT/SOS references and EOI are validated; entropy-coded data is scanned
  for legal marker stuffing but NOT Huffman-decoded. APP1-APP13/APP15 (EXIF incl.
  GPS, XMP, IPTC...) and COM segments are removed; APP0/JFIF, APP2 ICC and
  APP14/Adobe are kept. EXIF orientation is therefore dropped, not applied.
- WebP: RIFF sizes, VP8/VP8L/VP8X headers and canvas dimensions are validated;
  the VP8/VP8L bitstream is NOT fully decoded. EXIF/XMP chunks are removed and
  their VP8X flags cleared; animation is rejected.
Pixels are never re-encoded. Browsers decode the served bytes.
"""
import hashlib
import os
import re
import stat
import struct
import time
import uuid
import zlib
from contextlib import contextmanager

from . import config

MAX_BYTES = 10 * 1024 * 1024
MAX_DIMENSION = 8192
MAX_PIXELS = 40_000_000
MIMES = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}
ID_PATTERN = re.compile(r'[0-9a-f]{32}')


class Rejected(ValueError):
    pass


def valid_id(value):
    return isinstance(value, str) and bool(ID_PATTERN.fullmatch(value))


def _dimensions(width, height):
    if not (1 <= width <= MAX_DIMENSION and 1 <= height <= MAX_DIMENSION) or width * height > MAX_PIXELS:
        raise Rejected('Image dimensions exceed limits')


# ------------------------------------------------------------------ PNG
_PNG_KEEP = {b'IHDR', b'PLTE', b'IDAT', b'IEND', b'tRNS', b'gAMA', b'cHRM', b'sRGB', b'iCCP', b'sBIT', b'pHYs', b'bKGD'}
_PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _png(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise Rejected('Not a PNG')
    at, chunks = 8, []
    while True:
        if at + 12 > len(data):
            raise Rejected('Truncated PNG')
        length, kind = struct.unpack('>I4s', data[at:at + 8])
        end = at + 12 + length
        if length > 0x7fffffff or end > len(data) or not re.fullmatch(rb'[A-Za-z]{4}', kind):
            raise Rejected('Corrupt PNG chunk')
        payload = data[at + 8:at + 8 + length]
        if zlib.crc32(kind + payload) != struct.unpack('>I', data[end - 4:end])[0]:
            raise Rejected('PNG checksum mismatch')
        chunks.append((kind, payload, data[at:end]))
        at = end
        if kind == b'IEND':
            break
    if at != len(data):
        raise Rejected('Trailing data after PNG')
    if chunks[0][0] != b'IHDR' or len(chunks[0][1]) != 13:
        raise Rejected('PNG must start with IHDR')
    width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', chunks[0][1])
    _dimensions(width, height)
    if depth not in _PNG_DEPTHS.get(color, ()) or compression or filtering or interlace not in (0, 1):
        raise Rejected('Unsupported PNG header')
    kinds = [kind for kind, _, _ in chunks]
    if b'acTL' in kinds or b'fcTL' in kinds or b'fdAT' in kinds:
        raise Rejected('Animated PNG is not supported')
    for kind in kinds:
        if kind[0:1].isupper() and kind not in _PNG_KEEP:
            raise Rejected('Unknown critical PNG chunk')
    if kinds.count(b'IHDR') != 1 or kinds.count(b'IEND') != 1 or (color == 3 and b'PLTE' not in kinds):
        raise Rejected('Invalid PNG chunk layout')
    idat = [index for index, kind in enumerate(kinds) if kind == b'IDAT']
    if not idat or idat != list(range(idat[0], idat[-1] + 1)):
        raise Rejected('PNG image data must be contiguous')
    bits = depth * _PNG_CHANNELS[color]
    if interlace:
        passes = [(0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)]
        rows = []
        for x0, y0, dx, dy in passes:
            pw, ph = (width - x0 + dx - 1) // dx, (height - y0 + dy - 1) // dy
            if pw and ph:
                rows += [(pw * bits + 7) // 8] * ph
    else:
        rows = [(width * bits + 7) // 8] * height
    _png_scanlines(b''.join(chunks[i][1] for i in idat), rows)
    # Metadata normalization: drop ancillary chunks that are not rendering-relevant.
    return b'\x89PNG\r\n\x1a\n' + b''.join(raw for kind, _, raw in chunks if kind in _PNG_KEEP), width, height


def _png_scanlines(compressed, rows):
    """Decode the whole zlib stream in bounded pieces; never materialize it."""
    decoder = zlib.decompressobj()
    expected = sum(row + 1 for row in rows)
    row_index, position, produced, pending = 0, 0, 0, compressed
    try:
        while True:
            piece = decoder.decompress(pending, 1 << 20)
            pending = decoder.unconsumed_tail
            produced += len(piece)
            if produced > expected:
                raise Rejected('PNG image data exceeds its dimensions')
            offset = 0
            while offset < len(piece):
                if position == 0 and piece[offset] > 4:
                    raise Rejected('Invalid PNG filter')
                take = min(rows[row_index] + 1 - position, len(piece) - offset)
                offset += take
                position += take
                if position == rows[row_index] + 1:
                    row_index, position = row_index + 1, 0
            if not piece and not pending:
                break
    except zlib.error as exc:
        raise Rejected('Corrupt PNG image data') from exc
    if not decoder.eof or decoder.unused_data or produced != expected:
        raise Rejected('Truncated or malformed PNG image data')


# ------------------------------------------------------------------ JPEG

def _jpeg(data):
    if data[:2] != b'\xff\xd8':
        raise Rejected('Not a JPEG')
    at, output, frame, tables, scans = 2, [b'\xff\xd8'], None, {'dht': set(), 'dqt': set()}, 0
    while True:
        if at + 4 > len(data) or data[at] != 0xFF:
            raise Rejected('Corrupt JPEG marker')
        while data[at + 1] == 0xFF:  # Fill bytes before a marker.
            at += 1
            if at + 4 > len(data):
                raise Rejected('Truncated JPEG')
        marker = data[at + 1]
        if marker == 0xD9:
            raise Rejected('JPEG ended before image data')
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            raise Rejected('Unexpected JPEG marker')
        length = struct.unpack('>H', data[at + 2:at + 4])[0]
        end = at + 2 + length
        if length < 2 or end > len(data):
            raise Rejected('Truncated JPEG segment')
        body, segment = data[at + 4:end], data[at:end]
        if marker in (0xC0, 0xC1, 0xC2):
            if frame or len(body) < 6:
                raise Rejected('Invalid JPEG frame')
            precision, height, width, count = struct.unpack('>BHHB', body[:6])
            if precision != 8 or count not in (1, 3, 4) or len(body) != 6 + 3 * count:
                raise Rejected('Unsupported JPEG frame')
            _dimensions(width, height)
            components = {}
            for index in range(count):
                cid, sampling, table = body[6 + 3 * index:9 + 3 * index]
                if not (1 <= sampling >> 4 <= 4 and 1 <= sampling & 15 <= 4) or table > 3 or cid in components:
                    raise Rejected('Invalid JPEG component')
                components[cid] = table
            frame = (width, height, components)
        elif 0xC3 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            raise Rejected('Unsupported JPEG coding process')
        elif marker == 0xC4:
            offset = 0
            while offset < len(body):
                if offset + 17 > len(body) or body[offset] >> 4 > 1 or body[offset] & 15 > 3:
                    raise Rejected('Invalid JPEG Huffman table')
                total = sum(body[offset + 1:offset + 17])
                if total > 256 or offset + 17 + total > len(body):
                    raise Rejected('Invalid JPEG Huffman table')
                tables['dht'].add(body[offset])
                offset += 17 + total
        elif marker == 0xDB:
            offset = 0
            while offset < len(body):
                size = 65 if body[offset] >> 4 == 0 else 129
                if body[offset] >> 4 > 1 or body[offset] & 15 > 3 or offset + size > len(body):
                    raise Rejected('Invalid JPEG quantization table')
                tables['dqt'].add(body[offset] & 15)
                offset += size
        elif marker == 0xDA:
            if not frame or not body or len(body) != 1 + 2 * body[0] + 3 or not 1 <= body[0] <= 4:
                raise Rejected('Invalid JPEG scan')
            for index in range(body[0]):
                if body[1 + 2 * index] not in frame[2]:
                    raise Rejected('JPEG scan references unknown component')
            if not all(table in tables['dqt'] for table in frame[2].values()):
                raise Rejected('JPEG quantization table missing')
            scans += 1
            output.append(segment)
            at = _jpeg_entropy(data, end, output)
            if data[at + 1] == 0xD9:
                if at + 2 != len(data):
                    raise Rejected('Trailing data after JPEG')
                output.append(b'\xff\xd9')
                return b''.join(output), frame[0], frame[1]
            continue
        # Metadata normalization: keep only rendering-relevant APP segments, drop COM.
        metadata_segment = 0xE0 <= marker <= 0xEF or marker == 0xFE
        if not metadata_segment or marker in (0xE0, 0xEE) or marker == 0xE2 and body.startswith(b'ICC_PROFILE\x00'):
            output.append(segment)
        at = end


def _jpeg_entropy(data, at, output):
    start = at
    while True:
        index = data.find(b'\xff', at)
        if index < 0 or index + 1 >= len(data):
            raise Rejected('Truncated JPEG image data')
        following = data[index + 1]
        if following == 0x00 or 0xD0 <= following <= 0xD7:
            at = index + 2
            continue
        if following == 0xFF:
            at = index + 1
            continue
        output.append(data[start:index])
        return index


# ------------------------------------------------------------------ WebP
def _webp(data):
    if len(data) < 20 or data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        raise Rejected('Not a WebP')
    if struct.unpack('<I', data[4:8])[0] + 8 != len(data):
        raise Rejected('WebP size mismatch')
    at, chunks = 12, []
    while at < len(data):
        if at + 8 > len(data):
            raise Rejected('Truncated WebP chunk')
        kind, size = data[at:at + 4], struct.unpack('<I', data[at + 4:at + 8])[0]
        end = at + 8 + size + (size & 1)
        if end > len(data) or not re.fullmatch(rb'[A-Z0-9 ]{4}', kind):
            raise Rejected('Corrupt WebP chunk')
        chunks.append((kind, data[at + 8:at + 8 + size], data[at:end]))
        at = end
    kinds = [kind for kind, _, _ in chunks]
    if not chunks or b'ANIM' in kinds or b'ANMF' in kinds:
        raise Rejected('Animated or empty WebP is not supported')
    bitstreams = [(kind, payload) for kind, payload, _ in chunks if kind in (b'VP8 ', b'VP8L')]
    if len(bitstreams) != 1:
        raise Rejected('WebP needs exactly one image bitstream')
    width, height = _webp_bitstream(*bitstreams[0])
    if kinds[0] == b'VP8X':
        flags, payload = chunks[0][1][0], chunks[0][1]
        if len(payload) != 10 or flags & 0x02:
            raise Rejected('Unsupported WebP extended header')
        canvas = (int.from_bytes(payload[4:7], 'little') + 1, int.from_bytes(payload[7:10], 'little') + 1)
        if canvas != (width, height):
            raise Rejected('WebP canvas does not match image')
        allowed = {b'VP8X', b'ICCP', b'ALPH', b'VP8 ', b'VP8L', b'EXIF', b'XMP '}
        if set(kinds) - allowed:
            raise Rejected('Unsupported WebP chunk')
        kept = [raw for kind, _, raw in chunks[1:] if kind not in (b'EXIF', b'XMP ')]
        header = b'VP8X' + struct.pack('<I', 10) + bytes([flags & ~0x0C & 0xFF]) + payload[1:]
        body = b'WEBP' + header + b''.join(kept)
    elif len(chunks) == 1:
        body = data[8:]
    else:
        raise Rejected('Simple WebP must contain only its bitstream')
    return b'RIFF' + struct.pack('<I', len(body)) + body, width, height


def _webp_bitstream(kind, payload):
    if kind == b'VP8 ':
        if len(payload) < 10 or payload[0] & 1 or payload[3:6] != b'\x9d\x01\x2a':
            raise Rejected('Invalid VP8 key frame')
        if (int.from_bytes(payload[0:3], 'little') >> 5) + 10 > len(payload):
            raise Rejected('Truncated VP8 frame')
        width, height = struct.unpack('<HH', payload[6:10])
        width, height = width & 0x3FFF, height & 0x3FFF
    else:
        if len(payload) < 5 or payload[0] != 0x2F:
            raise Rejected('Invalid VP8L header')
        bits = int.from_bytes(payload[1:5], 'little')
        width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if bits >> 29:
            raise Rejected('Unsupported VP8L version')
    _dimensions(width, height)
    return width, height


def inspect(data, declared=None):
    """Return (mime, normalized_bytes, width, height) or raise Rejected."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise Rejected('Empty upload')
    if len(data) > MAX_BYTES:
        raise Rejected('Image exceeds 10 MB')
    data = bytes(data)
    if data.startswith(b'\x89PNG'):
        mime, (body, width, height) = 'image/png', _png(data)
    elif data.startswith(b'\xff\xd8'):
        mime, (body, width, height) = 'image/jpeg', _jpeg(data)
    elif data.startswith(b'RIFF'):
        mime, (body, width, height) = 'image/webp', _webp(data)
    else:
        raise Rejected('Only PNG, JPEG and WebP images are supported')
    if declared is not None and declared != mime:
        raise Rejected('Declared type does not match image content')
    return mime, body, width, height


def safe_filename(value):
    if not isinstance(value, str):
        return None
    name = re.sub(r'[^A-Za-z0-9._ -]', '_', os.path.basename(value.replace('\\', '/')))[:120].strip(' .')
    return name or None


# ------------------------------------------------------------------ storage
def migrate(con):
    con.execute('''create table if not exists assets (
        id text primary key, sha256 text not null unique, mime text not null,
        width integer not null, height integer not null, bytes integer not null,
        filename text, created_at real not null)''')
    for action in ('update', 'delete'):
        con.execute(f'''create trigger if not exists assets_no_{action} before {action} on assets
            begin select raise(abort,'Immutable asset record'); end''')


@contextmanager
def directory(create=False):
    # Open every component without following symlinks, including DATA_DIR ancestors.
    path = config.DATA_DIR.absolute() / 'assets'
    descriptor = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, component in enumerate(path.parts[1:]):
            if component in ('.', '..'):
                raise ValueError('Invalid asset root')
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
            raise ValueError('Asset directory must be private and owned by this user')
        yield descriptor
    except OSError as exc:
        raise ValueError('Unsafe or missing asset directory') from exc
    finally:
        os.close(descriptor)


def _read_at(descriptor, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() \
                or info.st_mode & 0o077 or info.st_size > limit:
            raise ValueError('Unsafe asset file')
        data = bytearray()
        while len(data) <= limit:
            part = os.read(fd, min(1 << 20, limit + 1 - len(data)))
            if not part:
                break
            data.extend(part)
        return bytes(data)
    finally:
        os.close(fd)


def store(con, data, declared=None, filename=None):
    """Caller owns the transaction. Content-addressed dedupe; opaque ids on disk."""
    mime, body, width, height = inspect(data, declared)
    digest = hashlib.sha256(body).hexdigest()
    existing = con.execute('select * from assets where sha256=?', (digest,)).fetchone()
    if existing:
        read(con, existing['id'])  # Re-verify the stored bytes before reuse.
        return dict(existing)
    identifier, temporary = uuid.uuid4().hex, '.upload-' + uuid.uuid4().hex
    with directory(create=True) as descriptor:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=descriptor)
        try:
            with os.fdopen(fd, 'wb') as target:
                target.write(body)
                target.flush()
                os.fsync(target.fileno())
            # Exclusive link: never replaces an existing pathname or follows a symlink.
            os.link(temporary, identifier, src_dir_fd=descriptor, dst_dir_fd=descriptor, follow_symlinks=False)
            os.fsync(descriptor)
        finally:
            try:
                os.unlink(temporary, dir_fd=descriptor)
            except FileNotFoundError:
                pass
    con.execute('insert into assets values(?,?,?,?,?,?,?,?)',
                (identifier, digest, mime, width, height, len(body), safe_filename(filename), time.time()))
    return dict(con.execute('select * from assets where id=?', (identifier,)).fetchone())


def metadata(con, asset_id):
    if not valid_id(asset_id):
        raise KeyError('Asset not found')
    row = con.execute('select * from assets where id=?', (asset_id,)).fetchone()
    if not row:
        raise KeyError('Asset not found')
    return dict(row)


def read(con, asset_id):
    row = metadata(con, asset_id)
    with directory() as descriptor:
        data = _read_at(descriptor, row['id'], MAX_BYTES)
    if len(data) != row['bytes'] or hashlib.sha256(data).hexdigest() != row['sha256']:
        raise ValueError('Asset bytes differ from their receipt')
    return row, data


def image_ids(body):
    found = []

    def visit(node):
        if isinstance(node, dict):
            if node.get('type') == 'image':
                found.append((node.get('attrs') or {}).get('asset'))
            for child in node.get('content') or []:
                visit(child)
    visit(body)
    return found


def validate_refs(con, body):
    if not con.execute("select 1 from sqlite_master where name='assets'").fetchone():
        if image_ids(body):
            raise ValueError('Image asset not found')
        return
    for asset_id in dict.fromkeys(image_ids(body)):
        if not valid_id(asset_id) or not con.execute('select 1 from assets where id=?', (asset_id,)).fetchone():
            raise ValueError('Image asset not found: ' + str(asset_id)[:40])


def describe(con, body):
    """Agent-safe metadata only: never bytes or paths."""
    result = []
    for asset_id in dict.fromkeys(image_ids(body)):
        try:
            row = metadata(con, asset_id)
        except KeyError:
            continue
        result.append({key: row[key] for key in ('id', 'mime', 'width', 'height', 'bytes')})
    return result
