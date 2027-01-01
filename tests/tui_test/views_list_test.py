import gc
import logging
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import Mock

import urwid

# LogWidget copies the formatter of the first handler when tuiobjects is imported
if not logging.getLogger().handlers:
    logging.getLogger().addHandler(logging.NullHandler())

from stig.client.sorters.base import SorterBase, SortSpec  # noqa: E402
from stig.tui import tuiobjects  # noqa: E402,F401
from stig.tui.keymap import KeyMap  # noqa: E402
from stig.tui.table import ColumnHeaderWidget  # noqa: E402
from stig.tui.views.base import (CellWidgetBase, ItemWidgetBase,  # noqa: E402
                                 ListWidgetBase, Style)
from stig.tui.views.common_columns import MarkedBase  # noqa: E402
from stig.views import ColumnBase  # noqa: E402

from ._handle_urwidpatches import setUpModule, tearDownModule  # noqa: E402,F401 isort:skip


class Sorter(SorterBase):
    SORTSPECS = {'name': SortSpec(lambda d: d['name'], description='name'),
                 'size': SortSpec(lambda d: d['size'], description='size'),
                 'missing': SortSpec(lambda d: d['missing'], description='missing')}


class Name(ColumnBase, CellWidgetBase):
    width = ('weight', 100)
    align = 'left'
    style = Style(prefix='foo')
    header = urwid.AttrMap(ColumnHeaderWidget(), 'foo.header')
    updates = 0

    def update(self, data):
        type(self).updates += 1
        super().update(data)

    def get_value(self):
        return self.data['name']


class Size(ColumnBase, CellWidgetBase):
    width = 5
    style = Style(prefix='foo')
    header = urwid.AttrMap(ColumnHeaderWidget(), 'foo.header')

    def get_value(self):
        return self.data['size']


class Marked(MarkedBase):
    style = Style(prefix='foo')
    header = urwid.AttrMap(ColumnHeaderWidget(), 'foo.header')


class Item(ItemWidgetBase):
    palette_unfocused = 'foo'
    palette_focused = 'foo.focused'
    columns_focus_map = {}

    @property
    def id(self):
        return self.data['id']


class List(ListWidgetBase):
    tuicolumns = {'name': Name, 'size': Size, 'marked': Marked}
    ListItemClass = Item
    keymap_context = 'foo'
    palette_name = 'foo'
    focusable_items = True
    limit = None

    @property
    def secondary_filter(self):
        return self.limit

    def matches(self, name):
        return name in self.limit if isinstance(self.limit, MissingKey) else self.limit in name

    def _limit_items(self, items):
        self.limit_calls = getattr(self, 'limit_calls', 0) + 1
        if self.limit is not None:
            yield from (w for w in items if not self.matches(w.data['name']))


class MissingKey():
    """Raise KeyError when a filter wants to know if an item matches"""
    def __contains__(self, other):
        raise KeyError('missing')


class UnfocusableList(List):
    focusable_items = False


def make_data(*names):
    return {name: {'id': name, 'name': name, 'size': len(name)} for name in names}


class ListWidgetTestCase(unittest.TestCase):
    size = (30, 6)  # Header and 5 items

    def make_list(self, cls=List, columns=('marked', 'name', 'size'), sort=('name',)):
        Name.updates = 0
        return cls(SimpleNamespace(), KeyMap(), columns=columns, sort=Sorter(sort) if sort else None)

    def feed(self, lst, *names, **kwargs):
        lst._data_dict = make_data(*names)
        lst._invalidate()
        return self.show(lst, **kwargs)

    def show(self, lst, size=None):
        # Keep a reference to the canvas like urwid's screen does
        self.canvas = lst.render(size or self.size, focus=True)
        return [row.decode().split()[0] for row in self.canvas.text[1:] if row.strip()]

    def focused(self, lst):
        return lst.focused_widget.id if lst.focused_widget is not None else None


