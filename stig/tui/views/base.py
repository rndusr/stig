# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details
# http://www.gnu.org/licenses/gpl-3.0.txt

import collections
import functools
import operator

import urwid
from urwid import ScrollBar

from ..main import redraw_screen
from ..table import ColumnHeaderWidget, Table
from ..tuiobjects import bottombar

from ...logging import make_logger  # isort:skip
log = make_logger(__name__)


class Style():
    """Map standard attributes to those defined in a urwid palette

    prefix: common prefix of all attributes
    extras: additional attributes (e.g. 'header')
    modes: additional subsections with 'focused' and 'unfocused' attributes
           (e.g. 'highlighted')
    focusable: True if 'focused' attributes should be mapped, False otherwise
    """

    def __init__(self, prefix, modes=(), extras=(), focusable=True):
        self._attribs = {
            'unfocused': self.dotify(prefix, 'unfocused')
        }
        for extra in extras:
            self._attribs[extra] = self.dotify(prefix, extra)

        if focusable:
            self._attribs['focused'] = self.dotify(prefix, 'focused')

        for mode in modes:
            self._attribs[mode + '.focused'] = self.dotify(prefix, mode, 'focused')
            self._attribs[mode + '.unfocused'] = self.dotify(prefix, mode, 'unfocused')

    def attrs(self, mode=None, focused=False):
        """Get attributes as specified in the urwid palette

        mode: one of the modes specified during initialization
        focused: If True the '...focused' attributes are returned,
                 '...unfocused otherwise
        """
        mode = '' if not mode else mode
        name = self.dotify(mode, 'focused' if focused else 'unfocused')
        if name in self._attribs:
            return self._attribs[name]
        else:
            return self._attribs[mode]

    @property
    def focus_map(self):
        """Map of all '...unfocused' -> '...focused' attributes"""
        focus_map = {}
        attribs = self._attribs
        for name in attribs:
            if name.endswith('unfocused'):
                name_focused = name[:-9] + 'focused'
                focus_map[attribs[name]] = attribs[name_focused]
        return focus_map

    @staticmethod
    def dotify(*strings):
        """Join non-empty strings with a '.'"""
        return '.'.join(x for x in (strings) if x)


class CellWidgetBase(urwid.WidgetWrap):
    """Base class for cells in items in Torrent/File/Peer/... lists"""

    style = collections.defaultdict(lambda: 'default')
    header = urwid.AttrMap(ColumnHeaderWidget(left='', right=''), 'header')
    width = ('weight', 100)
    align = 'right'

    def __init__(self):
        self.value = None
        self.text = urwid.Text('', wrap=self.wrap, align=self.align)
        self.attrmap = urwid.AttrMap(self.text, self.style.attrs('unfocused'))
        return super().__init__(self.attrmap)

    def update(self, data):
        self.data = data
        new_value = self.get_value()
        new_text = str(new_value)
        if self.text.text != new_text:
            self.value = new_value
            self.text.set_text(new_text)
            attr = self.style.attrs(self.get_mode(), focused=False)
            self.attrmap.set_attr_map({None: attr})

    def get_mode(self):
        return None

    @classmethod
    def set_header(cls, left=None, right=None):
        if left is not None:
            cls.header.base_widget.left = str(left)
        if right is not None:
            cls.header.base_widget.right = str(right)


