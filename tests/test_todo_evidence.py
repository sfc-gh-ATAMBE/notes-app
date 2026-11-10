"""Synthetic fixtures only; no private databases, connectors or live model calls."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mn import config, db, knowledge, server, slack_todos, snow, summarize, todo_evidence


class TaskEvidence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [mock.patch.object(config, 'DATA_DIR', self.root),
                        mock.patch.object(config, 'CONFIG_PATH', self.root / 'config.json'),
                        mock.patch.object(db, 'DB_PATH', self.root / 'test.db')]
        for patch in self.patches:
            patch.start()
        db.init()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def test_meeting_extraction_separate_quote_only_and_source_validation(self):
        mid = db.create_meeting('Synthetic meeting')
        segs = [{'speaker': 'Others', 'text': 'Arjun, review this tomorrow', 'start_s': 1}]
        response = {'items': [{'title': 'Review', 'evidence': segs[0]['text'], 'ts': '00:01'}]}
        with mock.patch.object(snow, 'complete', return_value=json.dumps(response)):
            result = summarize.extract_my_todos(mid, '', segs, 'zoom', config.load(), db.get_meeting(mid))
        self.assertEqual(result[0]['body'], '')
        self.assertEqual(result[0]['evidence']['quote'], segs[0]['text'])
        self.assertEqual(result[0]['evidence']['timestamp'], '00:01')
        db.suggest_todos(mid, result)
        self.assertEqual(db.todo_snapshot()['suggested'][0]['evidence'], result[0]['evidence'])
        response['items'][0]['evidence'] = 'Invented quote'
        with mock.patch.object(snow, 'complete', return_value=json.dumps(response)):
            self.assertEqual(summarize.extract_my_todos(mid, '', segs, 'zoom', config.load(), db.get_meeting(mid)), [])

    def test_summarize_offers_meeting_todos_and_preserves_reviewed_ones(self):
        # Regression: document unification dropped the extraction call, so meetings stopped
        # producing TODO suggestions. The owner's microphone channel is unverified likely-mine evidence.
        mid = db.create_meeting('Synthetic sync')
        quote = 'I will send Tu the variance deck by Friday'
        db.replace_segments(mid, 'local', [
            {'start': 0, 'end': 4, 'speaker': 'Arjun', 'audio_channel': 'mic', 'text': quote + '. ' + 'Plus context words. ' * 12},
            {'start': 5, 'end': 9, 'speaker': 'Others', 'audio_channel': 'system', 'text': 'Sounds good, thanks. ' * 10}])
        db.update_meeting(mid, status='done', transcript_source='local')
        document = json.dumps({'markdown': '## Discussion\nVariance deck (00:00).\n## Next steps\n- Send deck.'})
        prompts = []

        def model(prompt, **kwargs):
            prompts.append(prompt)
            if 'write them as TODOs' in prompt:
                return 'Here are the items: ' + json.dumps({'items': [{'title': 'Send Tom the variance deck',
                                                                        'details': 'By Friday', 'evidence': quote}]})
            return document
        with mock.patch.object(snow, 'complete_existing', side_effect=model), \
             mock.patch.object(snow, '_conn', side_effect=AssertionError('background job must not open SSO')):
            summarize.summarize(mid)
        todo_prompt = next(p for p in prompts if 'write them as TODOs' in p)
        self.assertIn('Microphone (identity unknown)', todo_prompt)
        self.assertIn('not verified', todo_prompt)
        [task] = db.list_todos('suggested')
        self.assertEqual((task['title'], task['meeting_id']), ('Send Tom the variance deck', mid))
        self.assertEqual(json.loads(task['evidence_json'])['quote'], quote)
        # Accepted items survive a re-summarize; a failing extractor never loses the summary.
        db.set_todo_status(task['id'], 'active')

        def broken(prompt, **kwargs):
            if 'write them as TODOs' in prompt:
                raise RuntimeError('model unavailable')
            return document
        with mock.patch.object(snow, 'complete_existing', side_effect=broken):
            self.assertIn('Next steps', summarize.summarize(mid))
        self.assertEqual([t['id'] for t in db.list_todos('active')], [task['id']])

    def test_accept_body_save_conflict_and_inference_keep_server_proof(self):
        message = {'key': 'C1:1000.1', 'ts': '1000.1', 'text': 'Please review this tomorrow',
                   'context': '', 'requester': 'Requester', 'url': 'https://team.slack.com/archives/C1/p1'}
        output = {'tasks': [{'title': 'Review', 'body': 'Review the proposal',
                            'ownership_evidence': message['text'], 'owned_by_current_user': True,
                            'deadline_evidence': 'tomorrow'}]}
        with mock.patch.object(snow, 'complete_existing', return_value=json.dumps(output)):
            extracted = slack_todos.extract(message, {'id': 'U1'})
        db.suggest_slack(message, extracted)
        task = db.list_todos('suggested')[0]
        proof = task['evidence']
        self.assertEqual(task['body'], 'Review the proposal')
        self.assertEqual(proof['url'], message['url'])
        version = db.set_todo_status(task['id'], 'active')
        document = server.TodoDoc(base_version=version, items=[{**task, 'body': 'Edited description',
                                  'evidence': {'ownership_quote': 'Forged'}, 'evidence_json': '{}'}])
        server.save_todos(document)
        saved = db.list_todos('active')[0]
        self.assertEqual(saved['body'], 'Edited description')
        self.assertEqual(saved['evidence'], proof)
        conflict = server.save_todos(document)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(json.loads(conflict.body)['items'][0]['evidence'], proof)
        with db.connect() as con:
            context = knowledge.context(con, 'todo:' + task['id'])
        self.assertEqual(context['sources'][0]['evidence'], proof)
        self.assertIn(message['text'], context['sources'][0]['text'])
        self.assertNotIn(message['text'], (self.root / 'todos.md').read_text())

    def test_legacy_exact_trailers_all_statuses_once_and_no_loss(self):
        mid = db.create_meeting('Legacy meeting')
        meeting_body = 'Task details\nEvidence: “Arjun will review”\nFrom "Legacy meeting" at 00:12\nDeadline evidence: tomorrow'
        slack_body = 'Task details\n\nOwnership evidence:\nPlease review\nDeadline evidence:\ntomorrow'
        cases = [(meeting_body, mid, None, 'active', False),
                 (meeting_body, mid, None, 'suggested', False),
                 (slack_body, None, 'slack', 'dismissed', False),
                 (meeting_body, mid, None, 'active', True)]
        with db.connect() as con:
            con.execute("delete from meta where key='todo_evidence_v1'")
            for index, (body, meeting, source, status, edited) in enumerate(cases):
                con.execute('insert into todos(id,title,body,meeting_id,source,source_message_key,status,created_at,updated_at) values(?,?,?,?,?,?,?,?,?)',
                            (f'legacy-{index}', 'Task', body, meeting, source, 'C1:1000.1' if source else None, status, 1, 2 if edited else 1))
        before = db.todo_version()
        db.init()
        self.assertEqual(db.todo_version(), before + 1)
        with db.connect() as con:
            tasks = [todo_evidence.decode(row) for row in con.execute('select * from todos order by id')]
        self.assertEqual([task['body'] for task in tasks], ['Task details'] * 3 + [meeting_body])
        self.assertEqual([task['evidence']['legacy_body'] for task in tasks], [item[0] for item in cases])
        db.init()
        self.assertEqual(db.todo_version(), before + 1)

    def test_user_prose_ambiguous_trailers_and_non_sources_not_stripped(self):
        base = {'meeting_id': 'm1', 'meeting_title': 'Meeting', 'source': None,
                'source_message_key': None, 'created_at': 1, 'updated_at': 1}
        bodies = ['My Evidence: is useful', 'Evidence: user words\nMore prose',
                  'Task\nEvidence: “quote”\nFrom "Meeting" at 00:12\nMy custom suffix',
                  'Evidence: user header\nTask\nEvidence: “quote”\nFrom "Meeting" at 00:12',
                  'Task\nEvidence: “quote”\nFrom "Renamed" at 00:12']
        for body in bodies:
            self.assertEqual(todo_evidence.legacy_split({**base, 'body': body}), (body, None))
        body = 'Task\n\nOwnership evidence:\nquote\nUncertain user continuation'
        self.assertEqual(todo_evidence.legacy_split({**base, 'meeting_id': None, 'source': 'slack',
                                                   'source_message_key': 'key', 'body': body}), (body, None))

    def test_multiline_quotes_remain_verbatim_for_graph_citations(self):
        quote = 'Arjun will review\nthen share "feedback"'
        mid = db.create_meeting('Source')
        db.suggest_todos(mid, [{'title': 'Review', 'body': 'Task only', 'evidence': {'quote': quote}}])
        task = db.list_todos('suggested')[0]
        with db.connect() as con:
            context = knowledge.context(con, 'todo:' + task['id'])
        self.assertIn(quote, context['sources'][0]['text'])
        self.assertEqual(context['sources'][0]['evidence']['quote'], quote)

    def test_evidence_bounds_url_and_client_metadata_ignored(self):
        for value in ([], {'unknown': 'x'}, {'quote': 'x' * 16001}, {'quote': 1},
                      {'url': 'javascript:alert(1)'}, {'url': 'https://team.slack.com.evil.test/archives/x'}):
            with self.assertRaises(ValueError):
                todo_evidence.encode(value)
        db.save_todos([{'id': 'manual-task', 'title': 'Manual', 'body': 'Evidence: my prose',
                        'done': False, 'evidence': {'quote': 'Forged'}, 'evidence_json': '{}'}])
        self.assertIsNone(db.list_todos('active')[0]['evidence'])
        self.assertNotIn('evidence', server.TodoItem.model_fields)
