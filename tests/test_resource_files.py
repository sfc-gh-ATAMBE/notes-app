import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mn import resource_files, resources


class ResourceFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(resource_files, 'DIR', self.tmp / 'store')
        patcher.start(); self.addCleanup(patcher.stop)

    def test_store_is_content_addressed_and_url_is_graph_safe(self):
        src = self.tmp / 'Briefing Nov.HTML'
        src.write_text('<h1>hi</h1>')
        name = resource_files.store(src)
        self.assertRegex(name, r'^[0-9a-f]{64}\.html$')
        self.assertEqual(resource_files.store(src), name)
        self.assertEqual(resource_files.resolve(name).read_text(), '<h1>hi</h1>')
        public, identity, private = resources.safe_url(resource_files.url(name, 8765))
        self.assertEqual(public, f'http://127.0.0.1:8765/files/{name}')
        self.assertFalse(private)

    def test_resolve_rejects_paths_and_unknown_names(self):
        for bad in ('../meetings.db', 'x' * 64, '0' * 64 + '/a', '', None):
            self.assertIsNone(resource_files.resolve(bad))
        self.assertIsNone(resource_files.resolve('0' * 64 + '.html'))

    def test_store_rejects_missing(self):
        with self.assertRaises(ValueError):
            resource_files.store(self.tmp / 'nope.pdf')


if __name__ == '__main__':
    unittest.main()
