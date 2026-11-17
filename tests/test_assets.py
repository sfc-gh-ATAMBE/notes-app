"""Step-6 local images: validation, private storage, serving, rich nodes, export, revisions/Undo, agent limits."""
import json
import os
import stat
import struct
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mn import assets, authorship, chat, chat_apply, config, db, meeting_document, richdoc, workspace, workspace_api
from tests import image_fixtures as fx
from tests import test_chat_apply


def chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


def png(width, height, idat=None, extra=b''):
    raw = b''.join(b'\x00' + b'\x10\x20\x30' * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)) + extra
            + chunk(b'IDAT', zlib.compress(raw) if idat is None else idat) + chunk(b'IEND', b''))


def image(asset_id, **attrs):
    return {'type': 'image', 'attrs': {'asset': asset_id, 'alt': 'Chart', **attrs}}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name).resolve()
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 'test.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        app = FastAPI()
        app.include_router(workspace_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def upload(self, data, mime='image/png', **params):
        return self.client.post('/api/assets', content=data, headers={'content-type': mime}, params=params)

    def stored(self, data=fx.PNG, mime='image/png'):
        response = self.upload(data, mime)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class ValidationTest(Base):
    def test_valid_formats_accepted_with_dimensions(self):
        for data, mime in ((fx.PNG, 'image/png'), (fx.JPG, 'image/jpeg'), (fx.WEBP_LOSSY, 'image/webp'),
                           (fx.WEBP_LOSSLESS, 'image/webp')):
            value = self.stored(data, mime)
            self.assertEqual((value['mime'], value['width'], value['height']), (mime, 6, 4))
            self.assertRegex(value['id'], '^[0-9a-f]{32}$')
        # Identical content is deduplicated to the same opaque id.
        self.assertEqual(self.stored()['id'], self.stored()['id'])

    def test_spoofed_and_unsupported_types_rejected(self):
        gif = b'GIF89a\x06\x00\x04\x00\x80\x00\x00' + b'\x00' * 20
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        cases = [(fx.PNG, 'image/jpeg', 422), (fx.JPG, 'image/png', 422), (gif, 'image/png', 422),
                 (gif, 'image/gif', 415), (svg, 'image/svg+xml', 415), (svg, 'image/png', 422),
                 (b'<script>alert(1)</script>', 'image/webp', 422), (b'/etc/passwd', 'image/png', 422),
                 (b'https://example.com/a.png', 'image/png', 422), (fx.PNG, 'text/html', 415),
                 (b'%PDF' + fx.PNG, 'image/png', 422), (b'', 'image/png', 422)]
        for data, mime, code in cases:
            self.assertEqual(self.upload(data, mime).status_code, code, (data[:12], mime))
        with db.connect() as con:
            self.assertEqual(con.execute('select count(*) from assets').fetchone()[0], 0)

    def test_truncated_and_corrupt_rejected(self):
        bad_crc = bytearray(fx.PNG)
        bad_crc[30] ^= 0xFF
        broken = [fx.PNG[:-12], fx.PNG[:40], bytes(bad_crc), png(6, 4, idat=b'not zlib'),
                  png(6, 4, idat=zlib.compress(b'\x00' * 10)),          # too little image data
                  png(6, 4, idat=zlib.compress(b'\x09' * 76)),          # invalid filter type
                  fx.PNG + b'<script>',                                  # trailing polyglot
                  png(6, 4, extra=chunk(b'acTL', b'\x00' * 8))]          # animated
        for data in broken:
            self.assertEqual(self.upload(data).status_code, 422)
        for data in (fx.JPG[:-2], fx.JPG[:300], fx.JPG + b'trailing', fx.JPG[:2] + b'\xff\xd9'):
            self.assertEqual(self.upload(data, 'image/jpeg').status_code, 422)
        for data in (fx.WEBP_LOSSY[:-10], fx.WEBP_LOSSLESS[:30], fx.WEBP_LOSSY + b'xx'):
            self.assertEqual(self.upload(data, 'image/webp').status_code, 422)

    def test_byte_and_pixel_limits_and_bomb(self):
        oversized = fx.PNG + b'\x00' * assets.MAX_BYTES
        self.assertEqual(self.upload(oversized).status_code, 413)
        for width, height in ((assets.MAX_DIMENSION + 1, 1), (8000, 8000), (0, 4)):
            with self.assertRaises(assets.Rejected):
                assets.inspect(png(width, height, idat=zlib.compress(b'\x00')))
        # Decompression bomb: tiny declared image, ~64 MB of compressed zeros; refused while streaming.
        bomb = png(10, 10, idat=zlib.compress(b'\x00' * (64 << 20), 9))
        self.assertLess(len(bomb), assets.MAX_BYTES)
        started = time.monotonic()
        with self.assertRaisesRegex(assets.Rejected, 'exceeds its dimensions'):
            assets.inspect(bomb)
        self.assertLess(time.monotonic() - started, 5)
        with self.assertRaises(assets.Rejected):
            assets.inspect(b'RIFF' + struct.pack('<I', 22) + b'WEBPVP8L' + struct.pack('<I', 5) + b'\x2f' + b'\xff' * 4 + b'\x00' * 6)

    def test_metadata_is_stripped(self):
        exif = b'Exif\x00\x00MM\x00*GPSLatitude 37.4N secret'
        jpeg = fx.JPG[:2] + b'\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif \
            + b'\xff\xfe' + struct.pack('>H', 9) + b'comment' + fx.JPG[2:]
        _, body, width, _ = assets.inspect(jpeg, 'image/jpeg')
        self.assertEqual(width, 6)
        self.assertNotIn(b'GPS', body)
        self.assertNotIn(b'Exif', body)
        self.assertNotIn(b'comment', body)
        tagged = png(6, 4, extra=chunk(b'tEXt', b'Comment\x00GPS secret') + chunk(b'eXIf', b'MM\x00*GPS'))
        _, body, _, _ = assets.inspect(tagged)
        self.assertNotIn(b'GPS', body)
        self.assertEqual(body, png(6, 4))
        # WebP: EXIF/XMP chunks removed and their VP8X flags cleared.
        exif_chunk = b'EXIF' + struct.pack('<I', 8) + b'GPSdata!'
        riff = fx.WEBP_LOSSY[8:] + exif_chunk
        flagged = bytearray(b'RIFF' + struct.pack('<I', len(riff)) + riff)
        flagged[20] |= 0x08
        _, body, _, _ = assets.inspect(bytes(flagged), 'image/webp')
        self.assertNotIn(b'GPS', body)
        self.assertEqual(body[20] & 0x0C, 0)
        self.assertEqual(struct.unpack('<I', body[4:8])[0] + 8, len(body))


class StorageTest(Base):
    def test_private_permissions_and_outside_sqlite(self):
        value = self.stored(fx.JPG, 'image/jpeg')
        directory = self.path / 'assets'
        file = directory / value['id']
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(file.read_bytes()[:2], b'\xff\xd8')
        self.assertEqual([name for name in os.listdir(directory)], [value['id']])
        with db.connect() as con:
            row = dict(con.execute('select * from assets').fetchone())
            self.assertEqual(set(row), {'id', 'sha256', 'mime', 'width', 'height', 'bytes', 'filename', 'created_at'})
            with self.assertRaises(Exception):
                con.execute('update assets set mime=? where id=?', ('image/png', value['id']))

    def test_symlinked_directory_and_file_refused(self):
        outside = self.path / 'outside'
        outside.mkdir(mode=0o700)
        os.symlink(outside, self.path / 'assets')
        self.assertEqual(self.upload(fx.PNG).status_code, 500)
        self.assertEqual(os.listdir(outside), [])
        os.unlink(self.path / 'assets')
        value = self.stored()
        target = self.path / 'assets' / value['id']
        (outside / 'x').write_bytes(target.read_bytes())
        os.chmod(outside / 'x', 0o600)
        target.unlink()
        os.symlink(outside / 'x', target)
        self.assertEqual(self.client.get('/api/assets/' + value['id']).status_code, 404)

    def test_filename_is_sanitized_display_only(self):
        value = \
            self.upload(fx.PNG, filename='../../etc/<b>pass wd</b>.png').json()
        self.assertEqual(value['filename'], 'b_.png')  # Basename only, unsafe characters replaced.
        self.assertFalse((self.path / 'etc').exists())


class ServeTest(Base):
    def test_headers_and_bytes(self):
        value = self.stored(fx.WEBP_LOSSY, 'image/webp')
        response = self.client.get('/api/assets/' + value['id'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['content-type'], 'image/webp')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertTrue(response.headers['cache-control'].startswith('private'))
        self.assertEqual(response.headers['content-disposition'], f'inline; filename="{value["id"]}.webp"')
        self.assertEqual(response.content, fx.WEBP_LOSSY)

    def test_unknown_and_traversal_ids_404(self):
        self.stored()
        for asset_id in ('0' * 32, 'A' * 32, 'meetings.db', '..', '%2e%2e%2fmeetings.db', '..%2fconfig.json', 'x' * 33):
            self.assertIn(self.client.get('/api/assets/' + asset_id).status_code, (404,), asset_id)

    def test_tampered_bytes_not_served(self):
        value = self.stored()
        file = self.path / 'assets' / value['id']
        os.chmod(file, 0o600)
        data = bytearray(file.read_bytes())
        data[-5] ^= 1
        file.write_bytes(bytes(data))
        self.assertEqual(self.client.get('/api/assets/' + value['id']).status_code, 404)


class RichDocTest(Base):
    def test_image_node_validation(self):
        good = {'type': 'doc', 'content': [image('a' * 32, caption='Q3', width=6, height=4)]}
        richdoc.validate(good)
        bad = [{'src': 'https://example.com/x.png'}, {'asset': '../x'}, {'asset': 'A' * 32},
               {'alt': 'x' * 501}, {'caption': 5}, {'width': 0}, {'height': 9000}, {'title': 'x'}]
        for override in bad:
            node = image('a' * 32)
            node['attrs'].update(override)
            with self.assertRaises(ValueError, msg=override):
                richdoc.validate({'type': 'doc', 'content': [node]})
        with self.assertRaises(ValueError):
            richdoc.validate({'type': 'doc', 'content': [{**image('a' * 32), 'content': [{'type': 'text', 'text': 'x'}]}]})
        with self.assertRaises(ValueError):
            richdoc.validate({'type': 'doc', 'content': [{'type': 'paragraph', 'content': [image('a' * 32)]}]})

    def test_unknown_asset_rejected_on_save(self):
        unknown = {'type': 'doc', 'content': [image('b' * 32)]}
        with self.assertRaisesRegex(ValueError, 'Image asset not found'):
            workspace.create_page('Doc', 'other', unknown, deliverable=True)
        page = workspace.create_page('Doc', 'other', richdoc.from_markdown('Hi'))
        with self.assertRaisesRegex(ValueError, 'Image asset not found'):
            workspace.update_page(page['id'], 0, {'body': unknown})
        mid = db.create_meeting('Sync', start_ts=time.time())
        with self.assertRaisesRegex(ValueError, 'Image asset not found'):
            meeting_document.update(mid, 0, unknown)
        asset_id = self.stored()['id']
        body = {'type': 'doc', 'content': [image(asset_id)]}
        self.assertEqual(workspace.update_page(page['id'], 0, {'body': body})['body'], body)
        saved = meeting_document.update(mid, meeting_document.read(mid)['revision'], body)
        self.assertEqual(saved['body']['content'][0], image(asset_id))
        self.assertEqual(meeting_document.read(mid)['body']['content'][0], image(asset_id))

    def test_markdown_export_and_import(self):
        asset_id = self.stored()['id']
        body = {'type': 'doc', 'content': [{'type': 'paragraph', 'content': [{'type': 'text', 'text': 'Intro'}]},
                                           image(asset_id, alt='Revenue [chart]', caption='Figure 1')]}
        self.assertEqual(richdoc.to_markdown(body), f'Intro\n\n![Revenue \\[chart\\]](assets/{asset_id})\n*Figure 1*')
        page = workspace.create_page('Report', 'other', body, deliverable=True)
        path = workspace.export_page(page)
        text = path.read_text()
        self.assertIn(f'![Revenue \\[chart\\]](assets/{asset_id}.png)', text)
        copy = path.parent / 'assets' / (asset_id + '.png')
        self.assertEqual(copy.read_bytes(), fx.PNG)
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        # Import never turns markdown images (remote or local) into nodes or links.
        for source in ('![x](https://evil.example/a.png)', f'![x](assets/{asset_id}.png)'):
            imported = richdoc.from_markdown(source)
            self.assertNotIn('image', json.dumps(imported))
            self.assertNotIn('link', json.dumps(imported))
            self.assertEqual(richdoc.to_markdown(imported, plain=True), source)

    def test_image_only_document_not_empty(self):
        asset_id = self.stored()['id']
        body = {'type': 'doc', 'content': [image(asset_id, alt='', caption=None)]}
        richdoc.validate(body)
        self.assertEqual(richdoc.to_markdown(body, plain=True), '[Image]')
        self.assertFalse(chat_apply.blank(body))
        self.assertEqual(richdoc.to_markdown({'type': 'doc', 'content': [image(asset_id, caption='Q3 chart')]}, plain=True),
                         'Chart - Q3 chart')
        page = workspace.create_page('Image only', 'other', body, deliverable=True)
        self.assertEqual(workspace.read_page(page['id'])['body'], body)


class AgentImageTest(unittest.TestCase):
    """Reuses the Step-5 harness (disposable DB, scripted model) without re-running its tests."""

    def setUp(self):
        self.h = test_chat_apply.ApplyTest('test_qa_without_edit_intent_never_writes')
        self.h.setUp()
        # Descriptor-relative asset storage refuses the macOS /var symlink ancestor.
        root = Path(self.h.temp.name).resolve()
        self.patches = [patch.object(config, 'DATA_DIR', root), patch.object(db, 'DB_PATH', root / 'test.sqlite')]
        for item in self.patches:
            item.start()
        with db.connect() as con:
            con.execute('begin immediate')
            self.asset = assets.store(con, fx.PNG)['id']
            self.other_asset = assets.store(con, fx.JPG)['id']
        self.body = {'type': 'doc', 'content': [
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'Keep me.'}]}, image(self.asset, width=6, height=4)]}
        self.page = workspace.create_page('Visual brief', 'other', self.body, deliverable=True)
        self.ref = 'page:' + self.page['id']

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.h.tearDown()

    def turn(self, *outputs):
        return self.h.run_turn(self.h.submit('Append a caption and a note', self.ref), *outputs)

    def test_agent_context_has_metadata_not_bytes(self):
        state, _, model = self.turn({'action': 'answer', 'text': 'ok'})
        self.assertEqual(state['state'], 'completed')
        prompt = model.prompts[0]
        self.assertIn(self.asset, prompt)
        self.assertIn('"mime": "image/png"', prompt.replace('":"', '": "'))
        self.assertNotIn('IHDR', prompt)
        self.assertNotIn('/api/assets', prompt)

    def test_agent_moves_and_captions_existing_image_then_undo(self):
        state, events, _ = self.turn({'action': 'edit', 'summary': 'Caption and move', 'operations': [
            {'op': 'delete_block', 'index': 1},
            {'op': 'insert_after', 'index': -1, 'blocks': [{'type': 'image', 'asset': self.asset, 'alt': 'Chart', 'caption': 'Q3 view'}]},
            {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Added note.'}]}]}]})
        applied = [event['payload'] for event in events if event['kind'] == 'applied']
        self.assertEqual(len(applied), 1, events)
        body = workspace.read_page(self.page['id'])['body']
        self.assertEqual(body['content'][0]['content'][0]['text'], authorship.BYLINES[3])
        self.assertEqual(body['content'][1], {'type': 'image', 'attrs': {'asset': self.asset, 'alt': 'Chart', 'width': 6,
                                                                         'height': 4, 'caption': 'Q3 view'}})
        with db.connect() as con:
            revisions = [json.loads(row[0]) for row in con.execute(
                'select body_json from note_page_revisions where page_id=? order by revision', (self.page['id'],))]
        self.assertEqual(revisions[0], self.body)
        undone = chat.transaction(chat_apply.undo, applied[0]['request_id'], 'u-img', self.h.pin(self.ref))
        self.assertEqual(undone['revision_after'], applied[0]['revision_after'] + 1)
        self.assertEqual(workspace.read_page(self.page['id'])['body'], self.body)

    def test_agent_cannot_invent_or_borrow_asset_ids(self):
        for asset_id in ('c' * 32, self.other_asset, '../etc/passwd'):
            state, events, _ = self.turn({'action': 'edit', 'summary': 'x', 'operations': [
                {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'image', 'asset': asset_id, 'alt': 'x'}]}]})
            self.assertFalse([event for event in events if event['kind'] == 'applied'], events)
            self.assertEqual(workspace.read_page(self.page['id'])['body'], self.body)
        state, events, _ = self.turn({'action': 'edit', 'summary': 'x', 'operations': [
            {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'image', 'asset': self.asset, 'src': 'https://x.test/a.png'}]}]})
        self.assertFalse([event for event in events if event['kind'] == 'applied'], events)


if __name__ == '__main__':
    unittest.main()