class TestListWidgetItems(ListWidgetTestCase):
    def test_items_are_sorted_and_first_item_is_focused(self):
        lst = self.make_list()
        self.assertEqual(self.feed(lst, 'c', 'a', 'b'), ['a', 'b', 'c'])
        self.assertEqual(self.focused(lst), 'a')

    def test_added_removed_and_updated_items(self):
        lst = self.make_list()
        self.feed(lst, 'c', 'a', 'b')
        self.assertEqual(self.feed(lst, 'bb', 'd', 'b', 'c'), ['b', 'bb', 'c', 'd'])
        lst._data_dict = {'b': {'id': 'b', 'name': 'x', 'size': 1}}
        lst._invalidate()
        self.assertEqual(self.show(lst), ['x'])
        self.assertEqual(self.feed(lst), [])
        self.assertEqual(self.feed(lst, 'foo', 'bar'), ['bar', 'foo'])
        self.assertEqual(self.focused(lst), 'bar')

    def test_removed_items_are_forgotten(self):
        lst = self.make_list()
        self.feed(lst, 'a', 'b', 'c')
        lst.mark(all=True)
        self.assertEqual(lst.marked_count, 3)
        self.feed(lst, 'b')
        self.assertEqual([w.id for w in lst.marked], ['b'])
        self.assertEqual(list(lst._items), ['b'])
        self.assertEqual(list(lst._table._members), ['b'])

    def test_new_sort_order(self):
        lst = self.make_list()
        self.feed(lst, 'aaa', 'b', 'cc')
        lst.sort = Sorter(('size',))
        self.assertEqual(self.show(lst), ['b', 'cc', 'aaa'])
        self.assertEqual(self.focused(lst), 'aaa')

    def test_sort_order_that_needs_missing_keys(self):
        lst = self.make_list()
        self.feed(lst, 'a', 'b')
        lst.sort = Sorter(('missing',))
        self.assertEqual(self.show(lst), ['a', 'b'])
        lst._data_dict = make_data('a', 'b')
        lst._data_dict['a']['missing'] = 2
        lst._data_dict['b']['missing'] = 1
        lst._invalidate()
        self.assertEqual(self.show(lst), ['b', 'a'])

    def test_items_are_added_and_removed_even_if_keys_are_missing(self):
        lst = self.make_list()
        lst.max_rows = 2
        for key in ('sort', 'limit'):
            lst.sort = Sorter(('name',))
            lst.limit = None
            self.assertEqual(self.feed(lst, 'a', 'b', 'c'), ['a', 'b', 'c'])
            if key == 'sort':
                lst.sort = Sorter(('missing',))
                exp_items = ['a', 'c', 'd']
            else:
                lst.limit = MissingKey()
                exp_items = ['a', 'c']  # We don't know if "d" should be hidden
            self.assertEqual(self.feed(lst, 'd', 'c', 'a'), exp_items)
            self.assertEqual(set(lst._items), {'a', 'c', 'd'})
            self.assertLessEqual(set(lst._table.ids), set(lst._items))

    def test_limited_items(self):
        lst = self.make_list()
        self.feed(lst, 'a1', 'a2', 'b1', 'b2')
        lst.limit = '2'
        lst._invalidate()
        self.assertEqual(self.show(lst), ['a2', 'b2'])
        self.assertEqual(lst.count, 2)
        self.assertEqual(self.feed(lst, 'a1', 'a2', 'b1', 'b2', 'c2'), ['a2', 'b2', 'c2'])
        lst.limit = 'nothing'
        lst._invalidate()
        self.assertEqual(self.show(lst), [])
        lst.limit = None
        lst._invalidate()
        self.assertEqual(self.show(lst), ['a1', 'a2', 'b1', 'b2', 'c2'])

    def test_clear(self):
        lst = self.make_list()
        self.feed(lst, 'a', 'b')
        lst.mark(all=True)
        lst.clear()
        self.assertEqual(self.show(lst), [])
        self.assertEqual(lst.marked_count, 0)
        self.assertEqual(self.feed(lst, 'a', 'b'), ['a', 'b'])
        self.assertFalse(any(w.is_marked for w in lst.items))


class TestListWidgetFocus(ListWidgetTestCase):
    def setUp(self):
        self.lst = self.make_list()
        self.feed(self.lst, 'b', 'd', 'f')
        self.lst.focus_position = 1
        self.assertEqual(self.focused(self.lst), 'd')

    def test_focus_follows_item(self):
        self.feed(self.lst, 'a', 'b', 'c', 'd', 'f')
        self.assertEqual(self.focused(self.lst), 'd')
        self.feed(self.lst, 'd', 'f')
        self.assertEqual(self.focused(self.lst), 'd')

    def test_focused_item_is_removed(self):
        self.feed(self.lst, 'b', 'f')
        self.assertEqual(self.focused(self.lst), 'f')
        self.feed(self.lst, 'b')
        self.assertEqual(self.focused(self.lst), 'b')

    def test_focused_and_preceding_items_are_removed(self):
        self.feed(self.lst, 'a', 'e', 'f', 'g')
        self.assertEqual(self.focused(self.lst), 'f')

    def test_unfocusable_list_stays_scrolled(self):
        lst = self.make_list(cls=UnfocusableList)
        names = [f'{i:02}' for i in range(20)]
        self.feed(lst, *names)
        lst.focus_position = 15
        before = self.show(lst)
        self.assertIn('15', before)
        self.assertNotIn('00', before)
        self.assertEqual(self.feed(lst, *names), before)
        self.assertEqual(self.feed(lst, *names, '20'), before)


