"""Step 7 explicit Google Docs publish. Temp DB, mocked Nova sessions only: no network, no real Docs."""
import ast
import base64
import json
import re
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mn import assets, chat, config, db, nova, publish, richdoc, workspace, workspace_api
from tests import image_fixtures as fx

DOC_ID = '1AbCdEfGhIjKlMnOpQrStUvWxYz012345'
SCHEMA = {'name': 'create_file', 'annotations': {'readOnlyHint': False},
          'inputSchema': {'type': 'object', 'required': ['name', 'content'],
                          'properties': {key: {'type': 'string'} for key in
                                         ('content', 'mimeType', 'name', 'parentId', 'sourceMimeType')}
                          | {'confirmExternalDestination': {'type': 'boolean'}}}}


class FakeSession:
    instances = []

    def __init__(self, server, timeout=60, tools=None, result=None, error=None, before=None):
        self.server, self.calls = server, []
        self._tools = {'create_file': SCHEMA} if tools is None else tools
        self.result = {'content': [{'type': 'text', 'text': json.dumps({'id': DOC_ID, 'mimeType': publish.DOC_MIME})}]} \
            if result is None else result
        self.error, self.before = error, before
        FakeSession.instances.append(self)

    def tools(self):
        return self._tools

    def read_only(self, name):
        return nova.READ_ONLY.match(name) and (self._tools.get(name, {}).get('annotations') or {}).get('readOnlyHint') is not False

    def rpc(self, method, params, notify=False, timeout=60):
        self.calls.append((method, params))
        if self.before:
            self.before()
        if self.error:
            raise self.error
        return self.result

    def call(self, name, args, timeout=60):
        if not self.read_only(name):
            raise PermissionError(name)
        self.calls.append(('read', name, args))
        return self.read_result

    def call_json(self, name, args, timeout=60):
        return json.loads(self.call(name, args))


def factory(**kwargs):
    return lambda server, timeout=60: FakeSession(server, timeout, **kwargs)


def text(value, *marks):
    return {'type': 'text', 'text': value, **({'marks': list(marks)} if marks else {})}


def para(*nodes):
    return {'type': 'paragraph', 'content': list(nodes)}


class Base(unittest.TestCase):
    def setUp(self):
        FakeSession.instances = []
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name).resolve()
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 'test.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        app = FastAPI()
        app.include_router(workspace_api.router)
        self.client = TestClient(app)
        publish._capability.update(text_publishing='not_inspected', reason='Connector not inspected yet', inspected_at=None)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def page(self, body, title='Launch brief'):
        return workspace.create_page(title, 'other', body, deliverable=True)

    def cite(self, target_ref, quote='Revenue grew 12%'):
        key = uuid.uuid4().hex
        with db.connect() as con:
            con.execute('insert into chat_citations values(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (key, target_ref, 's1', 'page:src', 'Finance notes', json.dumps(3), 'a' * 64, None, quote,
                         json.dumps({'section': 'body', 'char_start': 0, 'char_end': len(quote)}),
                         json.dumps({'kind': 'untimed'}), 1700000000, 1700000000))
        return key

    def review(self, ref, revision=None, status=200):
        response = self.client.post('/api/publish/review', json={'ref': ref, **({'revision': revision} if revision is not None else {})})
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def confirm(self, token, key='idem-0001', text_only=False, session=None, status=200):
        with patch.object(nova, 'Session', session or factory()):
            response = self.client.post('/api/publish/confirm', json={'review_token': token, 'idempotency_key': key,
                                                                      'allow_text_only': text_only})
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def sent(self):
        return [params for instance in FakeSession.instances for method, params in
                [c for c in instance.calls if c[0] == 'tools/call']]


