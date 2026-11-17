"""Step-5 tests: guarded agent writes, Undo, citations. Disposable SQLite, mocked model only."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mn import (authorship, chat, chat_agent as agent, chat_api, chat_apply as apply, chat_authoring as authoring,
                config, context_refs, db, meeting_document, richdoc, workspace)

PAGE_FACT = 'Alpha revenue grew 12 percent in Q3 according to finance.'
SPOKEN = 'We will ship the beta on March fourth.'


def scripted(*outputs):
    queue = [json.dumps(value) if not isinstance(value, str) else value for value in outputs]
    def model(prompt, **kwargs):
        model.prompts.append(prompt)
        return queue.pop(0)
    model.prompts = []
    return model


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.patches = [patch.object(config, 'DATA_DIR', path), patch.object(db, 'DB_PATH', path / 'test.sqlite')]
        for item in self.patches:
            item.start()
        db.init()
        self.key = chat.transaction(chat.default)['id']
        self.doc = workspace.create_page('Launch brief', 'other', richdoc.from_markdown(''), deliverable=True)
        self.ref = 'page:' + self.doc['id']
        self.source = workspace.create_page('Finance notes', 'other', richdoc.from_markdown('Intro. ' + PAGE_FACT))
        self.other = workspace.create_page('Unrelated page', 'other', richdoc.from_markdown('Keep me 1.'))
        self.mid = db.create_meeting('Beta planning', start_ts=time.mktime((2026, 11, 2, 10, 0, 0, 0, 0, -1)))
        with db.connect() as con:
            for index, (start, end, text) in enumerate([(0.0, 4.5, 'Hello all.'), (65.25, 71.0, SPOKEN)]):
                con.execute('insert into segments(meeting_id,source,idx,start_s,end_s,speaker,text) values(?,?,?,?,?,?,?)',
                            (self.mid, 'local', index, start, end, 'Ana', text))
        self.transcript = 'transcript:' + self.mid + ':local'
        self.app = FastAPI()
        self.app.include_router(chat_api.router)
        self.client = TestClient(self.app)
        self.requests = 0

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    # ------------------------------------------------------------ helpers
    def tx(self, call, *args, **kwargs):
        return chat.transaction(call, *args, **kwargs)

    def pin(self, ref, generation=3):
        with db.connect() as con:
            value = context_refs.resolve(con, ref)
        return {'ref': ref, 'revision': value['revision'], 'content_hash': value['content_hash'], 'editor_generation': generation}

    def submit(self, message, ref=None, generation=3):
        self.requests += 1
        return self.tx(chat.submit, self.key, 'r' + str(self.requests), message, self.pin(ref or self.ref, generation))

    def run_turn(self, turn, *outputs, steps=4):
        model = scripted(*outputs)
        agent.run(turn['id'], model=model, budget=agent.Budget(steps=steps))
        with db.connect() as con:
            return chat.turn(con, turn['id']), chat.events(con, turn['id'])['events'], model

    def ready(self):
        value = self.tx(authoring.start, self.ref, 's1', 'Write the launch brief')
        while value['state']['state'] == 'scoping_questions':
            value = self.tx(authoring.answer, self.ref, value['version'],
                            {q['id']: 'Executives' for q in value['state']['questions'] if q['status'] == 'open'})
        value = self.tx(authoring.sources, self.ref, value['version'], ['page:' + self.source['id'], self.transcript],
                        [ref for ref in value['state']['selection']])
        prints = value['fingerprints']
        value = self.tx(authoring.approve, self.ref, value['version'], 'a1', prints['selection'], prints['scope'])
        value = authoring.gather(self.ref, value['version'])
        value = authoring.refine(self.ref, value['version'],
                                 model=lambda prompt, **kw: json.dumps({'questions': [], 'contradictions': [], 'missing': []}))
        value = self.tx(authoring.ready, self.ref, value['version'], True)
        self.assertEqual(value['state']['state'], 'ready_to_draft')
        with db.connect() as con:
            package = authoring.evidence_package(con, self.ref)
        ids = {}
        for entry in package['evidence']:
            for section in entry['sections']:
                ids.setdefault(entry['ref'], section['source_id'])
        return package, ids['page:' + self.source['id']], ids[self.transcript]

    def draft_action(self, page_sid, transcript_sid):
        return {'action': 'draft', 'summary': 'First draft', 'sections': [
            {'heading': 'Summary', 'blocks': [
                {'type': 'paragraph', 'spans': [
                    {'text': 'Revenue grew 12 percent.', 'citations': [{'source_id': page_sid, 'quote': PAGE_FACT, 'locator': None}]},
                    {'text': ' The beta ships in March.', 'citations': [{'source_id': transcript_sid, 'quote': SPOKEN}]},
                    {'text': ' Demand will hold.', 'label': 'assumption'}]}]},
            {'heading': 'Next steps', 'blocks': [{'type': 'bullet', 'items': [[{'text': 'Confirm launch owners.'}]]}]}]}

    def page(self, key=None):
        return workspace.read_page(key or self.doc['id'])

    def drafted(self):
        package, page_sid, transcript_sid = self.ready()
        turn = self.submit('Draft the document from the approved evidence')
        state, events, _ = self.run_turn(turn, self.draft_action(page_sid, transcript_sid))
        self.assertEqual(state['state'], 'completed', events)
        applied = [event for event in events if event['kind'] == 'applied']
        self.assertEqual(len(applied), 1, events)
        return applied[0]['payload'], page_sid, transcript_sid

    def counts(self):
        with db.connect() as con:
            return {table: con.execute(f'select count(*) from {table}').fetchone()[0]
                    for table in ('note_page_revisions', 'chat_citations', 'chat_proposals', 'chat_operation_receipts')}

    # ------------------------------------------------------------ tests
    def test_draft_auto_applies_with_endnotes_timestamps_and_sources_last(self):
        payload, page_sid, transcript_sid = self.drafted()
        page = self.page()
        self.assertEqual(page['revision'], 1)
        self.assertEqual(payload['revision_before'], 0)
        self.assertEqual(payload['editor_generation'], 3)
        with db.connect() as con:
            revisions = con.execute('select revision,kind from note_page_revisions where page_id=? order by revision',
                                    (self.doc['id'],)).fetchall()
            self.assertEqual([tuple(row) for row in revisions], [(0, 'prior'), (1, 'chat_agent')])
            notes = apply.endnotes(con, self.ref)
        markdown = richdoc.to_markdown(page['body'])
        self.assertIn('Revenue grew 12 percent.[1]', markdown)
        self.assertIn('The beta ships in March.[2]', markdown)
        self.assertIn('Demand will hold. [assumption]', markdown)
        first, second = notes['endnotes']
        self.assertEqual(first['timestamp']['kind'], 'none')
        self.assertEqual(first['quote'], PAGE_FACT)
        self.assertEqual(first['locator']['char_start'], len('Intro. '))
        self.assertEqual(second['timestamp']['kind'], 'recording_offset')
        self.assertEqual(second['timestamp']['offset_seconds'], 65.25)
        self.assertEqual(second['timestamp']['meeting_date'], '2026-11-02')
        self.assertEqual({entry['ref'] for entry in notes['sources']}, {'page:' + self.source['id'], self.transcript})
        self.assertIn('cannot prove', notes['limitation'])
        # Generated blocks carry distinct provenance.
        kinds = {node['attrs']['timing']['kind'] for node in apply.blocks(page['body']['content'])}
        self.assertEqual(kinds, {'generated'})
        exported = Path(config.DATA_DIR / 'note_pages' / (self.doc['id'] + '.md')).read_text()
        self.assertLess(exported.index('## Endnotes'), exported.index('## Sources consulted'))
        self.assertTrue(exported.rstrip().split('\n## ')[-1].startswith('Sources consulted'))
        self.assertIn('recording offset 00:01:05-00:01:11 (meeting 2026-11-02)', exported)
        self.assertIn('untimed source', exported)

    def test_conflict_when_revision_changed_retains_proposal_no_overwrite(self):
        workspace.update_page(self.other['id'], 0, {'body': richdoc.from_markdown('Para one.\n\nPara two.')})
        ref = 'page:' + self.other['id']
        turn = self.submit('Rewrite the second paragraph', ref)
        human = richdoc.from_markdown('Para one.\n\nHuman typed newer text.')
        workspace.update_page(self.other['id'], 1, {'body': human})
        state, events, _ = self.run_turn(turn, {'action': 'edit', 'operations': [
            {'op': 'replace_block', 'index': 2, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Agent text.'}]}]}]})
        self.assertEqual(state['state'], 'completed')
        conflict = [event for event in events if event['kind'] == 'mutation_conflict']
        self.assertEqual(len(conflict), 1)
        self.assertEqual(self.page(self.other['id'])['body'], human)
        with db.connect() as con:
            value = apply.turn_mutation(con, turn['id'])
            self.assertEqual(value['state'], 'conflict')
            self.assertEqual(value['operation_state'], 'cancelled')
            self.assertEqual(con.execute('select count(*) from note_page_revisions').fetchone()[0], 0)
        # Explicit Apply-on-latest is a new guarded proposal; the anchor block changed, so it refuses.
        with self.assertRaises(chat.Conflict):
            self.tx(apply.rebase, value['proposal_id'], 'rb1', self.pin(ref))
        self.assertEqual(self.page(self.other['id'])['body'], human)

    def test_rebase_relocates_anchor_and_stays_guarded(self):
        ref = 'page:' + self.other['id']
        workspace.update_page(self.other['id'], 0, {'body': richdoc.from_markdown('Para one.\n\nPara two.')})
        turn = self.submit('Replace para two with a clearer sentence', ref)
        workspace.update_page(self.other['id'], 1, {'body': richdoc.from_markdown('New human intro.\n\nPara one.\n\nPara two.')})
        _, events, _ = self.run_turn(turn, {'action': 'edit', 'operations': [
            {'op': 'replace_block', 'index': 2, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Clearer.'}]}]}]})
        with db.connect() as con:
            proposal_id = apply.turn_mutation(con, turn['id'])['proposal_id']
        stale = self.pin(ref)
        stale['content_hash'] = '0' * 64
        with self.assertRaises(chat.Conflict):
            self.tx(apply.rebase, proposal_id, 'rb0', stale)
        result = self.tx(apply.rebase, proposal_id, 'rb1', self.pin(ref))
        self.assertEqual(result['state'], 'applied')
        self.assertEqual(richdoc.to_markdown(self.page(self.other['id'])['body']),
                         richdoc.to_markdown(richdoc.from_markdown('New human intro.\n\nPara one.\n\nClearer.')))
        again = self.tx(apply.rebase, proposal_id, 'rb1', self.pin(ref))
        self.assertEqual(again['state'], 'duplicate')
        self.assertEqual(self.page(self.other['id'])['revision'], 3)

    def test_conflict_when_unsaved_editor_activity(self):
        workspace.update_page(self.other['id'], 0, {'body': richdoc.from_markdown('Para one.')})
        ref = 'page:' + self.other['id']
        turn = self.submit('Add a closing sentence', ref)
        self.tx(apply.page_activity, self.other['id'], 1)  # User typing, not yet saved.
        _, events, _ = self.run_turn(turn, {'action': 'edit', 'operations': [
            {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Closing.'}]}]}]})
        conflict = [event['payload'] for event in events if event['kind'] == 'mutation_conflict']
        self.assertEqual(conflict[0]['reason'], 'Unsaved editor activity on the target')
        self.assertEqual(self.page(self.other['id'])['revision'], 1)
        # A save ends the lease.
        workspace.update_page(self.other['id'], 1, {'body': richdoc.from_markdown('Para one saved.')})
        with db.connect() as con:
            self.assertFalse(apply.lease_active(con, ref))
        with self.assertRaises(chat.Conflict):
            self.tx(apply.page_activity, self.other['id'], 1)  # Stale lease is ignored.

    def test_duplicate_request_and_restart_cancel_never_replay(self):
        payload, _, _ = self.drafted()
        before = self.counts()
        target = self.pin(self.ref)
        first = self.tx(apply.undo, payload['request_id'], 'u1', target)
        self.assertEqual(first['state'], 'applied')
        second = self.tx(apply.undo, payload['request_id'], 'u1', target)
        self.assertEqual(second['state'], 'duplicate')
        self.assertEqual(self.page()['revision'], 2)
        # Restart: a queued edit turn is interrupted and never replayed.
        turn = self.submit('Add a line', 'page:' + self.other['id'])
        self.tx(chat.recover)
        agent.run(turn['id'], model=scripted({'action': 'edit', 'operations': []}))
        with db.connect() as con:
            self.assertEqual(chat.turn(con, turn['id'])['state'], 'interrupted')
        # Cancel during inference: late edit output is discarded, no proposal.
        turn = self.submit('Add a line', 'page:' + self.other['id'])
        def cancelling(prompt, **kwargs):
            self.tx(chat.cancel, turn['id'])
            return json.dumps({'action': 'edit', 'operations': [
                {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Late.'}]}]}]})
        agent.run(turn['id'], model=cancelling)
        self.assertEqual(self.page(self.other['id'])['revision'], 0)
        with db.connect() as con:
            self.assertIsNone(apply.turn_mutation(con, turn['id']))
        self.assertEqual(self.counts()['chat_proposals'], before['chat_proposals'])

    def test_undo_creates_new_revision_and_restores_body_and_citations(self):
        payload, _, _ = self.drafted()
        drafted = self.page()['body']
        result = self.tx(apply.undo, payload['request_id'], 'u1', self.pin(self.ref))
        self.assertEqual((result['revision_before'], result['revision_after']), (1, 2))
        self.assertEqual(self.page()['body'], richdoc.from_markdown(''))
        with db.connect() as con:
            self.assertEqual(apply.endnotes(con, self.ref)['endnotes'], [])
            self.assertEqual(apply.endnotes(con, self.ref)['sources'], [])
            kinds = [row[0] for row in con.execute('select kind from note_page_revisions where page_id=? order by revision', (self.doc['id'],))]
        self.assertEqual(kinds, ['prior', 'chat_agent', 'undo'])
        # Undo the undo: draft, citation numbering and sources come back (records were retained).
        redo = self.tx(apply.undo, result['request_id'], 'u2', self.pin(self.ref))
        self.assertEqual(redo['revision_after'], 3)
        self.assertEqual(self.page()['body'], drafted)
        with db.connect() as con:
            notes = apply.endnotes(con, self.ref)
        self.assertEqual([note['number'] for note in notes['endnotes']], [1, 2])
        self.assertEqual(len(notes['sources']), 2)
        # Undo refuses after a later human edit (no silent overwrite).
        workspace.update_page(self.doc['id'], 3, {'body': richdoc.from_markdown('Human rewrite.')})
        with self.assertRaises(chat.Conflict):
            self.tx(apply.undo, redo['request_id'], 'u3', self.pin(self.ref))

    def test_page_a_response_never_touches_page_b(self):
        a = 'page:' + self.other['id']
        before_b = self.page(self.source['id'])
        turn = self.submit('Append a short note', a)
        _, events, model = self.run_turn(turn, {'action': 'edit', 'operations': [
            {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Added note.'}]}]}]})
        self.assertIn('Editing is allowed', model.prompts[0])
        applied = [event['payload'] for event in events if event['kind'] == 'applied']
        self.assertEqual(applied[0]['ref'], a)
        self.assertEqual(self.page(self.source['id']), before_b)
        self.assertEqual(self.page()['revision'], 0)
        # An edit action has no target field: a model cannot redirect it.
        with self.assertRaises(ValueError):
            agent.validate_output(json.dumps({'action': 'edit', 'operations': [], 'target': 'page:' + self.source['id']}))

    def test_qa_without_edit_intent_never_writes(self):
        ref = 'page:' + self.other['id']
        for message in ('What does this page say?', 'Is the update ready?', 'Summarize this'):
            turn = self.submit(message, ref)
            state, events, model = self.run_turn(turn, {'action': 'edit', 'operations': [
                {'op': 'delete_block', 'index': 0}]})
            self.assertEqual(state['state'], 'completed')
            self.assertEqual([event['kind'] for event in events if event['kind'] == 'edit_refused'], ['edit_refused'])
            self.assertNotIn('"editing"', model.prompts[0])
            self.assertNotIn('Editing is allowed', model.prompts[0])
        self.assertEqual(self.page(self.other['id'])['revision'], 0)
        self.assertEqual(self.counts()['chat_proposals'], 0)
        self.assertTrue(apply.edit_intent('Please add a risks section'))
        self.assertTrue(apply.edit_intent('Can you rewrite the intro?'))
        self.assertFalse(apply.edit_intent('What changed since yesterday?'))
        # Transcript/summary targets are never writable even with intent.
        turn = self.submit('Edit this transcript', self.transcript)
        _, events, _ = self.run_turn(turn, {'action': 'edit', 'operations': [{'op': 'delete_block', 'index': 0}]})
        self.assertTrue(any(event['kind'] == 'edit_refused' for event in events))

    def test_fabricated_sources_locators_and_quotes_rejected(self):
        _, page_sid, _ = self.ready()
        cases = [
            {'source_id': 'f' * 32, 'quote': PAGE_FACT},
            {'source_id': page_sid, 'quote': PAGE_FACT, 'locator': 'tab:made-up'},
            {'source_id': page_sid, 'quote': 'Revenue tripled overnight per finance.'},
            {'source_id': page_sid, 'quote': 'short'},
        ]
        for index, citation in enumerate(cases):
            turn = self.submit('Draft the document')
            _, events, _ = self.run_turn(turn, {'action': 'draft', 'sections': [{'heading': None, 'blocks': [
                {'type': 'paragraph', 'spans': [{'text': 'Claim.', 'citations': [citation]}]}]}]})
            self.assertTrue(any(event['kind'] == 'edit_refused' for event in events), (index, events))
        # Unlabeled numeric statements are refused too.
        turn = self.submit('Draft the document')
        _, events, _ = self.run_turn(turn, {'action': 'draft', 'sections': [{'heading': None, 'blocks': [
            {'type': 'paragraph', 'spans': [{'text': 'Revenue grew 40%.'}]}]}]})
        self.assertTrue(any(event['kind'] == 'edit_refused' for event in events))
        self.assertEqual(self.page()['revision'], 0)
        counts = self.counts()
        self.assertEqual((counts['chat_citations'], counts['note_page_revisions']), (0, 0))

    def test_endnote_numbering_derives_from_document_order(self):
        a, b, c = 'a' * 32, 'b' * 32, 'c' * 32
        def para(text, ids):
            return {'type': 'paragraph', 'content': [{'type': 'text', 'text': text,
                                                      'marks': [{'type': 'citation', 'attrs': {'ids': ids, 'status': 'cited'}}]}]}
        body = {'type': 'doc', 'content': [para('One', a), para('Two', b + ' ' + c), para('Three', a)]}
        self.assertEqual(richdoc.citation_numbers(body), {a: 1, b: 2, c: 3})
        self.assertEqual(richdoc.to_markdown(body), 'One[1]\n\nTwo[2][3]\n\nThree[1]')
        reordered = {'type': 'doc', 'content': [body['content'][1], body['content'][0]]}
        self.assertEqual(richdoc.to_markdown(reordered), 'Two[1][2]\n\nOne[3]')
        deleted = {'type': 'doc', 'content': [body['content'][2]]}
        self.assertEqual(richdoc.to_markdown(deleted), 'Three[1]')
        for attrs in ({'ids': 'xyz', 'status': 'cited'}, {'ids': a, 'status': 'assumption'}, {'ids': a + ' ' + a},
                      {'ids': a, 'href': 'https://x'}, {'ids': '', 'status': 'cited'}):
            with self.assertRaises(ValueError):
                richdoc.validate({'type': 'doc', 'content': [{'type': 'paragraph', 'content': [
                    {'type': 'text', 'text': 'x', 'marks': [{'type': 'citation', 'attrs': attrs}]}]}]})

    def test_numbering_after_agent_edit_delete_and_undo(self):
        payload, page_sid, _ = self.drafted()
        turn = self.submit('Delete the summary paragraph')
        with db.connect() as con:
            top = self.page()['body']['content']
        index = next(i for i, node in enumerate(top) if node['type'] == 'paragraph' and any(
            mark['type'] == 'citation' for child in node.get('content', []) for mark in child.get('marks', [])))
        _, events, _ = self.run_turn(turn, {'action': 'edit', 'operations': [{'op': 'delete_block', 'index': index}]})
        deleted = [event['payload'] for event in events if event['kind'] == 'applied'][0]
        with db.connect() as con:
            self.assertEqual(apply.endnotes(con, self.ref)['endnotes'], [])
            self.assertEqual(con.execute('select count(*) from chat_citations').fetchone()[0], 2)  # Orphans retained.
        self.tx(apply.undo, deleted['request_id'], 'u1', self.pin(self.ref))
        with db.connect() as con:
            self.assertEqual([note['number'] for note in apply.endnotes(con, self.ref)['endnotes']], [1, 2])

    def test_draft_header_and_byline_tiers_across_edits(self):
        self.drafted()
        top = self.page()['body']['content']
        text = lambda node: ''.join(c.get('text', '') for c in node.get('content', []))
        self.assertEqual((top[0]['type'], top[0]['attrs']['level'], text(top[0])), ('heading', 1, 'Launch brief'))
        self.assertEqual(text(top[1]), authorship.date_line())
        self.assertEqual(text(top[2]), authorship.BYLINES[0])
        # Two sources gathered: one edit keeps tier 1, a second edit moves to tier 3.
        for number, expected in ((1, authorship.BYLINES[0]), (2, authorship.BYLINES[2])):
            turn = self.submit('Add a closing line ' + str(number))
            self.run_turn(turn, {'action': 'edit', 'operations': [
                {'op': 'insert_after', 'index': len(self.page()['body']['content']) - 1,
                 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Closing.'}]}]}]})
            bylines = [text(n) for n in self.page()['body']['content'] if text(n) in authorship.BYLINES]
            self.assertEqual(bylines, [expected])

    def test_uncited_manual_claims_are_hints_only(self):
        self.drafted()
        page = self.page()
        body = json.loads(json.dumps(page['body']))
        body['content'].append({'type': 'paragraph', 'content': [{'type': 'text', 'text': 'Churn fell to 3% last year.'}]})
        saved = workspace.update_page(self.doc['id'], page['revision'], {'body': body})  # Not blocked.
        with db.connect() as con:
            hints = apply.endnotes(con, self.ref)['hints']
        self.assertEqual(saved['revision'], page['revision'] + 1)
        self.assertEqual([hint['excerpt'] for hint in hints], ['Churn fell to 3% last year.'])

    def test_large_draft_section_wise_assembly_is_transactional(self):
        _, page_sid, _ = self.ready()
        sections = [{'action': 'draft_section', 'index': index, 'final': index == 29,
                     'section': {'heading': 'Part ' + chr(65 + index % 26), 'blocks': [
                         {'type': 'paragraph', 'spans': [{'text': 'Body text ' + 'x' * 2000}]}]}} for index in range(30)]
        turn = self.submit('Draft the document')
        state, events, _ = self.run_turn(turn, *sections[:24], steps=2)
        self.assertEqual(state['state'], 'failed')  # Exceeds the section cap: nothing applied.
        self.assertEqual(self.page()['revision'], 0)
        sections = sections[:20]
        sections[-1] = {**sections[-1], 'final': True}
        turn = self.submit('Draft the document')
        state, events, _ = self.run_turn(turn, *sections, steps=2)
        self.assertEqual(state['state'], 'completed', events)
        self.assertEqual(len([event for event in events if event['kind'] == 'draft_section']), 20)
        self.assertEqual(len([event for event in events if event['kind'] == 'applied']), 1)
        self.assertGreater(len(json.dumps(self.page()['body'])), 40000)
        # Cancellation mid-sections applies nothing (sections are never partially written).
        target = self.submit('Draft the document', 'page:' + self.other['id'])
        def cancel_after_two(prompt, **kwargs):
            cancel_after_two.calls += 1
            if cancel_after_two.calls == 2:
                self.tx(chat.cancel, target['id'])
            return json.dumps(sections[cancel_after_two.calls - 1])
        cancel_after_two.calls = 0
        agent.run(target['id'], model=cancel_after_two, budget=agent.Budget(steps=2))
        self.assertEqual(self.page(self.other['id'])['revision'], 0)

    def test_meeting_document_target_reuses_existing_history(self):
        meeting_document.update(self.mid, 0, richdoc.from_markdown('Decision: ship beta.'))
        ref = 'document:' + self.mid
        turn = self.submit('Add a follow-up line', ref)
        _, events, _ = self.run_turn(turn, {'action': 'edit', 'operations': [
            {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'paragraph', 'spans': [
                {'text': 'Owner confirmed.', 'citations': [{'source_id': turn['source_id'], 'quote': 'Decision: ship beta.'}]}]}]}]})
        applied = [event['payload'] for event in events if event['kind'] == 'applied'][0]
        with db.connect() as con:
            kinds = [row[0] for row in con.execute('select kind from meeting_document_revisions where meeting_id=? order by revision', (self.mid,))]
            self.assertEqual(con.execute('select count(*) from note_page_revisions').fetchone()[0], 0)
            original = con.execute('select body_json from meeting_document_revisions where meeting_id=? and revision=?',
                                   (self.mid, applied['revision_before'])).fetchone()
        self.assertIn('chat_agent', kinds)
        self.assertIsNotNone(original)
        current = meeting_document.read(self.mid)
        body = current['body']['content']
        self.assertEqual(richdoc.to_markdown({'type': 'doc', 'content': body[:1]}), authorship.BYLINES[3])
        self.assertEqual(body[1]['attrs']['timing']['kind'], 'authored')  # Human block preserved.
        self.assertEqual(body[2]['attrs']['timing']['kind'], 'generated')
        result = self.tx(apply.undo, applied['request_id'], 'u1', self.pin(ref))
        self.assertEqual(result['state'], 'applied')
        with db.connect() as con:
            last = con.execute('select kind from meeting_document_revisions where meeting_id=? order by revision desc limit 1', (self.mid,)).fetchone()[0]
        self.assertEqual(last, 'restore')
        self.assertEqual(richdoc.to_markdown(meeting_document.read(self.mid)['body']), 'Decision: ship beta.')

    def test_api_mutation_review_discard_endnotes_activity(self):
        workspace.update_page(self.other['id'], 0, {'body': richdoc.from_markdown('Para.')})
        ref = 'page:' + self.other['id']
        turn = self.submit('Add a second paragraph', ref)
        self.assertEqual(self.client.post('/api/chat/pages/' + self.other['id'] + '/activity', json={'base_revision': 1}).status_code, 200)
        self.run_turn(turn, {'action': 'edit', 'operations': [
            {'op': 'insert_after', 'index': 0, 'blocks': [{'type': 'paragraph', 'spans': [{'text': 'Second.'}]}]}]})
        mutation = self.client.get('/api/chat/turns/' + turn['id'] + '/mutation').json()
        self.assertEqual(mutation['state'], 'conflict')
        review = self.client.get('/api/chat/proposals/' + mutation['proposal_id']).json()
        self.assertEqual(review['proposed_markdown'], authorship.BYLINES[3] + '\n\nPara.\n\nSecond.')  # Single-line source: one block.
        self.assertEqual(review['current_markdown'], 'Para.')
        self.assertEqual(self.client.post('/api/chat/proposals/' + mutation['proposal_id'] + '/discard').json()['state'], 'discarded')
        self.assertEqual(self.client.post('/api/chat/proposals/' + mutation['proposal_id'] + '/discard').status_code, 409)
        self.assertEqual(self.client.get('/api/chat/endnotes', params={'ref': ref}).json()['endnotes'], [])
        self.assertEqual(self.client.get('/api/chat/endnotes', params={'ref': self.transcript}).status_code, 422)
        bad = self.client.post('/api/chat/operations/x/undo', json={'request_id': 'u1', 'target': self.pin(ref), 'extra': 1})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.client.post('/api/chat/operations/missing/undo', json={'request_id': 'u1', 'target': self.pin(ref)}).status_code, 409)

    def test_export_endpoint_matches_local_export(self):
        self.drafted()
        app = FastAPI()
        from mn import workspace_api
        app.include_router(workspace_api.router)
        with TestClient(app) as client:
            markdown = client.get('/api/note-pages/' + self.doc['id'] + '/export').json()['markdown']
        self.assertIn('## Endnotes\n\n1. "' + PAGE_FACT, markdown)
        self.assertTrue(markdown.rstrip().rsplit('\n## ', 1)[-1].startswith('Sources consulted'))

    def test_migration_idempotent_and_history_immutable(self):
        self.drafted()
        with db.connect() as con:
            chat.migrate(con)
            chat.migrate(con)
            for statement in ('update note_page_revisions set body_json=?', 'delete from chat_citations where ?=?'):
                with self.assertRaises(Exception):
                    con.execute(statement, ('x',) if statement.count('?') == 1 else (1, 1))


if __name__ == '__main__':
    unittest.main()
