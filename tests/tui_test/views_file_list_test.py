import logging
import unittest
from unittest.mock import Mock

# LogWidget copies the formatter of the first handler when tuiobjects is imported
if not logging.getLogger().handlers:
    logging.getLogger().addHandler(logging.NullHandler())

from stig.client.aiotransmission.torrent import TorrentFileTree  # noqa: E402
from stig.tui import tuiobjects  # noqa: E402,F401
from stig.tui.keymap import KeyMap  # noqa: E402
from stig.tui.views import FileListWidget  # noqa: E402

from ._handle_urwidpatches import setUpModule, tearDownModule  # noqa: E402,F401 isort:skip

def make_torrent(tid, name, **files):
    """`files` maps file names to downloaded bytes of 1000"""
    raw = {'id': tid, 'name': name, 'downloadDir': '/foo',
           'files': [{'name': f'{name}/{fname}', 'length': 1000} for fname in files],
           'fileStats': [{'bytesCompleted': downloaded, 'wanted': True, 'priority': 0}
                         for downloaded in files.values()]}
    return {'id': tid, 'name': name, 'files': TorrentFileTree.create(raw)}


class TestFileListWidget(unittest.TestCase):
    size = (60, 6)  # Header and 5 items

    def setUp(self):
        self.list = FileListWidget(Mock(), KeyMap(), tfilter=None, ffilter=None,
                                   columns=('marked', 'name', '%downloaded'))

    def feed(self, *torrents):
        self.list._handle_files(Mock(torrents=torrents))
        return self.show()

    def show(self):
        # Ignore scrollbar
        self.canvas = self.list.render(self.size, focus=True)
        return [' '.join(row.decode().rstrip('█ ').split()) for row in self.canvas.text[1:] if row.strip()]

    def many_files(self, downloaded=0, number=30):
        return make_torrent(1, 'foo', **{f'f{i:02}': downloaded for i in range(number)})

    def test_empty(self):
        self.assertEqual(self.show(), [])
        self.assertEqual(self.feed(), [])

    def test_files_are_displayed_and_updated(self):
        rows = self.feed(make_torrent(1, 'foo', a=0, b=500))
        self.assertEqual([r.split()[-2:] for r in rows], [['foo', '25'], ['├➤a', '0'], ['└➤b', '50']])
        rows = self.feed(make_torrent(1, 'foo', a=100, b=1000))
        self.assertEqual([r.split()[-2:] for r in rows], [['foo', '55'], ['├➤a', '10'], ['└➤b', '100']])

    def test_invisible_files_are_updated(self):
        self.feed(self.many_files())
        self.list.focus_position = 30
        self.assertEqual(self.show()[-1].split()[-2:], ['└➤f29', '0'])
        self.list.focus_position = 0
        self.show()
        self.feed(self.many_files(downloaded=500))
        self.list.focus_position = 30
        self.assertEqual(self.show()[-1].split()[-2:], ['└➤f29', '50'])

    def test_marks(self):
        self.feed(self.many_files())
        self.list.mark()
        self.assertEqual(self.list.marked_count, 30)
        self.assertTrue(all(row.startswith('#') for row in self.show()))
        self.list.focus_position = 30
        self.assertTrue(all(row.startswith('#') for row in self.show()))
        self.list.unmark()
        self.assertEqual(self.list.marked_count, 29)
        self.assertFalse(self.show()[-1].startswith('#'))
        # Parent isn't completely marked anymore
        self.list.focus_position = 0
        self.assertEqual([row.startswith('#') for row in self.show()], [False] + [True] * 4)

    def test_secondary_filter(self):
        self.feed(make_torrent(1, 'foo', a=0, b=500, ab=1000))
        self.assertEqual(len(self.show()), 4)
        self.list.secondary_filter = '~b'
        rows = self.show()
        self.assertEqual([r.split()[-2:] for r in rows[1:]], [['├➤ab', '100'], ['└➤b', '50']])
        self.list.secondary_filter = None
        rows = self.show()
        self.assertEqual([r.split()[-2:] for r in rows],
                         [['foo', '50'], ['├➤a', '0'], ['├➤ab', '100'], ['└➤b', '50']])

    def test_filter_without_matches(self):
        self.feed(make_torrent(1, 'foo', a=0, b=500))
        self.list.secondary_filter = '~nothing'
        self.assertEqual(self.show(), ['foo (2 files filtered) 25'])
        self.list.secondary_filter = None
        self.assertEqual(len(self.show()), 3)

    def test_file_name_with_newline(self):
        rows = self.feed(make_torrent(1, 'foo', **{'a\nb': 0, 'c': 0}))
        self.assertEqual(rows, ['foo 0', '├➤a 0', '│ b', '└➤c 0'])

    def test_search(self):
        self.feed(self.many_files())
        self.list.focus_match('~f27', reverse=False)
        self.assertEqual(self.list.focused_widget.data['name'], 'f27')

    def test_thousands_of_files(self):
        self.feed(self.many_files(number=2000))
        widgets = list(self.list._filetree.widgets)
        self.assertEqual(len(widgets), 2001)
        self.list.focus_position = 1000
        self.list.mark()
        self.assertEqual(self.list.marked_count, 1)

        # Only cells of visible files are created
        self.assertLess(len(self.list._table), 20)
        for i in range(5):
            self.list.keypress(self.size, 'up')
            self.show()
        self.assertLess(len(self.list._table), 30)

        # Widgets are not created again
        self.assertEqual([id(w) for w in widgets],
                         [id(w) for w in self.list._filetree.widgets])

        # All files are updated
        self.feed(self.many_files(downloaded=500, number=2000))
        for focus_position in (2000, 1000, 1):
            self.list.focus_position = focus_position
            rows = self.show()
            self.assertEqual({row.split()[-1] for row in rows}, {'50'})
            self.assertEqual(any(row.startswith('#') for row in rows), focus_position == 1000)