class Capability(Base):
    def status(self, sess):
        with patch.object(nova, 'Session', sess):
            return self.client.get('/api/publish/capability?inspect=true').json()

    def test_default_not_inspected_and_image_unverified(self):
        value = self.client.get('/api/publish/capability').json()
        self.assertEqual((value['text_publishing'], value['image_publishing']), ('not_inspected', 'unverified'))

    def test_supported(self):
        self.assertEqual(self.status(factory())['text_publishing'], 'supported')
        self.assertEqual(self.sent(), [])  # inspection is read-only tools/list only

    def test_missing_tool(self):
        value = self.status(factory(tools={}))
        self.assertEqual(value['text_publishing'], 'unsupported')
        self.assertIn('no create_file', value['reason'])

    def test_schema_mismatch(self):
        for broken in ({**SCHEMA, 'annotations': {'readOnlyHint': True}},
                       {**SCHEMA, 'inputSchema': {'required': ['name', 'content', 'parentId'], 'properties': SCHEMA['inputSchema']['properties']}},
                       {**SCHEMA, 'inputSchema': {'required': ['name'], 'properties': {'name': {'type': 'string'}}}}):
            self.assertEqual(self.status(factory(tools={'create_file': broken}))['text_publishing'], 'unsupported')

    def test_login_required_never_logs_in(self):
        def raises(server, timeout=60):
            raise nova.LoginRequired('run: mn connect drive')
        with patch.object(nova, 'login', side_effect=AssertionError('no login')), \
                patch.object(nova, 'start_signin', side_effect=AssertionError('no login')):
            self.assertEqual(self.status(raises)['text_publishing'], 'sign_in_required')


class Html(Base):
    def render(self, body, title='T'):
        page = self.page(body, title)
        with db.connect() as con:
            return publish.render(con, 'page:' + page['id'], body, title, images=False)[0], page

    def test_escaping(self):
        hostile = '<img src=x onerror=alert(1)><script>x</script>'
        out, _ = self.render(richdoc.from_markdown('para'), title=hostile)
        page_body = {'type': 'doc', 'content': [para(text(hostile)), {'type': 'codeBlock', 'content': [text('</code><b>')]}]}
        out2, _ = self.render(page_body)
        for value in (out, out2):
            self.assertNotIn('<script>', value)
            self.assertNotIn('<img src=x', value)
        self.assertIn('&lt;script&gt;', out2)
        self.assertIn('&lt;/code&gt;&lt;b&gt;', out2)

    def test_structure_and_links(self):
        body = {'type': 'doc', 'content': [
            {'type': 'heading', 'attrs': {'level': 2}, 'content': [text('Head')]},
            {'type': 'bulletList', 'content': [{'type': 'listItem', 'content': [para(text('a')), {'type': 'orderedList', 'content': [
                {'type': 'listItem', 'content': [para(text('nested'))]}]}]}]},
            {'type': 'taskList', 'content': [{'type': 'taskItem', 'attrs': {'checked': True}, 'content': [para(text('done'))]}]},
            {'type': 'blockquote', 'content': [para(text('q'))]},
            para(text('web', {'type': 'link', 'attrs': {'href': 'https://example.com/x?a=1&b="2"'}}),
                 text('mail', {'type': 'link', 'attrs': {'href': 'mailto:a@b.co'}}))]}
        out, _ = self.render(body)
        self.assertIn('<h2>Head</h2>', out)
        self.assertRegex(out, r'<ul><li><p>a</p><ol><li><p>nested</p></li></ol></li></ul>')
        self.assertIn('<li>[x] <p>done</p></li>', out)
        self.assertIn('<blockquote>', out)
        self.assertIn('href="https://example.com/x?a=1&amp;b=&quot;2&quot;"', out)
        self.assertIn('href="mailto:a@b.co"', out)

    def test_unsafe_link_dropped(self):
        body = {'type': 'doc', 'content': [para(text('x', {'type': 'link', 'attrs': {'href': 'https://ok.example'}}))]}
        page = self.page(body)
        bad = json.loads(json.dumps(body).replace('https://ok.example', 'javascript:alert(1)'))
        with patch.object(richdoc, 'validate'), db.connect() as con:
            out = publish.render(con, 'page:' + page['id'], bad, 'T', images=False)[0]
        self.assertNotIn('javascript', out)

    def test_internal_ref_as_text(self):
        target = self.page(richdoc.from_markdown('x'), title='Finance <notes>')
        from mn import context_refs
        href = context_refs.href('page:' + target['id'])
        body = {'type': 'doc', 'content': [para(text('see', {'type': 'link', 'attrs': {'href': href}}))]}
        out, _ = self.render(body)
        self.assertNotIn('href="' + href, out)
        self.assertIn('Finance &lt;notes&gt;', out)
        self.assertIn('page:' + target['id'], out)
        self.assertIn('not accessible to external readers', out)

    def test_endnotes_match_local_and_sources_last(self):
        doc = self.page(richdoc.from_markdown('placeholder'))
        ref = 'page:' + doc['id']
        first, second = self.cite(ref, 'first'), self.cite(ref, 'second')
        body = {'type': 'doc', 'content': [
            para(text('B claim', {'type': 'citation', 'attrs': {'ids': second}})),
            para(text('A claim', {'type': 'citation', 'attrs': {'ids': first + ' ' + second}}))]}
        workspace.update_page(doc['id'], doc['revision'], {'body': body})
        with db.connect() as con:
            con.execute('insert into chat_document_sources values(?,?,?,?)',
                        (ref, 99, json.dumps([{'ref': 'page:src', 'title': 'Finance notes', 'versions': []}]), 1))
            out = publish.render(con, ref, body, 'T', images=False)[0]
            local = __import__('mn.chat_apply', fromlist=['x']).endnotes(con, ref)
        self.assertEqual([(n['number'], n['id']) for n in local['endnotes']], [(1, second), (2, first)])
        self.assertIn('B claim<sup><a href="#endnote-1">[1]</a></sup>', out)
        self.assertIn('A claim<sup><a href="#endnote-2">[2]</a></sup><sup><a href="#endnote-1">[1]</a></sup>', out)
        self.assertLess(out.index('<li id="endnote-1">&quot;second'), out.index('<li id="endnote-2">&quot;first'))
        self.assertLess(out.index('Endnotes'), out.index('Sources consulted'))
        self.assertGreater(out.index('Sources consulted'), out.rindex('endnote-'))

    def test_size_cap(self):
        with patch.object(publish, 'MAX_HTML_BYTES', 500):
            page = self.page(richdoc.from_markdown('x' * 600))
            self.assertEqual(self.client.post('/api/publish/review', json={'ref': 'page:' + page['id']}).status_code, 422)


