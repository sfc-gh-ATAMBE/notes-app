"""Name resolution is tested with synthetic people, a mocked model and fake Slack only."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mn import config, db, knowledge, name_resolution as nr, summarize


SLACK_TEXT = json.dumps({'results': '# Search Results\n\n## Users (3 results)\n'
    '1. Nolan Webber - U00000001 - nolan.webber@example.com - Principal Software Engineer II, TLM\n'
    '2. Nolan Hunt - U00000003 - nolan.hunt@example.com - Principal Software Engineer II\n'
    '3. Nolan Birch - U00000002 - nolan.birch@example.com - Principal Technical Architect\n'})


class FakeSlack:
    def __init__(self, text=SLACK_TEXT, fail=None):
        self.text, self.fail, self.calls = text, fail, []

    def call(self, name, args, timeout=60):
        self.calls.append((name, args))
        if self.fail:
            raise self.fail
        return self.text


def mentions(*items):
    return lambda prompt: json.dumps({'mentions': [{'mention': m, 'segment_idx': 1, 'context': c} for m, c in items]})


class NameResolutionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        directory = Path(self.temp.name)
        self.patches = [mock.patch.object(config, 'DATA_DIR', directory),
                        mock.patch.object(config, 'CONFIG_PATH', directory / 'config.json'),
                        mock.patch.object(db, 'DB_PATH', directory / 'meetings.db')]
        for patch in self.patches:
            patch.start()
        db.init()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def slack(self, **kwargs):
        fake = FakeSlack(**kwargs)
        return nr.SlackLookup(lambda: fake), fake

    def test_similarity_tolerates_transcription_errors(self):
        self.assertGreater(nr.similarity('Nolan Vebber', 'Nolan Webber'), .82)
        self.assertLess(nr.similarity('Nolan Vebber', 'Nolan Hunt'), .75)
        self.assertEqual(nr.similarity('Mira Patel', 'Mira Patel'), 1.0)
        self.assertGreater(nr.similarity('Ji Min', 'Jimin Oh'), .82)
        # Short tokens and email fragments must not sound alike.
        self.assertLess(nr.similarity('Ji Min', 'P Zhang Com'), .6)

    def test_group_calendars_and_duplicate_people_ignored(self):
        with db.connect() as con:
            knowledge.person(con, 'c_examplegroupcalendar0000000@group.calendar.google.com', 'a',
                             [('email', '', 'c_examplegroupcalendar0000000@group.calendar.google.com')])
            knowledge.person(con, 'Mark Dupont', 'a')
            knowledge.person(con, 'Mark Dupont', 'b')
        lookup, _ = self.slack(text='')
        out, results, _ = nr.run({'attendees': ''}, '## A\nMark Dupond joined.\n## Next steps\n- x', [],
                                 complete=mentions(('Mark Dupond', '')), slack=lookup)
        self.assertEqual(results[0]['status'], 'resolved')
        self.assertIn('Mark Dupont joined.', out)
        self.assertFalse(any('calendar.google' in c['email'] for r in results for c in r['candidates']))

    def test_misspelled_name_is_overwritten_from_slack(self):
        lookup, fake = self.slack()
        md = '## Architecture\nIncluding architect Nolan Vebber in discussion. Nolan Vebber may help.\n## Next steps\n- Send Nolan Vebber the notes'
        out, results, notes = nr.run({'attendees': ''}, md, [{'idx': 1, 'text': 'Nolan Vebber'}],
                                     complete=mentions(('Nolan Vebber', 'architect, principal engineer')), slack=lookup)
        self.assertEqual(results[0]['status'], 'resolved')
        self.assertIn('Nolan Webber (likely nolan.webber@)', out)
        self.assertEqual(out.count('(likely nolan.webber@)'), 1)
        self.assertNotIn('Vebber', out)
        self.assertTrue(out.rstrip().split('\n')[-2].startswith('## Next steps'))
        self.assertTrue(all(name == 'slack_search_users' for name, _ in fake.calls))

    def test_knowledge_graph_alias_and_attendee_preferred(self):
        with db.connect() as con:
            key = knowledge.person(con, 'Mira Patel', 'test', [('email', '', 'mira.chen@example.com')])
        lookup, _ = self.slack(text='')
        out, results, _ = nr.run({'attendees': 'mira.chen@example.com'}, '## Notes\nMeera Patel owns it.\n## Next steps\n- none',
                                 [], complete=mentions(('Meera Patel', 'owner')), slack=lookup)
        self.assertEqual(results[0]['candidates'][0]['person_id'], key)
        self.assertIn('Mira Patel (likely mira.chen@) owns it.', out)

    def test_ambiguous_is_listed_not_overwritten(self):
        lookup, _ = self.slack()
        md = '## Notes\nNolan joined.\n## Next steps\n- none'
        out, results, _ = nr.run({'attendees': ''}, md, [], complete=mentions(('Nolan', '')), slack=lookup)
        self.assertEqual(results[0]['status'], 'ambiguous')
        self.assertIn('Nolan joined.', out)
        self.assertIn('## People mentioned', out)
        self.assertLess(out.index('## People mentioned'), out.index('## Next steps'))

    def test_slack_unavailable_and_model_failure_leave_text(self):
        lookup, _ = self.slack(fail=RuntimeError('login required'))
        md = '## Notes\nNolan Vebber spoke.\n## Next steps\n- none'
        out, results, notes = nr.run({'attendees': ''}, md, [], complete=mentions(('Nolan Vebber', '')), slack=lookup)
        self.assertEqual(out, md)
        self.assertEqual(notes['slack'], 'RuntimeError')
        def broken(prompt):
            raise TimeoutError('slow')
        out, results, notes = nr.run({'attendees': ''}, md, [], complete=broken, slack=lookup)
        self.assertEqual(out, md)
        self.assertIn('error', notes)

    def test_handwritten_lines_protected(self):
        lookup, _ = self.slack()
        md = '## Notes\nAsk Nolan Vebber about SPCS\nNolan Vebber agreed.\n## Next steps\n- none'
        out, _, _ = nr.run({'attendees': ''}, md, [], ['Ask Nolan Vebber about SPCS'],
                           complete=mentions(('Nolan Vebber', 'architect')), slack=lookup)
        self.assertIn('Ask Nolan Vebber about SPCS', out)
        self.assertIn('Nolan Webber (likely nolan.webber@) agreed.', out)

    def test_owner_fragments_and_partials_of_resolved_people_not_flagged(self):
        lookup, _ = self.slack()
        md = '## A\nNolan Vebber joined; Nolan agreed. Arjun and Oh spoke.\n## Next steps\n- x'
        out, results, _ = nr.run({'attendees': ''}, md, [], owner_names=['Arjun', 'Arjun Tambe'], slack=lookup,
                                 complete=mentions(('Nolan Vebber', 'architect'), ('Nolan', ''), ('Arjun', ''), ('Oh', '')))
        self.assertEqual([r['mention'] for r in results], ['Nolan Vebber'])
        self.assertNotIn('## People mentioned', out)
        self.assertIn('Nolan agreed', out)

    def test_suggestions_are_pending_idempotent_and_accept_adds_alias(self):
        mid = db.create_meeting('Latency review', start_ts=time.time())
        lookup, _ = self.slack()
        _, results, _ = nr.run({'attendees': ''}, '## A\nNolan Vebber\n## Next steps\n- x', [],
                               complete=mentions(('Nolan Vebber', 'architect')), slack=lookup)
        with db.connect() as con:
            first = knowledge.suggest_mentions(con, mid, results, '2026-11-10')
            second = knowledge.suggest_mentions(con, mid, results, '2026-11-10')
            self.assertEqual(first, second)
            rows = con.execute("select * from knowledge_claims where relation='mentioned_as'").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['decision'], 'pending')
            self.assertFalse(con.execute("select 1 from people where name='Nolan Webber'").fetchone())
        row = knowledge.review('knowledge_claims', first[0], 0, 'accepted')
        with db.connect() as con:
            person = con.execute('select * from people where id=?', (row['person_id'],)).fetchone()
            self.assertEqual(person['name'], 'Nolan Webber')
            self.assertIn('Nolan Vebber', json.loads(person['aliases']))
            ident = con.execute('select * from person_identifiers where person_id=?', (row['person_id'],)).fetchone()
            self.assertEqual((ident['value'], ident['verified']), ('nolan.webber@example.com', 0))

    def test_known_spelling_needs_no_suggestion(self):
        with db.connect() as con:
            knowledge.person(con, 'Nolan Webber', 'test', [('email', '', 'nolan.webber@example.com')])
        lookup, _ = self.slack()
        _, results, _ = nr.run({'attendees': ''}, '## A\nNolan Webber\n## Next steps\n- x', [],
                               complete=mentions(('Nolan Webber', '')), slack=lookup)
        mid = db.create_meeting('x', start_ts=time.time())
        with db.connect() as con:
            self.assertEqual(knowledge.suggest_mentions(con, mid, results, '2026-11-10'), [])


if __name__ == '__main__':
    unittest.main()