class TestListWidgetDoesNoUnnecessaryWork(ListWidgetTestCase):
    names = [f'{i:03}' for i in range(100)]

    def test_moving_focus_does_not_arrange_items(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        calls = lst.limit_calls
        sort = lst._sort.apply = Mock(wraps=lst._sort.apply)
        for i in range(20):
            lst.keypress(self.size, 'down')
            self.show(lst)
        self.assertEqual(self.focused(lst), '020')
        self.assertEqual(lst.limit_calls, calls)
        sort.assert_not_called()

    def test_walker_is_modified_only_if_items_are_arranged_differently(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        modified = Mock()
        urwid.connect_signal(lst._listbox.body, 'modified', modified)
        self.feed(lst, *self.names)
        modified.assert_not_called()
        self.feed(lst, *self.names, 'foo', 'bar', 'baz')
        self.assertEqual(modified.call_count, 1)

    def test_title_updater(self):
        lst = self.make_list()
        lst.title_updater = Mock()
        self.feed(lst, 'a1', 'a2', 'b1')
        lst.title_updater.assert_called_once_with(lst.title, ' [3]')
        self.feed(lst, 'a1', 'a2', 'b1')
        self.assertEqual(lst.title_updater.call_count, 1)
        # Don't report total number of items when some are hidden
        lst.limit = 'a'
        lst._invalidate()
        self.show(lst)
        self.feed(lst, 'a1', 'a2', 'b1')
        self.assertEqual([c[0][1] for c in lst.title_updater.call_args_list], [' [3]', ' [2]'])

    def test_marking_does_not_arrange_items(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        calls = lst.limit_calls
        lst.mark(toggle=True)
        self.show(lst)
        lst.mark(all=True)
        self.show(lst)
        self.assertEqual(lst.limit_calls, calls)


class TestListWidgetCreatesAndUpdatesOnlyVisibleCells(ListWidgetTestCase):
    names = [f'{i:03}' for i in range(100)]

    def test_rows_are_created_when_they_become_visible(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        self.assertEqual(lst.count, 100)
        self.assertLess(len(lst._table._members), 10)
        lst.focus_position = 50
        self.assertIn('050', self.show(lst))
        self.assertLess(len(lst._table._members), 20)

    def test_only_visible_rows_are_updated(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        Name.updates = 0
        self.feed(lst, *self.names)
        self.assertLess(Name.updates, 10)

    def test_visible_items_display_new_data(self):
        # Torrents are updated in place, i.e. it's always the same object
        data = {'id': 'a', 'name': 'old', 'size': 1}
        lst = self.make_list()
        for name in ('old', 'new', 'newer'):
            data['name'] = name
            lst._data_dict = {'a': data}
            lst._invalidate()
            self.assertEqual(self.show(lst), [name])

    def test_invisible_items_display_new_data_when_they_become_visible(self):
        lst = self.make_list(sort=None)
        data = make_data(*self.names)
        lst._data_dict = data
        lst._invalidate()
        canvases = [self.canvas for _ in (self.show(lst),)]
        for new_name in ('foo', 'bar'):
            lst.focus_position = 99
            self.assertNotIn('000', self.show(lst))
            canvases.append(self.canvas)
            data['000']['name'] = new_name
            lst._data_dict = dict(data)
            lst._invalidate()
            self.show(lst)
            canvases.append(self.canvas)
            lst.focus_position = 0
            self.assertEqual(self.show(lst)[0], new_name)
            canvases.append(self.canvas)

    def test_marks_of_invisible_items(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        lst.mark(all=True)
        self.assertEqual(self.show(lst), ['#'] * 5)
        self.assertEqual(lst.marked_count, 100)
        lst.focus_position = 70
        self.assertEqual(self.show(lst), ['#'] * 5)
        lst.unmark(toggle=True)
        self.assertEqual(sorted(self.show(lst)), ['#'] * 4 + ['070'])
        lst.unmark(all=True)
        lst.focus_position = 10
        self.assertNotIn('#', self.show(lst))

    def test_cells_of_invisible_rows_are_removed(self):
        lst = self.make_list()
        lst.max_rows = 20
        self.feed(lst, *self.names)
        lst.focus_position = 1
        lst.mark(toggle=True)
        for i in range(0, 100, 3):
            lst.focus_position = i
            self.assertIn(self.names[i], [row.decode().split()[-2] for row in self.show_all(lst)])
            self.assertLess(len(lst._table), 30)
            self.assertEqual({id for id,w in lst._items.items() if w._cells_widget is not None},
                             set(lst._table.ids))

        # Items look the same when their cells are created again
        self.feed(lst, *self.names)
        lst.focus_position = 0
        self.assertEqual(self.show(lst), ['000', '#', '002', '003', '004'])
        self.assertEqual([w.id for w in lst.marked], ['001'])

    def test_removing_cells_does_not_create_reference_cycles(self):
        lst = self.make_list()
        self.feed(lst, *self.names)
        cell = weakref.ref(lst._table.get_row('001').name)
        self.canvas = None  # Canvases reference the widgets they were created by
        gc.disable()
        try:
            lst._items['001'].forget_cells()
            lst._table.remove('001')
            self.assertIsNone(cell())
        finally:
            gc.enable()

    def show_all(self, lst):
        self.show(lst)
        return [row for row in self.canvas.text[1:] if row.strip()]

    def test_columns_are_changed(self):
        lst = self.make_list(columns=('name',))
        self.feed(lst, *self.names)
        lst.mark(toggle=True)
        lst.columns = ('marked', 'size', 'name')
        self.assertEqual(self.show(lst), ['#', '3', '3', '3', '3'])
        self.assertEqual(self.canvas.text[2].split(), [b'3', b'001'])
        lst.focus_position = 99
        self.assertEqual(self.show(lst), ['3'] * 5)