class Images(Base):
    def image_page(self):
        with db.connect() as con:
            asset = assets.store(con, fx.PNG, 'image/png')
        body = {'type': 'doc', 'content': [para(text('before')), {'type': 'image', 'attrs': {'asset': asset['id'], 'alt': 'Chart'}}]}
        return self.page(body), asset

    def test_blocked_when_unverified_and_text_only_records(self):
        page, _ = self.image_page()
        value = self.review('page:' + page['id'])
        self.assertEqual(value['image_status'], 'blocked')
        self.assertIsNone(value['html_sha256'])
        self.assertTrue(value['text_only_available'])
        blocked = self.confirm(value['review_token'], status=422)
        self.assertEqual(blocked['detail']['status'], 'blocked')
        self.assertEqual(self.sent(), [])
        job = self.confirm(value['review_token'], key='idem-text', text_only=True)
        self.assertEqual(job['state'], 'published')
        self.assertTrue(job['text_only'])
        self.assertFalse(job['images_included'])
        self.assertEqual(job['detail']['images_omitted'], 1)
        content = self.sent()[0]['arguments']['content']
        self.assertNotIn('<img', content)
        self.assertIn('image(s) from the local document were omitted', content)

    def test_verified_route_embeds_verified_bytes(self):
        page, asset = self.image_page()
        with db.connect() as con:
            with self.assertRaises(PermissionError):
                publish.record_image_verification(con, DOC_ID, {'verified': True})
            publish.record_image_verification(con, DOC_ID, {'verified': True}, _verifier=publish._VERIFIER)
        value = self.review('page:' + page['id'])
        self.assertEqual(value['image_status'], 'included')
        self.assertEqual(value['image_asset_hashes'], [asset['sha256']])
        job = self.confirm(value['review_token'])
        self.assertTrue(job['images_included'])
        content = self.sent()[0]['arguments']['content']
        self.assertIn('src="data:image/png;base64,' + base64.b64encode(fx.PNG).decode() + '"', content)

    def test_tampered_asset_refused(self):
        page, asset = self.image_page()
        with db.connect() as con:
            publish.record_image_verification(con, DOC_ID, {'verified': True}, _verifier=publish._VERIFIER)
        (config.DATA_DIR / 'assets' / asset['id']).write_bytes(fx.PNG[:-1] + b'x')
        self.assertEqual(self.client.post('/api/publish/review', json={'ref': 'page:' + page['id']}).status_code, 422)