class ItemWidgetBase(urwid.delegate_to_widget_mixin('_row')):
    """
    Base class for items in Torrent/File/Peer/... lists

    Lists can have thousands of items, but only a few of them fit on the screen.
    Creating and updating cell widgets is expensive, so we don't do that until
    urwid wants to know something about the actual widget, which only happens if
    it is (about to become) visible.
    """

    # Derived classes must set these class attributes; lists with unfocusable
    # items (e.g. peer lists) don't have to set palette_focused and
    # columns_focus_map.
    columns_focus_map = NotImplemented
    palette_unfocused = NotImplemented
    palette_focused   = NotImplemented

    def __init__(self, data, make_cells):
        """
        data: Info of torrent/tracker/file/peer/... as mapping
        make_cells: Callable that returns a Group instance that combines cell
                    widgets horizontally
        """
        super().__init__()
        self._data = data
        self._make_cells = make_cells
        self._cells_widget = None
        self._row_widget = None
        self._is_outdated = True
        self._is_marked = False

    def update(self, data):
        self._data = data
        self._is_outdated = True
        # Drop cached canvas so urwid asks for the updated widget
        self._invalidate()

    @property
    def _cells(self):
        """Group of up-to-date cell widgets"""
        if self._cells_widget is None:
            self._cells_widget = self._make_cells()

        if self._is_outdated:
            self._is_outdated = False
            for widget in self._cells_widget.widgets:
                if hasattr(widget, 'update'):
                    widget.update(self._data)
            self._update_marked_cell()

        return self._cells_widget

    def forget_cells(self):
        """Free resources until this item becomes visible again"""
        self._cells_widget = None
        self._row_widget = None
        self._is_outdated = True

    @property
    def _row(self):
        """The actual widget that is displayed"""
        cells = self._cells
        if self._row_widget is None:
            # Create focusable or unfocusable item widget
            if self.columns_focus_map is not NotImplemented:
                self._row_widget = urwid.AttrMap(
                    urwid.AttrMap(cells, attr_map=None, focus_map=self.columns_focus_map),
                    self.palette_unfocused, self.palette_focused
                )
            else:
                self._row_widget = urwid.AttrMap(cells, self.palette_unfocused)
        return self._row_widget

    @property
    def id(self):
        """Unique, hashable ID of the displayed item"""
        raise NotImplementedError()

    @property
    def data(self):
        """Displayed data in dictionary form"""
        return self._data

    @property
    def is_marked(self):
        """Whether this item has been marked by the user"""
        return self._is_marked

    @is_marked.setter
    def is_marked(self, is_marked):
        self._is_marked = bool(is_marked)
        if self._cells_widget is not None:
            self._update_marked_cell()

    def _update_marked_cell(self):
        if self._cells_widget.exists('marked'):
            self._cells_widget.marked.is_marked = self._is_marked


