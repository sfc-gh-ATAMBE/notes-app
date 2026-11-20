"""Document authority tests run against disposable SQLite and local exports only."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from mn import config, db, meeting_document as documents, overview, richdoc, server, summarize, workspace


class DocumentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', self.path), patch.object(db, 'DB_PATH', self.path / 'db.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.mid = db.create_meeting('Atlas document')

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_migration_order_identity_and_immutable_rows(self):
        with db.connect() as con:
            con.execute('delete from meeting_documents where meeting_id=?', (self.mid,))
            for offset, text, stream in [(20, 'Later\nsecond paragraph', 'finance-suite'), (5, '**First**', None)]:
                con.execute('insert into notes(meeting_id,offset_s,text,created_at,workstream_id) values(?,?,?,?,?)', (self.mid, offset, text, 123, stream))
        before = db.get_legacy_notes(self.mid)
        db.init()
        document = documents.read(self.mid)
        nodes = list(documents.blocks(document['body']))
        self.assertEqual([node['attrs']['timing']['legacyNoteId'] for node in nodes], [2, 1, 1])
        self.assertEqual([node['attrs']['timing']['offset'] for node in nodes], [5, 20, 20])
        self.assertEqual(nodes[1]['attrs']['timing']['workstreamId'], 'finance-suite')
        self.assertTrue(all(node['attrs']['timing']['kind'] == 'legacy' for node in nodes))
        db.init()
        self.assertEqual(document, documents.read(self.mid))
        workspace.update_note(self.mid, 1, 0, richdoc.from_markdown('Changed'), None)
        self.assertEqual(before, db.get_legacy_notes(self.mid))
        self.assertIn('Changed', documents.markdown(documents.read(self.mid)['body']))

    def test_single_authority_compatibility_and_conflicts(self):
        nid = db.add_note(self.mid, 'Old', 9)
        current = documents.read(self.mid)
        alias = workspace.read_note(self.mid, nid)
        changed = copy.deepcopy(current['body'])
        list(documents.blocks(changed))[-1]['content'] = [{'type': 'text', 'text': 'New canonical text'}]
        updated = documents.update(self.mid, current['revision'], changed)
        self.assertIn('New canonical text', summarize.notes_text(db.get_notes(self.mid)))
        with self.assertRaises(workspace.Conflict):
            workspace.update_note(self.mid, nid, alias['revision'], richdoc.from_markdown('stale'), None)
        with self.assertRaises(workspace.Conflict):
            documents.update(self.mid, current['revision'], changed)
        self.assertEqual(db.get_legacy_notes(self.mid), [])
        db.reindex(self.mid)
        self.assertTrue(db.search('canonical'))
        self.assertFalse(db.search('Old'))
        self.assertEqual(updated['revision'], current['revision'] + 1)

    def test_metadata_bounds(self):
        body = documents.annotate(richdoc.from_markdown('One\nTwo'), {'kind': 'authored', 'authoredAt': 100})
        richdoc.validate(body)
        for value in [True, float('nan'), -1, '100']:
            invalid = copy.deepcopy(body)
            invalid['content'][0]['attrs']['timing']['authoredAt'] = value
            with self.assertRaises(ValueError):
                richdoc.validate(invalid)
        for mutate in [lambda value: value['content'][1]['attrs'].update(blockId=value['content'][0]['attrs']['blockId']),
                       lambda value: value['content'][0]['attrs'].update(blockId='bad'),
                       lambda value: value['content'][0]['attrs']['timing'].update(kind='spoken')]:
            invalid = copy.deepcopy(body)
            mutate(invalid)
            with self.assertRaises(ValueError):
                richdoc.validate(invalid)

    def test_document_api_finish_source_and_export(self):
        client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        endpoint = '/api/meetings/' + self.mid + '/document'
        first_response = client.get(endpoint)
        self.assertEqual(first_response.status_code, 200, first_response.text)
        first = first_response.json()
        body = documents.annotate(richdoc.from_markdown('## Heading\n- **Decision**\n> Quote'), {'kind': 'authored', 'authoredAt': 123})
        result = client.put(endpoint, json={'base_revision': first['revision'], 'body': body})
        self.assertEqual(result.status_code, 200)
        revision = result.json()['revision']
        self.assertEqual(client.put(endpoint, json={'base_revision': first['revision'], 'body': body}).status_code, 409)
        self.assertTrue(client.post(endpoint + '/finish', json={'base_revision': revision}).json()['queued'])
        self.assertFalse(client.post(endpoint + '/finish', json={'base_revision': revision}).json()['queued'])
        db.update_meeting(self.mid, status='done')
        with db.connect() as con:
            _, context, _ = overview.snapshot(con, 'atlas')
            source = next(item for item in context['sources'] if item['id'] == 'document:' + self.mid)
            self.assertEqual(source['revision'], revision)
            self.assertIn('## Heading', source['text'])
        exported = (config.meeting_dir(self.mid) / 'notes.md').read_text()
        self.assertIn('## Heading', exported)
        self.assertIn('- **Decision**', exported)
        self.assertIn('meeting-block', exported)
        self.assertNotIn('- `[00:00]`', exported)
import sqlite3
import time


class SynthesisTest(DocumentTest):
    def ready(self, text='## Budget\n- Budget limit $500\n- Mira will review the pilot.'):
        current = documents.read(self.mid)
        current = documents.update(self.mid, current['revision'], richdoc.from_markdown(text))
        db.replace_segments(self.mid, 'local', [{'start': 0, 'end': 20, 'speaker': 'Unknown', 'text': 'Discussed budget and review.'}])
        db.update_meeting(self.mid, status='done', transcript_source='local')
        return current

    def generate(self, side_effect=None, markdown='## Budget decision\nThe pilot budget was discussed (00:00).\n## Next steps\n- [ ] Mira to review the pilot.'):
        from mn import snow
        def model(prompt, **kwargs):
            self.assertLessEqual(len(prompt), 65000)
            self.assertEqual(kwargs['timeout'], 60)
            if side_effect:
                side_effect(prompt)
            return json.dumps({'markdown': markdown})
        with patch.object(snow, 'complete_existing', side_effect=model), patch.object(snow, '_conn', side_effect=AssertionError('No SSO')):
            return summarize.summarize(self.mid)

    def test_typing_snapshots_collapse_to_latest_block_text(self):
        current = self.ready('We l')
        for text in ('We lock', 'We lock a forecast each month.'):
            body = copy.deepcopy(current['body'])
            list(documents.blocks(body))[0]['content'] = [{'type': 'text', 'text': text}]
            current = documents.update(self.mid, current['revision'], body)
        self.generate(markdown='## Forecasts\n\nWe lock a forecast each month.\n\n## Next steps\n\nNo next steps were stated.')
        text = documents.markdown(documents.read(self.mid)['body'])
        self.assertNotIn('Retained handwritten', text)
        self.assertNotIn('We l\n', text)
        self.assertEqual(text.count('We lock a forecast each month.'), 1)
        self.assertFalse([node for node in documents.read(self.mid)['body']['content'] if node['type'] == 'paragraph' and not node.get('content')])

    def test_immutable_history_restore_and_original_resources(self):
        current = self.ready()
        before = documents.revision(self.mid, current['revision'])['body']
        self.generate()
        generated = documents.read(self.mid)
        self.assertIn('Budget decision', documents.markdown(generated['body']))
        self.assertIn('Budget limit $500', documents.markdown(generated['body']))
        self.assertIn('- Budget limit', documents.markdown(generated['body']))
        self.assertTrue(documents.candidates(self.mid)[0]['coverage']['blocks'])
        restored = documents.restore(self.mid, generated['revision'], current['revision'], generated['editor_epoch'])
        self.assertEqual(restored['body'], before)
        self.assertEqual(restored['revision'], generated['revision'] + 1)
        self.assertEqual(documents.revision(self.mid, generated['revision'])['body'], generated['body'])
        with db.connect() as con:
            for table in ('meeting_document_sources', 'meeting_document_revisions', 'meeting_document_candidates'):
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute('delete from ' + table)
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute('update ' + table + ' set meeting_id=meeting_id')
        originals = documents.sources(self.mid)
        self.assertTrue(any(row['kind'] == 'transcript' for row in originals['sources']))
        db.init(); db.init()
        self.assertEqual(documents.read(self.mid)['body'], before)
        self.assertEqual(documents.revision(self.mid, generated['revision'])['body'], generated['body'])

    def test_generation_editor_and_save_races_preserve_candidates(self):
        self.ready()
        def activity(prompt):
            current = documents.read(self.mid)
            documents.editor_activity(self.mid, current['revision'])
        before = documents.read(self.mid)
        self.generate(activity)
        self.assertEqual(documents.read(self.mid)['body'], before['body'])
        self.assertEqual(len(documents.candidates(self.mid)), 1)
        def save(prompt):
            current = documents.read(self.mid)
            documents.update(self.mid, current['revision'], richdoc.from_markdown('Typing while model runs'))
        self.generate(save)
        current = documents.read(self.mid)
        self.assertIn('Typing while model runs', documents.markdown(current['body']))
        value = documents.candidates(self.mid)[-1]
        with self.assertRaises(workspace.Conflict):
            documents.apply_candidate(self.mid, value['id'], current['revision'], current['editor_epoch'])

    def test_regeneration_and_late_transcript_never_overwrite(self):
        self.ready(); self.generate()
        first = documents.read(self.mid)
        self.generate(markdown='## Later proposal\nChanged\n## Action items\nNone.')
        self.assertEqual(documents.read(self.mid)['body'], first['body'])
        candidate = documents.candidates(self.mid)[-1]
        db.replace_segments(self.mid, 'local', [{'start': 1, 'end': 2, 'speaker': 'Guest', 'text': 'Late transcript'}])
        with self.assertRaises(workspace.Conflict):
            documents.apply_candidate(self.mid, candidate['id'], first['revision'], first['editor_epoch'])
        self.assertEqual(documents.read(self.mid)['body'], first['body'])

    def test_source_input_excludes_generated_and_preserves_user_overlays(self):
        self.ready(); self.generate()
        current = documents.read(self.mid)
        body = copy.deepcopy(current['body'])
        generated = next(node for node in documents.blocks(body) if node.get('attrs', {}).get('timing', {}).get('kind') == 'generated' and node['type'] == 'paragraph' and node.get('content'))
        generated['content'] = [{'type': 'text', 'text': 'My user correction'}]
        documents.update(self.mid, current['revision'], body)
        def inspect(prompt):
            self.assertNotIn('The pilot budget was discussed', prompt)
            self.assertIn('My user correction', prompt)
            self.assertIn('user_edit_of_generated', prompt)
        self.generate(inspect)
        current = documents.read(self.mid)
        value = documents.candidates(self.mid)[-1]
        self.assertIn('My user correction', documents.markdown(value['body']))
        self.assertIn('My user correction', documents.markdown(current['body']))

    def test_full_coverage_bounds_format_refs_and_history_context(self):
        from mn import context_refs, task_context
        current = self.ready('## Topic\n1. First\n2. Second\n> Exact quotation\n```\nx = 1\n```')
        original_ids = [node['attrs']['blockId'] for node in documents.blocks(current['body'])]
        self.generate()
        value = documents.candidates(self.mid)[0]
        self.assertEqual(value['coverage']['authored_total'], len(original_ids))
        self.assertEqual(len(value['coverage']['blocks']), len(original_ids))
        self.assertIn('1. First', documents.markdown(value['body']))
        self.assertIn('> Exact quotation', documents.markdown(value['body']))
        current = documents.read(self.mid)
        documents.update(self.mid, current['revision'], richdoc.from_markdown('Deleted all blocks explicitly'))
        with db.connect() as con:
            ref = 'document:' + self.mid + ':' + original_ids[0]
            resolved = context_refs.resolve(con, ref)
            self.assertTrue(resolved['historical'])
            self.assertEqual(resolved['availability'], 'available')
            resource = task_context.resource(con, ref)
            self.assertIn('Topic', resource['text'])
            self.assertTrue(resource['resource']['historical'])

    def test_api_restore_candidates_stale_epochs_and_validation(self):
        self.ready(); self.generate()
        client = TestClient(server.app, base_url=f"http://127.0.0.1:{config.load()['port']}")
        endpoint = '/api/meetings/' + self.mid + '/document'
        current = client.get(endpoint).json()
        history = client.get(endpoint + '/history').json()
        self.assertGreaterEqual(len(history['revisions']), 2)
        target = history['revisions'][-1]['revision']
        payload = {'base_revision': current['revision'], 'revision': target, 'editor_epoch': current['editor_epoch']}
        client.post(endpoint + '/activity', json={'base_revision': current['revision']})
        self.assertEqual(client.post(endpoint + '/restore', json=payload).status_code, 409)
        current = client.get(endpoint).json(); payload['editor_epoch'] = current['editor_epoch']
        response = client.post(endpoint + '/restore', json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(client.post(endpoint + '/restore', json=payload).status_code, 409)
        self.assertEqual(client.get(endpoint + '/candidates').status_code, 200)
        self.assertEqual(client.get(endpoint + '/originals').status_code, 200)
        self.assertEqual(client.get(endpoint + '/history?limit=101').status_code, 422)
        self.assertEqual(client.post(endpoint + '/restore', json={**payload, 'editor_epoch': True}).status_code, 422)

    def test_tasks_segments_unchanged_and_canonical_exports_search(self):
        self.ready()
        db.save_todos([{'id': 'kept-task-1', 'title': 'Human task', 'body': 'Existing', 'done': True}])
        tasks = db.todo_snapshot(); segments = db.get_segments(self.mid)
        self.generate()
        self.assertEqual(db.todo_snapshot(), tasks)
        self.assertEqual(db.get_segments(self.mid), segments)
        db.reindex(self.mid); summarize.export_markdown(self.mid)
        self.assertTrue(any(row['kind'] == 'document' for row in db.search('decision')))
        self.assertFalse(any(row['kind'].startswith('summary') for row in db.search('decision')))
        for name in ('document.md', 'notes.md', 'summary.md'):
            self.assertIn('Budget decision', (config.meeting_dir(self.mid) / name).read_text())

    def test_wrong_final_section_is_retried_once_then_applied(self):
        from mn import snow
        self.ready()
        replies = iter([json.dumps({'markdown': '## Panel themes\nFuture plans were discussed.'}),
                        json.dumps({'markdown': '## Panel themes\nFuture plans were discussed.\n## Next steps\nNo next steps were stated.'})])
        prompts = []

        def model(prompt, **kwargs):
            prompts.append(prompt)
            return next(replies)
        with patch.object(snow, 'complete_existing', side_effect=model):
            summarize.summarize(self.mid)
        prompts = [prompt for prompt in prompts if 'EVIDENCE JSON' in prompt]  # name extraction is separate
        self.assertEqual(len(prompts), 2)
        self.assertIn('REMINDER', prompts[1])
        self.assertIn('No next steps were stated.', documents.markdown(documents.candidates(self.mid)[0]['body']))

    def test_invalid_model_no_apply_and_bounded_missing_blocks_retained(self):
        from mn import snow
        self.ready()
        before = documents.read(self.mid)
        with patch.object(snow, 'complete_existing', return_value=json.dumps({'markdown': '## Not actions\nNo terminal actions'})):
            with self.assertRaises(ValueError):
                summarize.summarize(self.mid)
        self.assertEqual(documents.read(self.mid)['body'], before['body'])
        long = documents.update(self.mid, before['revision'], richdoc.from_markdown('Very long original ' + 'x' * 45000))
        self.generate()
        value = documents.candidates(self.mid)[0]
        self.assertLess(value['coverage']['authored_in_prompt'], value['coverage']['authored_total'])
        self.assertIn('x' * 45000, documents.markdown(value['body']))

    def test_existing_authored_clock_cannot_be_rewritten(self):
        self.ready()
        current = documents.read(self.mid)
        body = copy.deepcopy(current['body'])
        original = body['content'][0]['attrs']['timing']
        body['content'][0]['attrs']['timing'] = {'kind': 'recording', 'authoredAt': 999, 'offset': 999}
        saved = documents.update(self.mid, current['revision'], body)
        self.assertEqual(saved['body']['content'][0]['attrs']['timing'], original)

    def test_split_generated_edit_is_retained_for_regeneration(self):
        self.ready(); self.generate()
        current = documents.read(self.mid)
        body = copy.deepcopy(current['body'])
        original = next(node for node in documents.blocks(body)
                        if node.get('attrs', {}).get('timing', {}).get('kind') == 'generated')
        split = copy.deepcopy(original)
        import uuid
        split['attrs']['blockId'] = str(uuid.uuid4())
        split['content'] = [{'type': 'text', 'text': 'Newly split human correction'}]
        body['content'].append(split)
        documents.update(self.mid, current['revision'], body)
        self.generate(lambda prompt: self.assertIn('Newly split human correction', prompt))
        self.assertIn('Newly split human correction', documents.markdown(documents.candidates(self.mid)[-1]['body']))

    def test_generated_join_cannot_become_original_evidence(self):
        self.ready(); self.generate()
        current = documents.read(self.mid)
        body = copy.deepcopy(current['body'])
        authored = next(node for node in documents.blocks(body)
                        if node.get('attrs', {}).get('timing', {}).get('kind') != 'generated')
        generated = next(node for node in documents.blocks(body)
                         if node.get('attrs', {}).get('timing', {}).get('kind') == 'generated')
        authored['attrs']['provenance'] = [generated['attrs']['timing']]
        authored['content'] = [{'type': 'text', 'text': 'Mixed generated and human text'}]
        saved = documents.update(self.mid, current['revision'], body)
        mixed = next(node for node in documents.blocks(saved['body'])
                     if node.get('content') == authored['content'])
        self.assertEqual(mixed['attrs']['timing']['kind'], 'generated')
        with db.connect() as con:
            evidence = documents.authored_sources(con, self.mid)
            matching = [item for item in evidence if item['block'].get('content') == authored['content']]
            self.assertTrue(matching)
            self.assertTrue(all(item.get('provenance') == 'user_edit_of_generated' for item in matching))

    def test_late_model_result_preserves_manual_summary_edit(self):
        self.ready()
        db.save_summary(self.mid, 'local', 'Original summary', 'fixture')
        def edit(prompt):
            workspace.update_summary(self.mid, 'local', 0, 'Late human summary edit')
        self.generate(edit)
        self.assertEqual(db.get_summaries(self.mid)['local']['markdown'], 'Late human summary edit')
        self.assertTrue(documents.candidates(self.mid))
        with db.connect() as con:
            self.assertTrue(con.execute("select 1 from meeting_document_sources where kind='summary' and payload_json like '%Budget decision%'").fetchone())

    def test_generation_epoch_and_concurrent_apply_only_one_wins(self):
        import concurrent.futures
        self.ready()
        first = documents.generation_snapshot(self.mid, 'local')
        second = documents.generation_snapshot(self.mid, 'local')
        body = documents.annotate(richdoc.from_markdown('## Next steps\nNone'),
                                  {'kind': 'generated', 'authoredAt': 100, 'sourceRefs': []})
        stale = documents.candidate(self.mid, first, body, {}, 'fixture')
        latest = documents.candidate(self.mid, second, body, {}, 'fixture')
        current = documents.read(self.mid)
        with self.assertRaises(workspace.Conflict):
            documents.apply_candidate(self.mid, stale, current['revision'], current['editor_epoch'])
        def apply():
            try:
                documents.apply_candidate(self.mid, latest, current['revision'], current['editor_epoch'])
                return True
            except workspace.Conflict:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(apply) for _ in range(2)]
            self.assertEqual(sorted(future.result(timeout=5) for future in futures), [False, True])
        self.assertEqual(len(documents.candidates(self.mid)), 2)

    def test_cached_finished_authored_snapshot_migrates_losslessly(self):
        current = self.ready('Cached earlier authored text')
        overview.finish('document', self.mid, current['revision'])
        documents.update(self.mid, current['revision'], richdoc.from_markdown('Unfinished replacement'))
        with db.connect() as con:
            before = dict(con.execute('select * from overview_sources where id=?', ('document:' + self.mid,)).fetchone())
        db.init(); db.init()
        with db.connect() as con:
            self.assertEqual(before, dict(con.execute('select * from overview_sources where id=?', ('document:' + self.mid,)).fetchone()))
            originals = documents.authored_sources(con, self.mid)
            cached = next(item for item in originals if item.get('provenance') == 'cached_finished_authored_snapshot')
            self.assertEqual(cached['block']['content'][0]['text'], before['text'])
            from mn import context_refs
            ref = 'document:' + self.mid + ':' + cached['block']['attrs']['blockId'] + ':r' + str(cached['revision'])
            self.assertEqual(context_refs.resolve(con, ref)['availability'], 'available')

    def test_long_transcript_condensation_is_bounded_and_immutable(self):
        from mn import snow
        self.ready()
        segments = [{'start': index, 'end': index + 1, 'speaker': 'Guest', 'text': 'Evidence ' + 'x' * 1500} for index in range(50)]
        db.replace_segments(self.mid, 'local', segments)
        calls = []
        def model(prompt, **kwargs):
            calls.append(len(prompt))
            self.assertLess(len(prompt), 61000)
            if prompt.startswith('Condense'):
                return 'Budget discussed (00:00).'
            return json.dumps({'markdown': '## Discussion\nBudget discussed.\n## Action items\nNone.'})
        with patch.object(snow, 'complete_existing', side_effect=model):
            summarize.summarize(self.mid)
        value = documents.candidates(self.mid)[0]
        self.assertGreater(value['coverage']['condensed_sections'], 0)
        self.assertEqual(value['coverage']['transcript_in_prompt'], 50)
        self.assertLessEqual(len(calls), 25)
        with db.connect() as con:
            self.assertTrue(con.execute("select 1 from meeting_document_sources where kind='generated_section'").fetchone())

    def test_revision_pinned_block_survives_reused_current_identity(self):
        from mn import context_refs, task_context
        current = self.ready('Exact historic phrase')
        original = list(documents.blocks(current['body']))[0]
        ref = 'document:' + self.mid + ':' + original['attrs']['blockId'] + ':r' + str(current['revision'])
        changed = copy.deepcopy(current['body'])
        changed['content'][0]['content'] = [{'type': 'text', 'text': 'Different current phrase'}]
        documents.update(self.mid, current['revision'], changed)
        with db.connect() as con:
            self.assertEqual(task_context.resource(con, ref)['text'], 'Exact historic phrase')
            self.assertTrue(context_refs.resolve(con, ref)['historical'])

    def test_restore_retains_links_to_deleted_resources(self):
        from mn import context_refs
        page = workspace.create_page('Resource', 'other', richdoc.EMPTY)
        current = documents.read(self.mid)
        saved = documents.update(self.mid, current['revision'], richdoc.from_markdown('[Original link](#/ref/page:' + page['id'] + ')'))
        current = documents.update(self.mid, saved['revision'], richdoc.from_markdown('Now different'))
        with db.connect() as con:
            con.execute('delete from note_pages where id=?', (page['id'],))
        restored = documents.restore(self.mid, current['revision'], saved['revision'], current['editor_epoch'])
        self.assertEqual(restored['body'], saved['body'])
        with db.connect() as con:
            self.assertEqual(context_refs.graph(con, 'document:' + self.mid)['links'][0]['target']['availability'], 'missing')

    def test_completed_generated_evidence_classification_manual_race(self):
        from mn import knowledge, snow
        self.ready(); self.generate()
        current = documents.read(self.mid)
        documents.update(self.mid, current['revision'], richdoc.from_markdown('UNFINISHED PRIVATE TEXT'))
        with db.connect() as con:
            data = knowledge.context(con, 'meeting:' + self.mid)
            self.assertNotIn('UNFINISHED PRIVATE TEXT', json.dumps(data))
            knowledge.queue(con, 'meeting:' + self.mid, now=0)
        def model(prompt, **kwargs):
            value = json.loads(prompt.split('EVIDENCE JSON:\n')[1])
            source = next(item for item in value['sources'] if 'Mira' in item['text'])
            meeting = db.get_meeting(self.mid)
            workspace.assign_meeting(self.mid, meeting['revision'], 'other')
            return json.dumps({'claims': [], 'assignment': {'workstream_id': 'atlas', 'confidence': .99,
                              'unambiguous': True, 'source_id': source['id'], 'date': source['date'], 'quote': source['text']}})
        with patch.object(snow, 'has_session', return_value=True), patch.object(snow, 'complete_existing', side_effect=model):
            self.assertFalse(knowledge.tick(time.time() + 100))
        self.assertEqual(db.get_meeting(self.mid)['workstream_id'], 'other')
        self.assertTrue(db.get_meeting(self.mid)['workstream_manual'])