class Flow(Base):
    def ready(self):
        page = self.page(richdoc.from_markdown('Hello world'))
        return page, self.review('page:' + page['id'])

    def test_exact_args(self):
        page, value = self.ready()
        job = self.confirm(value['review_token'])
        self.assertEqual(job['state'], 'published')
        self.assertEqual(job['url'], f'https://docs.google.com/document/d/{DOC_ID}/edit')
        (call,) = self.sent()
        self.assertEqual(call['name'], 'create_file')
        args = call['arguments']
        self.assertEqual(set(args), {'name', 'content', 'mimeType', 'sourceMimeType'})
        self.assertEqual((args['name'], args['mimeType'], args['sourceMimeType']),
                         ('Launch brief', 'application/vnd.google-apps.document', 'text/html'))
        self.assertIn('Publication id: ' + job['marker'], args['content'])
        self.assertEqual(publish.sha(args['content']), job['html_sha256'])
        self.assertEqual(value['destination'], 'My Drive (private, not shared)')
        receipts = self.client.get('/api/publish/receipts', params={'ref': 'page:' + page['id']}).json()['receipts']
        self.assertEqual([(r['doc_id'], r['revision']) for r in receipts], [(DOC_ID, page['revision'])])

    def test_stale_revision(self):
        page, value = self.ready()
        workspace.update_page(page['id'], page['revision'], {'body': richdoc.from_markdown('changed')})
        self.confirm(value['review_token'], status=409)
        self.review('page:' + page['id'], revision=page['revision'], status=409)
        self.assertEqual(self.sent(), [])

    def test_unsaved_lease_refuses_review(self):
        page = self.page(richdoc.from_markdown('x'))
        with db.connect() as con:
            __import__('mn.chat_apply', fromlist=['x']).page_activity(con, page['id'], page['revision'])
        self.review('page:' + page['id'], status=409)

    def test_only_page_refs(self):
        self.review('document:abc', status=422)

    def test_idempotency(self):
        page, value = self.ready()
        first = self.confirm(value['review_token'])
        again = self.confirm(value['review_token'])
        self.assertEqual(first, again)
        self.assertEqual(len(self.sent()), 1)
        other = self.review('page:' + page['id'])
        workspace.update_page(page['id'], page['revision'], {'title': 'Renamed'})
        renamed = self.review('page:' + page['id'])
        self.confirm(renamed['review_token'], key='idem-0001', status=409)
        self.assertEqual(len(self.sent()), 1)
        self.assertTrue(other)

    def test_double_click_single_dispatch(self):
        _, value = self.ready()
        gate, results = threading.Event(), []

        def slow():
            gate.wait(2)

        sess = factory(before=slow)

        def go():
            with db.connect():
                pass
            results.append(publish.confirm(value['review_token'], 'idem-dbl00', factory=sess))
        thread = threading.Thread(target=go)
        thread.start()
        for _ in range(200):
            with db.connect() as con:
                if con.execute("select state from publish_jobs").fetchone() == ('dispatching',) or \
                        (con.execute("select state from publish_jobs").fetchone() or [None])[0] == 'dispatching':
                    break
            threading.Event().wait(0.01)
        second = publish.confirm(value['review_token'], 'idem-dbl00', factory=sess)
        self.assertEqual(second['state'], 'dispatching')
        gate.set()
        thread.join(3)
        self.assertEqual(results[0]['state'], 'published')
        self.assertEqual(len(self.sent()), 1)

    def test_dispatching_persisted_before_call(self):
        _, value = self.ready()
        seen = []

        def check():
            with db.connect() as con:
                seen.append(con.execute('select state, dispatched_at from publish_jobs').fetchone()[:])
        self.confirm(value['review_token'], session=factory(before=check))
        self.assertEqual(seen[0][0], 'dispatching')
        self.assertIsNotNone(seen[0][1])

    def test_timeout_unknown_no_retry(self):
        _, value = self.ready()
        job = self.confirm(value['review_token'], session=factory(error=TimeoutError()))
        self.assertEqual(job['state'], 'unknown')
        again = self.confirm(value['review_token'], session=factory())
        self.assertEqual(again['state'], 'unknown')
        self.assertEqual(len(self.sent()), 1)

    def test_unparseable_response_unknown(self):
        for result in ({'content': [{'type': 'text', 'text': 'Created your file!'}]},
                       {'content': [{'type': 'text', 'text': json.dumps({'id': DOC_ID, 'mimeType': 'text/html'})}]},
                       {'content': [{'type': 'text', 'text': json.dumps({'id': DOC_ID}) + ' https://docs.google.com/document/d/ZZZZZZZZZZZZZZZZZZZZZZZZ/edit'}]}):
            FakeSession.instances = []
            _, value = self.ready()
            job = self.confirm(value['review_token'], key='idem-' + uuid.uuid4().hex[:8], session=factory(result=result))
            self.assertEqual(job['state'], 'unknown', result)
            self.assertIsNone(job['doc_id'])

    def test_url_response_parsed(self):
        _, value = self.ready()
        result = {'content': [{'type': 'text', 'text': 'Created https://docs.google.com/document/d/' + DOC_ID + '/edit'}]}
        self.assertEqual(self.confirm(value['review_token'], session=factory(result=result))['doc_id'], DOC_ID)

    def test_preflight_failure_not_dispatched_then_retry(self):
        _, value = self.ready()
        job = self.confirm(value['review_token'], session=factory(tools={}))
        self.assertEqual(job['state'], 'not_dispatched')
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.confirm(value['review_token'])['state'], 'published')

    def test_recovery(self):
        _, value = self.ready()
        crash = factory(error=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            publish.confirm(value['review_token'], 'idem-crash1', factory=crash)
        with db.connect() as con:
            self.assertEqual(publish.job(con, 'idem-crash1')['state'], 'dispatching')
        chat.transaction(chat.recover)
        with db.connect() as con:
            self.assertEqual(publish.job(con, 'idem-crash1')['state'], 'unknown')
        self.assertEqual(publish.confirm(value['review_token'], 'idem-crash1', factory=factory())['state'], 'unknown')
        self.assertEqual(len(self.sent()), 1)

    def test_reconcile(self):
        _, value = self.ready()
        job = self.confirm(value['review_token'], session=factory(error=TimeoutError()))
        url = '/api/publish/jobs/' + job['idempotency_key'] + '/reconcile'
        for bad in ('https://evil.example/document/d/' + DOC_ID, 'https://docs.google.com/spreadsheets/d/' + DOC_ID,
                    'javascript:alert(1)//https://docs.google.com/document/d/' + DOC_ID):
            self.assertEqual(self.client.post(url, json={'url': bad}).status_code, 422)
        done = self.client.post(url, json={'url': f'https://docs.google.com/document/d/{DOC_ID}/edit'}).json()
        self.assertEqual((done['state'], done['doc_id']), ('reconciled', DOC_ID))
        self.assertEqual(self.client.post(url, json={'url': f'https://docs.google.com/document/d/{DOC_ID}'}).status_code, 409)

    def test_marker_reconcile_requires_single_hit(self):
        _, value = self.ready()
        job = self.confirm(value['review_token'], session=factory(error=TimeoutError()))
        tools = {'create_file': SCHEMA, 'search_file_contents': {'name': 'search_file_contents'}}

        def sess(hits):
            def make(server, timeout=60):
                s = FakeSession(server, timeout, tools=tools)
                s.read_result = json.dumps({'files': hits})
                return s
            return make
        hit = {'id': DOC_ID, 'mimeType': publish.DOC_MIME}
        two = publish.find_by_marker(job['idempotency_key'], factory=sess([hit, {**hit, 'id': 'X' * 25}]))
        self.assertEqual(two['state'], 'unknown')
        one = publish.find_by_marker(job['idempotency_key'], factory=sess([hit]))
        self.assertEqual((one['state'], one['doc_id']), ('reconciled', DOC_ID))
        searched = [c for s in FakeSession.instances for c in s.calls if c[0] == 'read']
        self.assertTrue(all(c[2]['terms'] == [job['marker']] for c in searched))


class Guards(Base):
    def test_verify_image_route_requires_confirm(self):
        for value in (False, None, 'yes', 1):
            with self.assertRaises(PermissionError):
                publish.verify_image_route(confirm=value, factory=factory())
        self.assertEqual(FakeSession.instances, [])

    def test_verify_image_route_mocked(self):
        def make(server, timeout=60):
            s = FakeSession(server, timeout, tools={'create_file': SCHEMA, 'get_doc_content': {'name': 'get_doc_content'}})
            s.read_result = json.dumps({'body': {'content': [{'paragraph': {'elements': [{'inlineObjectElement': {}}]}}]}})
            return s
        out = publish.verify_image_route(confirm=True, factory=make)
        self.assertTrue(out['verified'])
        self.assertEqual(self.client.get('/api/publish/capability').json()['image_publishing'], 'verified')
        self.assertIn('data:image/png;base64,', self.sent()[0]['arguments']['content'])

    def test_cli_refuses_without_confirm(self):
        from mn import cli
        with patch.object(publish, 'verify_image_route', side_effect=AssertionError('must not run')):
            self.assertEqual(cli.main(['publish-verify-images']), 2)

    def test_cli_other_commands_reach_shared_db_init(self):
        # Regression: a function-local `from . import db` in the publish branch made
        # `db` local to main() and crashed every other command, including `serve`.
        import ast
        from mn import cli
        main = next(node for node in ast.parse(Path(cli.__file__).read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == 'main')
        local = {alias.asname or alias.name for node in ast.walk(main)
                 if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
        self.assertNotIn('db', local)
        with patch.object(cli.db, 'init', side_effect=SystemExit('reached db.init')):
            with self.assertRaisesRegex(SystemExit, 'reached db.init'):
                cli.main(['list'])

    def test_nova_call_still_read_only(self):
        s = FakeSession('drive')
        s.call = nova.Session.call.__get__(s)
        with self.assertRaises(PermissionError):
            s.call('create_file', {})
        self.assertNotIn('create_file', (Path(publish.__file__).parent / 'task_sources.py').read_text())

    def test_agent_cannot_publish(self):
        root = Path(publish.__file__).parent
        for name in ('chat_agent.py', 'chat_api.py', 'chat_apply.py', 'chat_authoring.py', 'static/chat.js'):
            source = (root / name).read_text()
            self.assertNotRegex(source, r'\bpublish(?:_api)?\.|import[^\n]*\bpublish|/api/publish|create_file|MNPublish', name)
        tree = ast.parse((root / 'publish.py').read_text())
        rpc_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'rpc']
        for call in rpc_calls:  # every remote write uses the fixed TOOL constant and server-built args
            self.assertEqual(ast.unparse(call.args[1]).split(',')[0], "{'name': TOOL")
            self.assertIn('create_args(', ast.unparse(call.args[1]))
        for forbidden in ('share_file', 'insert_doc_image', 'parentId', 'delete_file', 'trash_file', 'move_file', 'batch_update_doc'):
            self.assertNotIn("'" + forbidden + "'", (root / 'publish.py').read_text())
        self.assertNotRegex((root / 'publish.py').read_text(), r"confirmExternalDestination'\s*:")


if __name__ == '__main__':
    unittest.main()