class ListWidgetBase(urwid.WidgetWrap):
    """Base class for Torrent/File/Peer/... lists"""

    # Derived classes must set these class attributes
    tuicolumns      = NotImplemented
    ListItemClass   = NotImplemented
    keymap_context  = NotImplemented
    palette_name    = NotImplemented
    focusable_items = False

    # Remove cell widgets of invisible items if there are more than this many (or
    # 3 screens if that is more)
    max_rows = 200

    def __init__(self, srvapi, keymap, columns=None, sort=None, title=None):
        self._srvapi = srvapi
        self._keymap = keymap

        if self.focusable_items:
            self._ListItemClass = keymap.wrap(self.ListItemClass, context=self.keymap_context)
        else:
            self._ListItemClass = self.ListItemClass

        self._data_dict = None
        self._marked = set()

        self._items = {}  # Map item IDs to ItemWidgetBase instances, including hidden ones
        self._must_arrange_items = False

        self._sort = sort
        self._sort_orig = sort

        self._title_name = title
        self.title_updater = None
        self._displayed_title = None

        self._table = Table(**self.tuicolumns)
        self._table.columns = columns or ()

        self._search_filter  = None
        self._search_reverse = False

        if self.focusable_items:
            walker = urwid.SimpleFocusListWalker([])
        else:
            walker = urwid.SimpleListWalker([])
        self._listbox = keymap.wrap(urwid.ListBox, context=self.keymap_context + 'list')(walker)

        listbox_sb = urwid.AttrMap(
            ScrollBar(urwid.AttrMap(self._listbox, self.palette_name)),
            self.palette_name + '.scrollbar'
        )
        pile = urwid.Pile([
            ('pack', urwid.AttrMap(self._table.headers, self.palette_name + '.header')),
            listbox_sb
        ])

        super().__init__(pile)

    def __repr__(self):
        return '<%s %s, #%s>' % (type(self).__name__, self.title, id(self))

    @redraw_screen
    def _invalidate(self):
        """
        Update, filter and sort items the next time this list is rendered

        This must be called if anything changes that affects which items are
        listed or their order.  It is not called if only the appearance of some
        child widget changes, e.g. when the user moves the focus.
        """
        self._must_arrange_items = True
        # Unless we've been rendered, we don't know how many items are hidden
        if self.secondary_filter is None:
            self._update_title()
        super()._invalidate()

    def _update_title(self):
        # First argument can be cropped if too long, second argument is fixed
        title = (self.title, ' [%d]' % self.count)
        if self.title_updater is not None and title != self._displayed_title:
            self._displayed_title = title
            self._run_title_updater(*title)

    # If the title changes while we are rendered, the tab bar is already drawn
    @redraw_screen
    def _run_title_updater(self, *title):
        self.title_updater(*title)

    def render(self, size, focus=False):
        # NOTE: This is called every time the focus moves, so don't do anything
        #       here that takes longer if there are more items.
        if self._data_dict is not None:
            self._update_items(self._data_dict)
            self._data_dict = None
            self._must_arrange_items = True

        if self._must_arrange_items:
            self._must_arrange_items = False
            self._arrange_items()

        # Update number of marked items in this list
        bottombar.marked.update(len(self._marked))

        self._forget_invisible_cells(maxrow=size[1])

        # focus=True because we always want to highlight the focused item, for
        # example when the CLI is open
        return super().render(size, focus=True)

    def _forget_invisible_cells(self, maxrow):
        """
        Remove cell widgets that are more than one screen away from the focus

        Every cell consists of many objects that Python's garbage collector must
        look at regularly.  After scrolling through a list with thousands of
        items, that can freeze the TUI for more than a second.
        """
        if len(self._table) > max(self.max_rows, 3 * maxrow):
            walker = self._listbox.body
            focus = walker.focus or 0
            nearby = {w.id for w in walker[max(0, focus - maxrow):focus + maxrow + 1]}
            for id in self._table.ids:
                if id not in nearby:
                    self._items[id].forget_cells()
                    self._table.remove(id)

    def _update_items(self, data_dict):
        """Create, update and remove item widgets so they match `data_dict`"""
        items = self._items

        for id in tuple(items):
            if id not in data_dict:
                # self._marked may have a reference, too
                self._marked.discard(items.pop(id))
                self._table.remove(id)

        for id,data in data_dict.items():
            if id in items:
                items[id].update(data)
            else:
                items[id] = self._ListItemClass(data, functools.partial(self._table.get_row, id))

    def _arrange_items(self):
        """Filter and sort item widgets"""
        # urwid's list walkers look for the new focus and announce a change
        # every time they are modified, and finding an item in them is slow.
        # Do everything with normal lists and sets and modify the walker once.
        walker = self._listbox.body
        items = self._items.values()

        # Keys may be missing when adding a new filter or sort order that needs
        # previously unneeded keys (e.g. "started" needs "time-started", which
        # is normally not used).  The new request is already registered in
        # client.trequestpool and we are called again when the response with the
        # new keys arrives.
        try:
            hidden = set(self._limit_items(items))
        except KeyError as e:
            log.debug('Cannot filter items yet because of missing key: %r', e)
            hidden = set(items).difference(walker)

        visible = {w for w in items if w not in hidden}
        remaining = [w for w in walker if w in visible]
        added = visible.difference(remaining)
        arranged = remaining + [w for w in items if w in added]
        if self._sort is not None:
            try:
                arranged = self._sort.apply(arranged, item_getter=operator.attrgetter('data'))
            except KeyError as e:
                log.debug('Cannot sort items yet because of missing key: %r', e)

        focused_widget = self.focused_widget
        if focused_widget is not None and len(remaining) < len(walker):
            # Keep focus on the same item or move it to the next remaining item
            focus_position = sum(w in visible for w in walker[:walker.focus])
            walker[:] = remaining
            if remaining:
                walker.focus = min(focus_position, len(remaining) - 1)
            focused_widget = self.focused_widget

        if arranged != walker:
            walker[:] = arranged
            if focused_widget is not None:
                # Ensure focus doesn't change when items are added or moved
                if focused_widget is not self.focused_widget:
                    self._listbox.focus_position = arranged.index(focused_widget)
            elif self.focusable_items:
                # The walker was empty and moved the focus behind the new items
                walker.focus = 0

        self._update_title()

    def _limit_items(self, existing_widgets):
        """Iterate over widgets in `existing_widgets` that should be hidden"""
        return ()

    def _iterate_items(self, start, reverse):
        k = -1 if reverse else 1
        end = 0 if reverse else None
        start += k
        start = 0 if start > self.count else start
        cur = start
        for item in self._items_slice(start, end, k):
            yield (cur, item)
            cur += k
        if k == 1:
            # search hit BOTTOM continuing from TOP
            cur = 0
        elif k == -1:
            # search hit TOP continuing from BOTTOM
            cur = self.count-1
        for item in self._items_slice(cur, self.focus_position, k):
            yield (cur, item)
            cur += k

    def _focus_match(self, f, reverse, new=True):
        if new:
            self._search_filter = f
            self._search_reverse = reverse
        start = self.focus_position
        for pos, item in self._iterate_items(start, reverse):
            if f.match(item.data):
                self.focus_position = pos
                return

    def focus_next_match(self):
        if self.search_filter is None:
            raise ValueError('Cannot focus next match: no search filter set')
        self._focus_match(self.search_filter, self.search_reverse, False)

    def focus_prev_match(self):
        if self.search_filter is None:
            raise ValueError('Cannot focus previous match: no search filter set')
        self._focus_match(self.search_filter, not self.search_reverse, False)


    def clear(self):
        """Remove all list items"""
        self._data_dict = None
        self._items.clear()
        self._table.clear()
        self._listbox.body[:] = ()
        self._listbox._invalidate()
        self._marked.clear()

    def refresh(self):
        """Update list items"""
        raise NotImplementedError


    @property
    def columns(self):
        return self._table.columns

    @columns.setter
    def columns(self, columns):
        self._table.columns = columns
        # Fill new cells
        for widget in self._items.values():
            widget.update(widget.data)
        self._invalidate()

    @property
    def sort(self):
        """*Sorter object or `None` to keep list items unsorted"""
        return self._sort

    @sort.setter
    def sort(self, sort):
        if sort == 'RESET':
            self._sort = self._sort_orig
        else:
            self._sort = sort
        self._invalidate()

    @property
    def count(self):
        """Number of listed items"""
        # If this method was called before rendering, the contents of the
        # listbox widget are inaccurate and we have to use self._data_dict.  But
        # if we're called after rendering, self._data_dict is reset to None and
        # we have to count items in the listbox.
        if self._data_dict is not None:
            return len(self._data_dict)
        else:
            return len(self._listbox.body)

    DEFAULT_TITLE = 'No title'

    @property
    def title_name(self):
        """The base name of the title"""
        return str(self._title_name or self.DEFAULT_TITLE)

    @property
    def title_sort_order(self):
        """The sort order part of the title"""
        if self._sort is not None:
            sortstr = str(self._sort)
            if sortstr is not self._sort.DEFAULT_SORT:
                return '{%s}' % sortstr
        return ''

    @property
    def title(self):
        """Combined `title_name` and `title_sort_order`"""
        parts = [self.title_name]
        sort = self.title_sort_order
        if sort:
            parts.append(sort)
        return ' '.join(parts)


    @property
    def has_marked_column(self):
        return 'marked' in self._table.columns

    def mark(self, toggle=False, all=False):
        """Mark the currently focused item or all items"""
        self._set_mark(True, toggle=toggle, all=all)

    def unmark(self, toggle=False, all=False):
        """Unmark the currently focused item or all items"""
        self._set_mark(False, toggle=toggle, all=all)

    @property
    def marked(self):
        """Generator that yields ItemWidgetBase descendants"""
        secondary_filter = self.secondary_filter
        if secondary_filter is None:
            yield from self._marked
        else:
            for widget in self._marked:
                if secondary_filter.match(widget.data):
                    yield widget

    @property
    def marked_count(self):
        """Number of marked items"""
        return len(self._marked)

    def _set_mark(self, mark, toggle=False, all=False):
        if toggle and self.focused_widget is not None:
            mark = not self.focused_widget.is_marked

        for widget in self._select_items_for_marking(all):
            widget.is_marked = mark
            if mark:
                self._marked.add(widget)
            else:
                self._marked.discard(widget)
        # Marked items may all be invisible, but their number is displayed.
        # There's no need to arrange items, so we don't call self._invalidate().
        super()._invalidate()

    def _select_items_for_marking(self, all):
        if self.focused_widget is not None:
            if all:
                yield from self._listbox.body
            else:
                yield self.focused_widget

    def refresh_marks(self):
        """
        Redraw the "marked" column in all items widgets

        This shouldn't be needed unless the marked character was changed.
        """
        for widget in self._listbox.body:
            widget.is_marked = widget.is_marked


    @property
    def secondary_filter(self):
        """Another filter that can be changed during the lifetime of this list"""
        return None

    @secondary_filter.setter
    def secondary_filter(self, value):
        raise RuntimeError('%r does not have a secondary_filter implementation' % (self,))


    @property
    def items(self):
        """Yield non-hidden widgets from list"""
        for item in self._listbox.body:
            yield item

    def _items_slice(self, n, m=None, k=1):
        """Yield every k:th non-hidden widget from list starting at position n"""
        yield from self._listbox.body[n:m:k]

    @property
    def focused_widget(self):
        """Currently focused widget in list"""
        if self.focusable_items:
            return self._listbox.focus

    @property
    def focused_id(self):
        """ID of the currently focused list item or `None`"""
        focused_widget = self._listbox.focus
        if focused_widget is not None:
            return focused_widget.id

    @property
    def focus_position(self):
        """Focus position (first item is 0; `None` if list is empty)"""
        return self._listbox.focus_position

    @focus_position.setter
    def focus_position(self, focus_position):
        self._listbox.focus_position = min(focus_position, len(self._listbox.body) - 1)

    @property
    def search_filter(self):
        return self._search_filter

    @property
    def search_reverse(self):
        return self._search_reverse
