import unittest

import urwid

from ._handle_urwidpatches import setUpModule, tearDownModule  # noqa: F401


class TestListBox_scrolling_API(unittest.TestCase):
    def mk_test_subjects(self, *listbox_items):
        listbox = urwid.ListBox(
            urwid.SimpleListWalker(list(listbox_items))
        )
        return listbox

    def test_rows_max(self):
        size = (10, 5)

        listbox = self.mk_test_subjects()
        self.assertEqual(listbox.rows_max(size), 0)

        listbox = self.mk_test_subjects(urwid.Text('1'),
                                        urwid.Text('2'),
                                        urwid.Text('3'))
        self.assertEqual(listbox.rows_max(size), 3)

        listbox = self.mk_test_subjects(urwid.Text('1'),
                                        urwid.Text('2\n3'),
                                        urwid.Text('4\n5\n6'))
        self.assertEqual(listbox.rows_max(size), 6)

    def test_estimate_rows(self):
        class Row(urwid.Text):
            def rows(self, size, focus=False):
                measured.add(self.text)
                return super().rows(size, focus)

        measured = set()
        size = (10, 5)
        names = [str(i) for i in range(50)]
        listbox = self.mk_test_subjects(*(Row(name) for name in names))

        def get_scroll_info(estimate):
            measured.clear()
            listbox.estimate_rows = estimate
            listbox._invalidate()
            return listbox.get_scrollpos(size), listbox.rows_max(size)

        for focus_position in (0, 1, 3, 10, 48, 49, 20):
            listbox.focus_position = focus_position
            listbox.render(size)
            estimated = get_scroll_info(estimate=True)
            self.assertLess(len(measured), 10)
            exact = get_scroll_info(estimate=False)
            self.assertEqual(measured, set(names))
            self.assertEqual(estimated, exact)
        self.assertEqual(exact[1], 50)

    def test_get_scrollpos(self):
        # 7 lines total
        listbox = self.mk_test_subjects(urwid.Text('a1'),
                                        urwid.Text('a2'),
                                        urwid.Text('a3'),
                                        urwid.Text('b4\nb5'),
                                        urwid.Text('c6\nc7'))
        size = (10, 5)

        # Go 3 lines down to reach the bottom
        for i in range(3):
            self.assertEqual(listbox.get_scrollpos(size), i)
            listbox.keypress(size, 'down')

        # Hitting 'down' again doesn't do anything
        bottom_pos = i
        for i in range(3):
            self.assertEqual(listbox.get_scrollpos(size), bottom_pos)
            listbox.keypress(size, 'down')

        # Go 3 lines up to reach the top
        for i in reversed(range(3)):
            self.assertEqual(listbox.get_scrollpos(size), i)
            listbox.keypress(size, 'up')

        # Hitting 'up' again doesn't do anything
        top_pos = i
        for i in range(3):
            self.assertEqual(listbox.get_scrollpos(size), top_pos)
            listbox.keypress(size, 'top')
