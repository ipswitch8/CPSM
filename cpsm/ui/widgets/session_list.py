# -*- coding: utf-8 -*-
"""
cpsm.ui.widgets.session_list — Sidebar session/connection tree widget.

Spec section: §3.1

Renders a QTreeWidget with four top-level categories:
  ▼ Connections  — one child per connection (with profile glyph)
  ▼ Groups       — one child per group
  ▼ Layouts      — one child per screen_layout
  ▼ Scenes       — one child per scene

This module owns the tree, its stable objectNames, and drag-and-drop.  The
double-click actions (a connection opens, a group or layout opens its editor)
and the context menus are wired by MainWindow.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QByteArray, QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QDrag, QDragEnterEvent, QDragMoveEvent, QDropEvent, QFont, QMouseEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLineEdit,
    QSizePolicy,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cpsm.data.folders import is_same_or_descendant
from cpsm.data.schema import CpsmDocument, all_connection_folders, all_group_folders
from cpsm.services.discovery_service import DiscoveredSession

__all__ = [
    "FOLDER_ID_PREFIX",
    "SessionListWidget",
    "folder_item_id",
    "parse_folder_item_id",
]

# Folder rows carry ``folder:<connections|groups>:<path>`` in UserRole.  The
# prefix cannot collide with a connection/group id (ids are slugs with no
# colon) nor with ``category_*``, ``_separator`` or ``discovered:<pid>``.
FOLDER_ID_PREFIX = "folder:"
_FOLDER_KINDS = ("connections", "groups")
_FOLDER_GLYPH = "📁"
_CAT_CONNECTIONS_ID = "category_cat_connections"
_SEPARATOR_ID = "_separator"
_DISCOVERED_PREFIX = "discovered:"


def folder_item_id(kind: str, path: str) -> str:
    """Return the UserRole id of a folder row (``kind`` is connections|groups)."""
    return f"{FOLDER_ID_PREFIX}{kind}:{path}"


def parse_folder_item_id(item_id: str) -> tuple[str, str] | None:
    """Parse ``folder:<kind>:<path>`` into ``(kind, path)``; ``None`` if not a folder id."""
    if not isinstance(item_id, str) or not item_id.startswith(FOLDER_ID_PREFIX):
        return None
    kind, sep, path = item_id[len(FOLDER_ID_PREFIX) :].partition(":")
    if not sep or kind not in _FOLDER_KINDS or not path:
        return None
    return kind, path


# ---------------------------------------------------------------------------
# Drag-source subclass (Round C)
# ---------------------------------------------------------------------------


_MIME_CONNECTION_ID = "application/x-cpsm-connection-id"
# In-sidebar-only payloads.  Groups and folders deliberately use their own
# formats so nothing but a connection can ever be dropped on the Screens
# canvas (which only accepts ``_MIME_CONNECTION_ID``).
_MIME_GROUP_ID = "application/x-cpsm-group-id"
_MIME_FOLDER = "application/x-cpsm-sidebar-folder"
_CAT_GROUPS_ID = "category_cat_groups"


def category_id_of_item(item: QTreeWidgetItem | None) -> str:
    """Return the UserRole id of the top-level category that owns *item*.

    Walks up ``parent()`` links to the top-level item, so it works at any
    folder depth.  A top-level item returns its own id.  Beware: a
    ``discovered:<pid>`` sub-row hangs under a Connection item and therefore
    reports ``category_cat_connections``; callers must reject it first.
    """
    if item is None:
        return ""
    top = item
    while True:
        up = top.parent()
        if up is None:
            break
        top = up
    return str(top.data(0, Qt.ItemDataRole.UserRole) or "")


def _children(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
    """Direct children of *item* in display order (None slots dropped)."""
    return [c for c in (item.child(i) for i in range(item.childCount())) if c is not None]


def is_folder_item(item: QTreeWidgetItem | None) -> bool:
    """True when *item* is a folder row (UserRole ``folder:<kind>:<path>``)."""
    if item is None:
        return False
    return parse_folder_item_id(str(item.data(0, Qt.ItemDataRole.UserRole) or "")) is not None


class _SidebarTreeWidget(QTreeWidget):
    """QTreeWidget subclass: drag source for the Screens canvas and for
    in-sidebar moves, and drop target for in-sidebar moves.

    * A Connection item drags out with ``MIME_CONNECTION_ID`` (the Screens
      canvas payload, unchanged).  The same drag can be dropped back on this
      tree to file the connection(s) into a folder.
    * A Group item drags with ``_MIME_GROUP_ID`` and a folder row with
      ``_MIME_FOLDER`` (both sidebar-only, never the canvas payload); those
      drags are started from the mouse handlers (``begin_sidebar_drag``).

    Drops never reparent items by themselves (no Qt ``InternalMove``): the
    handlers validate the target and emit ``items_move_requested`` /
    ``folder_move_requested``; the owner mutates the document and re-renders.
    Destination ``""`` means the top level of the tree.
    """

    # (kind, item ids, destination folder or "")
    items_move_requested: Signal = Signal(str, list, str)
    # (kind, folder path, destination parent folder or "")
    folder_move_requested: Signal = Signal(str, str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._press_item: QTreeWidgetItem | None = None
        self._press_pos = QPoint()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        item = self.itemAt(event.position().toPoint())
        # A connection with discovered sub-rows: double-click opens it, and
        # must not fold the sub-rows away as well (the arrow still does).
        keep_expansion = (
            item is not None
            and item.childCount() > 0
            and item.parent() is not None
            and not is_folder_item(item)
            and category_id_of_item(item) == _CAT_CONNECTIONS_ID
        )
        if not keep_expansion:
            super().mouseDoubleClickEvent(event)
            return
        self.setExpandsOnDoubleClick(False)
        try:
            super().mouseDoubleClickEvent(event)
        finally:
            self.setExpandsOnDoubleClick(True)

    # -- drag source ----------------------------------------------------

    def startDrag(self, supported_actions: Qt.DropAction) -> None:
        item = self.currentItem()
        if item is None:
            return
        item_id: str = item.data(0, Qt.ItemDataRole.UserRole) or ""
        # Folder rows (their own mouse-driven path), the orphan separator and
        # discovered sub-rows (which hang under a Connection item and would
        # otherwise look like one) never start a drag here.
        if (
            parse_folder_item_id(item_id) is not None
            or item_id == _SEPARATOR_ID
            or item_id.startswith(_DISCOVERED_PREFIX)
        ):
            return
        # Category roots own themselves, so they are excluded by the id test
        # below (their id is ``category_cat_connections``, not a conn id).
        if item.parent() is None or category_id_of_item(item) != _CAT_CONNECTIONS_ID:
            return
        conn_id = item_id
        if not conn_id:
            return

        mime = QMimeData()
        mime.setData(_MIME_CONNECTION_ID, QByteArray(conn_id.encode("utf-8")))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)

    def begin_sidebar_drag(self, item: QTreeWidgetItem) -> None:
        """Start an in-sidebar-only drag of a folder row or a group row.

        Neither ever carries the canvas payload.  Folder rows are not
        selectable and groups are not canvas sources, so these drags are
        started from the mouse handlers instead of ``startDrag``.
        """
        item_id = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
        folder = parse_folder_item_id(item_id)
        mime = QMimeData()
        if folder is not None:
            kind, path = folder
            mime.setData(_MIME_FOLDER, QByteArray(f"{kind}:{path}".encode()))
        elif _is_group_leaf(item):
            mime.setData(_MIME_GROUP_ID, QByteArray(item_id.encode("utf-8")))
        else:
            return
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._press_item = None
        if event.button() == Qt.MouseButton.LeftButton:
            item = self.itemAt(event.position().toPoint())
            if is_folder_item(item) or _is_group_leaf(item):
                self._press_item = item
                self._press_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pressed = self._press_item
        if (
            pressed is not None
            and event.buttons() & Qt.MouseButton.LeftButton
            and (event.position().toPoint() - self._press_pos).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            self._press_item = None
            self.begin_sidebar_drag(pressed)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._press_item = None
        super().mouseReleaseEvent(event)

    # -- drop target ----------------------------------------------------

    def _selected_leaf_ids(self, category_id: str, primary: str) -> list[str]:
        """The dragged ids: the whole selection when *primary* is part of it."""
        selected: list[str] = []
        for it in self.selectedItems():
            it_id = str(it.data(0, Qt.ItemDataRole.UserRole) or "")
            if (
                it_id
                and it.parent() is not None
                and not is_folder_item(it)
                and it_id != _SEPARATOR_ID
                and not it_id.startswith(_DISCOVERED_PREFIX)
                and category_id_of_item(it) == category_id
            ):
                selected.append(it_id)
        if primary in selected:
            return selected
        return [primary]

    def resolve_drop(self, mime: QMimeData, pos: QPoint) -> tuple[str, Any, str] | None:
        """Validate a drop of *mime* at viewport *pos*.

        Returns ``(kind, ids, dest)`` for a connection/group drop (``ids`` is a
        list) or ``(kind, folder_path, dest)`` for a folder drop (``dest`` is
        ``""`` for the top level); ``None`` when the drop is not allowed
        (wrong tree, discovered row, empty area, a folder into itself or one
        of its descendants).
        """
        target = self.itemAt(pos)
        if target is None:
            return None
        target_id = str(target.data(0, Qt.ItemDataRole.UserRole) or "")
        if target_id.startswith(_DISCOVERED_PREFIX):
            return None
        target_category = category_id_of_item(target)

        # Destination container: the category root, a folder, or - for a
        # leaf - the folder (or root) that holds it.
        container: QTreeWidgetItem = target
        up = container.parent()
        if not is_folder_item(container) and up is not None:
            container = up
        dest = ""
        folder = parse_folder_item_id(str(container.data(0, Qt.ItemDataRole.UserRole) or ""))
        if folder is not None:
            dest = folder[1]

        if mime.hasFormat(_MIME_FOLDER):
            raw = bytes(mime.data(_MIME_FOLDER).data()).decode("utf-8", "replace")
            kind, _, path = raw.partition(":")
            if kind not in ("connections", "groups") or not path:
                return None
            if target_category != _category_for_kind(kind):
                return None
            if dest and is_same_or_descendant(dest, path):
                return None
            return kind, path, dest

        for fmt, kind in ((_MIME_CONNECTION_ID, "connections"), (_MIME_GROUP_ID, "groups")):
            if mime.hasFormat(fmt):
                if target_category != _category_for_kind(kind):
                    return None
                primary = bytes(mime.data(fmt).data()).decode("utf-8", "replace")
                if not primary:
                    return None
                return kind, self._selected_leaf_ids(target_category, primary), dest
        return None

    @staticmethod
    def _has_sidebar_payload(mime: QMimeData) -> bool:
        return any(mime.hasFormat(f) for f in (_MIME_CONNECTION_ID, _MIME_GROUP_ID, _MIME_FOLDER))

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._has_sidebar_payload(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if self.resolve_drop(event.mimeData(), event.position().toPoint()) is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        resolved = self.resolve_drop(event.mimeData(), event.position().toPoint())
        if resolved is None:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        if event.mimeData().hasFormat(_MIME_FOLDER):
            kind, path, dest = resolved
            self.folder_move_requested.emit(kind, str(path), dest)
        else:
            kind, ids, dest = resolved
            self.items_move_requested.emit(kind, list(ids), dest)


def _is_group_leaf(item: QTreeWidgetItem | None) -> bool:
    """True for a Group row (a leaf of the Groups category, at any folder depth)."""
    if item is None or item.parent() is None or is_folder_item(item):
        return False
    item_id = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
    return (
        bool(item_id) and item_id != _SEPARATOR_ID and category_id_of_item(item) == _CAT_GROUPS_ID
    )


def _category_for_kind(kind: str) -> str:
    return _CAT_CONNECTIONS_ID if kind == "connections" else _CAT_GROUPS_ID


# ---------------------------------------------------------------------------
# Profile-glyph mapping (§3.1)
# ---------------------------------------------------------------------------

_PROFILE_GLYPHS: dict[str, str] = {
    "claude-remote": "🔗",
    "claude-local": "💻",
    "ssh-shell": "⌨",
    "local-shell": "$",
    "custom": "⚙",
}

# Glyphs for discovered (outside-CPSM) sessions in the Discovered category.
# Matches _PROFILE_GLYPHS where applicable so users see the same icon they
# already associate with a launch profile.
_DISCOVERED_GLYPHS: dict[str, str] = {
    "claude-local": "💻",
    "claude-remote": "🔗",
    "ssh-shell": "⌨",
    "unknown": "❓",
}


class SessionListWidget(QWidget):
    """Sidebar widget containing the connections/groups/layouts/scenes tree.

    Includes a search field (case-insensitive substring match against
    Connection names) and a sort-mode toggle. Default sort orders
    Connections by their primary group name, then by Connection name; the
    "A→Z only" toggle switches to a flat alphabetical sort with no group
    separator. Groups are always sorted alphabetically.

    The widget caches the most recently loaded document so the search and
    sort controls can re-render without the caller re-supplying it.

    Parameters
    ----------
    parent:
        Optional Qt parent widget.

    Signals
    -------
    tree_rebuilt:
        Emitted whenever the tree's items are re-rendered (load, search
        change, sort toggle). Consumers like MainWindow connect this to
        re-apply membership highlights and status dots, since the
        QTreeWidgetItem instances are recreated on each render.
    """

    # Emitted whenever the tree contents are rebuilt.
    tree_rebuilt: Signal = Signal()
    # Forwarded from the tree: (kind, ids, dest folder or "") / (kind, path, dest or "").
    items_move_requested: Signal = Signal(str, list, str)
    folder_move_requested: Signal = Signal(str, str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.setObjectName("widget_session_list")
        self.setAccessibleName("Session List Widget")
        self.setAccessibleDescription(
            "Sidebar widget for navigating connections, groups, layouts, and scenes"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        # Search + sort toolbar
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(4, 4, 4, 0)
        toolbar.setSpacing(4)

        self._search = QLineEdit(self)
        self._search.setObjectName("sidebar_search")
        self._search.setAccessibleName("Sidebar Search")
        self._search.setAccessibleDescription(
            "Filter connections by name (case-insensitive); also filters groups "
            "to those containing at least one matching connection"
        )
        self._search.setPlaceholderText("Search…")
        self._search.setClearButtonEnabled(True)
        # The clear button Qt auto-creates is a QToolButton without an
        # objectName, which trips the project-wide objectName lint.  Tag it
        # so the lint passes.
        for btn in self._search.findChildren(QToolButton):
            if not btn.objectName():
                btn.setObjectName("sidebar_search_clear")
        self._search.textChanged.connect(self._render)

        self._alpha_only = QCheckBox("A→Z", self)
        self._alpha_only.setObjectName("sidebar_sort_alpha")
        self._alpha_only.setAccessibleName("Sidebar Alphabetical Sort")
        self._alpha_only.setToolTip(
            "Sort connections purely by name.\n"
            "When unchecked (default), sort by group, then by name."
        )
        self._alpha_only.stateChanged.connect(self._render)

        toolbar.addWidget(self._search, 1)
        toolbar.addWidget(self._alpha_only)
        layout.addLayout(toolbar)

        tree = _SidebarTreeWidget(self)
        tree.setObjectName("sidebar_tree")
        tree.setAccessibleName("Sidebar Tree")
        tree.setAccessibleDescription("Tree showing connections, groups, layouts, and scenes")
        tree.setColumnCount(1)
        tree.setHeaderHidden(True)
        tree.setUniformRowHeights(True)
        tree.setAlternatingRowColors(False)
        tree.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
        tree.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        tree.setDragEnabled(True)
        # Drops are handled by _SidebarTreeWidget itself (validated, then
        # forwarded as signals) - never by Qt's InternalMove, which would
        # reparent rows behind the document's back.
        tree.setAcceptDrops(True)
        tree.setDropIndicatorShown(True)
        tree.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)
        tree.setDefaultDropAction(Qt.DropAction.MoveAction)
        # Multi-select: Ctrl-click adds/removes individual items, Shift-click
        # extends a range. Enables the "launch selection as temp group" flow.
        tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        layout.addWidget(tree)

        self._tree = tree
        tree.items_move_requested.connect(self.items_move_requested)
        tree.folder_move_requested.connect(self.folder_move_requested)

        # Top-level category items. Round C: Layouts and Scenes were removed
        # from the visible sidebar — Layouts are now an implementation detail
        # of Groups (one auto-managed layout per group), Scenes is unused.
        # The hidden categories are still constructed so existing code that
        # iterates `_cat_layouts` / `_cat_scenes` keeps working.
        self._cat_connections = self._make_category("Connections", "cat_connections")
        self._cat_groups = self._make_category("Groups", "cat_groups")
        self._cat_layouts = self._make_category("Layouts", "cat_layouts")
        self._cat_scenes = self._make_category("Scenes", "cat_scenes")
        # Discovered (unmatched): outside-CPSM sessions that did NOT match
        # any existing Connection. Matched sessions render as italic
        # sub-rows under their parent Connection — see _render() — so the
        # relationship is structural rather than hinted-at.
        self._cat_discovered = self._make_category("Discovered (unmatched)", "cat_discovered")

        tree.addTopLevelItem(self._cat_connections)
        tree.addTopLevelItem(self._cat_groups)
        tree.addTopLevelItem(self._cat_discovered)
        self._cat_discovered.setHidden(True)
        # Layouts/Scenes categories are constructed but not added to the tree.

        self._cat_connections.setExpanded(True)
        self._cat_groups.setExpanded(True)
        self._cat_discovered.setExpanded(True)

        # Cached state so search/sort changes can re-render without the
        # caller re-supplying the document.
        self._last_doc: CpsmDocument | None = None
        self._last_temp_ids: set[str] = set()
        # Discovered sessions are kept in their own list so document
        # reloads (which call load_document) don't clobber the discovered
        # listing.  MainWindow drives this via set_discovered_sessions().
        self._discovered: list[DiscoveredSession] = []
        # Folder expansion state keyed by (kind, path) where kind is
        # "connections" | "groups".  Missing key == never seen == expanded.
        # Only real user toggles are recorded (see _on_item_expanded).
        self._folder_expanded: dict[tuple[str, str], bool] = {}
        self._rebuilding = False
        tree.itemExpanded.connect(self._on_item_expanded)
        tree.itemCollapsed.connect(self._on_item_collapsed)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _make_category(label: str, object_suffix: str) -> QTreeWidgetItem:
        """Return an un-checkable top-level category item."""
        item = QTreeWidgetItem([f"▼ {label}"])
        # QTreeWidgetItem does not support setObjectName directly;
        # we store it as UserRole data so lint tests can verify via the tree.
        item.setData(0, Qt.ItemDataRole.UserRole, f"category_{object_suffix}")
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        return item

    @staticmethod
    def _make_child(text: str, item_id: str) -> QTreeWidgetItem:
        """Return a child item with *item_id* stored as UserRole data."""
        child = QTreeWidgetItem([text])
        child.setData(0, Qt.ItemDataRole.UserRole, item_id)
        child.setFlags(
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        )
        return child

    @staticmethod
    def _make_separator(label: str) -> QTreeWidgetItem:
        """Return a non-selectable, non-draggable separator row used to
        split the Connections category into in-group / orphan sections."""
        item = QTreeWidgetItem([f"── {label} ──"])
        # Tag so click handlers can ignore it explicitly. Using NoItemFlags
        # disables selection/drag/clicks while leaving the row visible.
        item.setData(0, Qt.ItemDataRole.UserRole, "_separator")
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        return item

    @staticmethod
    def _name_key(name_or_id: str) -> str:
        return (name_or_id or "").casefold()

    # ------------------------------------------------------------------
    # Tree helpers (folder-aware; never assume item.parent() is the category)
    # ------------------------------------------------------------------

    @staticmethod
    def is_folder_item(item: QTreeWidgetItem | None) -> bool:
        """True when *item* is a folder row (``folder:<kind>:<path>``)."""
        return is_folder_item(item)

    @staticmethod
    def category_of_item(item: QTreeWidgetItem | None) -> str:
        """Id of the top-level category owning *item* (``""`` for ``None``).

        Walks up parents, so it is correct at any folder depth.  A top-level
        category item returns its own id.  A ``discovered:<pid>`` sub-row
        reports its Connection's category; check for it before trusting the
        result.
        """
        return category_id_of_item(item)

    @staticmethod
    def folder_of_item(item: QTreeWidgetItem | None) -> tuple[str, str] | None:
        """``(kind, path)`` for a folder row, else ``None``."""
        if item is None:
            return None
        return parse_folder_item_id(str(item.data(0, Qt.ItemDataRole.UserRole) or ""))

    def category_item(self, category_id: str) -> QTreeWidgetItem | None:
        """Top-level item whose UserRole id is *category_id* (incl. hidden ones)."""
        for cat in (
            self._cat_connections,
            self._cat_groups,
            self._cat_layouts,
            self._cat_scenes,
            self._cat_discovered,
        ):
            if cat.data(0, Qt.ItemDataRole.UserRole) == category_id:
                return cat
        return None

    def iter_leaf_items(self, category_id: str) -> list[QTreeWidgetItem]:
        """All leaf items of a category, descending through folders (pre-order).

        Returns connection / group / layout / scene rows only.  Folder rows,
        the ``_separator`` row and ``discovered:<pid>`` rows (including the
        sub-rows hanging under connection items) are excluded.  A snapshot
        list, so callers may mutate the tree while iterating.
        """
        cat = self.category_item(category_id)
        if cat is None:
            return []
        out: list[QTreeWidgetItem] = []
        stack: list[QTreeWidgetItem] = _children(cat)[::-1]
        while stack:
            item = stack.pop()
            item_id = str(item.data(0, Qt.ItemDataRole.UserRole) or "")
            if parse_folder_item_id(item_id) is not None:
                stack.extend(_children(item)[::-1])
                continue
            if item_id == _SEPARATOR_ID or item_id.startswith(_DISCOVERED_PREFIX):
                continue
            out.append(item)
        return out

    def find_leaf_item(self, category_id: str, item_id: str) -> QTreeWidgetItem | None:
        """The leaf item with *item_id* in *category_id*, at any depth."""
        for item in self.iter_leaf_items(category_id):
            if item.data(0, Qt.ItemDataRole.UserRole) == item_id:
                return item
        return None

    def reveal_item(self, item: QTreeWidgetItem) -> None:
        """Expand every ancestor of *item* so it is visible in the tree."""
        up = item.parent()
        while up is not None:
            if not up.isExpanded():
                up.setExpanded(True)
            up = up.parent()

    # ------------------------------------------------------------------
    # Folder expansion state
    # ------------------------------------------------------------------

    def is_folder_expanded(self, kind: str, path: str) -> bool:
        """Saved expansion state of a folder (default: expanded)."""
        return self._folder_expanded.get((kind, path), True)

    def _record_expansion(self, item: QTreeWidgetItem, expanded: bool) -> None:
        # Ignore our own rebuild, and ignore anything while a search is
        # active: search force-expands matches and must not clobber the
        # user's saved state.
        if self._rebuilding or self._search.text().strip():
            return
        folder = self.folder_of_item(item)
        if folder is not None:
            self._folder_expanded[folder] = expanded

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        self._record_expansion(item, True)

    def _on_item_collapsed(self, item: QTreeWidgetItem) -> None:
        self._record_expansion(item, False)

    def set_folder_expanded(self, kind: str, path: str, expanded: bool) -> None:
        """Record (and apply to the live row) the expansion state of a folder."""
        self._folder_expanded[(kind, path)] = expanded
        for item in self._iter_folder_items(kind):
            if self.folder_of_item(item) == (kind, path):
                item.setExpanded(expanded)

    def reveal_folder(self, kind: str, path: str, *, include_self: bool = True) -> None:
        """Expand all ancestors of *path* (and *path* itself unless
        ``include_self=False``) plus its category, so the folder is visible.

        The state is recorded, so it also holds across the next re-render.
        """
        parts = path.split("/")
        for i in range(len(parts) if include_self else len(parts) - 1):
            self.set_folder_expanded(kind, "/".join(parts[: i + 1]), True)
        cat = self._cat_connections if kind == "connections" else self._cat_groups
        cat.setExpanded(True)

    def remap_folder_expansion(self, kind: str, mapping: Callable[[str], str | None]) -> None:
        """Carry saved expansion state across a rename / move / delete.

        *mapping* gives a folder's new path (``None`` drops its state).
        """
        remapped: dict[tuple[str, str], bool] = {}
        for (k, p), value in self._folder_expanded.items():
            if k != kind:
                remapped[(k, p)] = value
                continue
            new = mapping(p)
            if new is not None:
                remapped[(k, new)] = value
        self._folder_expanded = remapped

    def _iter_folder_items(self, kind: str) -> list[QTreeWidgetItem]:
        cat = self._cat_connections if kind == "connections" else self._cat_groups
        out: list[QTreeWidgetItem] = []
        stack = _children(cat)
        while stack:
            item = stack.pop()
            if self.folder_of_item(item) is not None:
                out.append(item)
                stack.extend(_children(item))
        return out

    @staticmethod
    def _make_folder(kind: str, path: str) -> QTreeWidgetItem:
        """Folder row: enabled only (not selectable, not draggable)."""
        name = path.rsplit("/", 1)[-1]
        item = QTreeWidgetItem([f"{_FOLDER_GLYPH} {name}"])
        item.setData(0, Qt.ItemDataRole.UserRole, folder_item_id(kind, path))
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setToolTip(0, path)
        return item

    def _build_folder_tree(
        self,
        cat_item: QTreeWidgetItem,
        kind: str,
        folders: list[str],
        items_by_folder: dict[str | None, list[Any]],
        fill_items: Callable[[QTreeWidgetItem, list[Any]], None],
        searching: bool,
    ) -> None:
        """Populate *cat_item* with nested folder rows, folders before items.

        *folders* is the full folder set already filtered for the search.
        *fill_items* adds one folder level's items (applying sort modes).
        """
        children: dict[str | None, list[str]] = {}
        for f in folders:
            parent = f.rsplit("/", 1)[0] if "/" in f else None
            children.setdefault(parent, []).append(f)

        def build(parent_item: QTreeWidgetItem, parent_path: str | None) -> None:
            subs = sorted(
                children.get(parent_path, []),
                key=lambda f: (self._name_key(f.rsplit("/", 1)[-1]), f),
            )
            for path in subs:
                folder_item = self._make_folder(kind, path)
                parent_item.addChild(folder_item)
                build(folder_item, path)
                folder_item.setExpanded(True if searching else self.is_folder_expanded(kind, path))
            fill_items(parent_item, items_by_folder.get(parent_path, []))

        build(cat_item, None)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load_document(
        self,
        doc: CpsmDocument,
        temp_group_ids: set[str] | None = None,
    ) -> None:
        """Populate the tree from *doc*.

        Parameters
        ----------
        doc:
            The ``CpsmDocument`` to render.
        temp_group_ids:
            IDs of groups currently held in memory only (created via
            "Launch selected as temporary group" and not yet pinned).
            These render with a 📌 prefix and italic font so the user
            can tell they will not be saved on the next ``_save_document``.
        """
        self._last_doc = doc
        self._last_temp_ids = set(temp_group_ids or ())
        self._render()

    def _render(self) -> None:
        """Rebuild the tree from cached state honoring the current search
        text and sort-mode toggle. Emits ``tree_rebuilt`` when done.

        Safe to call before a document has been loaded — in that case
        only the Discovered (unmatched) section is rendered (matched
        sessions can't be nested without a document to look up their
        parent Connection in).
        """
        # Split discovered sessions into matched (rendered as sub-rows under
        # their parent Connection) and unmatched (rendered in the dedicated
        # category at the bottom of the tree).
        matched_by_conn: dict[str, list[DiscoveredSession]] = {}
        unmatched: list[DiscoveredSession] = []
        for s in self._discovered:
            cid = s.suggested_connection_id
            if cid:
                matched_by_conn.setdefault(cid, []).append(s)
            else:
                unmatched.append(s)

        if self._last_doc is None:
            # Pre-document path: only the unmatched section is renderable.
            # Matched sessions stay buffered in self._discovered until a
            # document arrives via load_document().
            self._render_unmatched(unmatched + [s for ss in matched_by_conn.values() for s in ss])
            self._tree.update()
            self.tree_rebuilt.emit()
            return
        doc = self._last_doc
        temp_ids = self._last_temp_ids
        query = self._search.text().strip().casefold()
        alpha_only = self._alpha_only.isChecked()

        # Map each connection to its primary (alphabetically first) group
        # name. Connections in no group → None.
        sorted_groups_for_conn: dict[str, list[str]] = {}
        for grp in doc.groups:
            gname = (grp.name or grp.id) or ""
            for cid in grp.members:
                sorted_groups_for_conn.setdefault(cid, []).append(gname)

        def primary_group_name(conn_id: str) -> str | None:
            names = sorted_groups_for_conn.get(conn_id)
            if not names:
                return None
            return sorted(names, key=self._name_key)[0]

        def conn_matches(conn: Any) -> bool:
            if not query:
                return True
            display = (conn.name or conn.id) or ""
            return query in display.casefold()

        matching_conns = [c for c in doc.connections if conn_matches(c)]
        matching_ids = {c.id for c in matching_conns}

        searching = bool(query)
        self._rebuilding = True
        try:
            self._rebuild_connections(
                doc, matching_conns, matched_by_conn, primary_group_name, alpha_only, searching
            )
            self._rebuild_groups(doc, temp_ids, matching_ids, searching)
        finally:
            self._rebuilding = False

        # Layouts (hidden category, kept for back-compat)
        self._cat_layouts.takeChildren()
        for screen_layout in doc.screen_layouts:
            child = self._make_child(screen_layout.name, screen_layout.id)
            self._cat_layouts.addChild(child)

        # Scenes (hidden category)
        self._cat_scenes.takeChildren()
        for scene in doc.scenes:
            child = self._make_child(scene.id, scene.id)
            self._cat_scenes.addChild(child)

        # ── Discovered (unmatched) section ──────────────────────────────
        self._render_unmatched(unmatched)

        self._tree.update()
        self.tree_rebuilt.emit()

    @staticmethod
    def _folders_for_search(
        all_folders: list[str], items_by_folder: dict[str | None, list[Any]], searching: bool
    ) -> list[str]:
        """Without a search every folder shows (empty ones too); with one, only
        folders holding a shown item plus their ancestors."""
        if not searching:
            return list(all_folders)
        keep: set[str] = set()
        for f, items in items_by_folder.items():
            if f is None or not items:
                continue
            parts = f.split("/")
            keep.update("/".join(parts[: i + 1]) for i in range(len(parts)))
        return [f for f in all_folders if f in keep]

    def _rebuild_connections(
        self,
        doc: CpsmDocument,
        matching_conns: list[Any],
        matched_by_conn: dict[str, list[DiscoveredSession]],
        primary_group_name: Callable[[str], str | None],
        alpha_only: bool,
        searching: bool,
    ) -> None:
        """Rebuild the Connections category (folders, then items per level)."""
        cat = self._cat_connections
        cat.takeChildren()

        def add_conn(parent_item: QTreeWidgetItem, conn: Any) -> None:
            child = self._make_conn_child(conn)
            parent_item.addChild(child)
            for sess in matched_by_conn.get(conn.id, ()):
                child.addChild(self._make_subrow(sess))
            if matched_by_conn.get(conn.id):
                child.setExpanded(True)

        def fill(parent_item: QTreeWidgetItem, conns: list[Any]) -> None:
            if alpha_only:
                for conn in sorted(conns, key=lambda c: self._name_key(c.name or c.id)):
                    add_conn(parent_item, conn)
                return
            in_group = [c for c in conns if primary_group_name(c.id) is not None]
            orphans = [c for c in conns if primary_group_name(c.id) is None]
            in_group.sort(
                key=lambda c: (
                    self._name_key(primary_group_name(c.id) or ""),
                    self._name_key(c.name or c.id),
                )
            )
            orphans.sort(key=lambda c: self._name_key(c.name or c.id))
            for conn in in_group:
                add_conn(parent_item, conn)
            if orphans and in_group:
                parent_item.addChild(self._make_separator("Not in any group"))
            for conn in orphans:
                add_conn(parent_item, conn)

        by_folder: dict[str | None, list[Any]] = {}
        for c in matching_conns:
            by_folder.setdefault(getattr(c, "folder", None), []).append(c)
        folders = self._folders_for_search(all_connection_folders(doc), by_folder, searching)
        self._build_folder_tree(cat, "connections", folders, by_folder, fill, searching)

    def _rebuild_groups(
        self,
        doc: CpsmDocument,
        temp_ids: set[str],
        matching_ids: set[str],
        searching: bool,
    ) -> None:
        """Rebuild the Groups category (always alphabetical per level).

        With a search active, groups holding no matching connection are
        hidden so the user sees which groups host the hits.
        """
        cat = self._cat_groups
        cat.takeChildren()

        def group_visible(grp: Any) -> bool:
            if not searching:
                return True
            return any(cid in matching_ids for cid in grp.members)

        def fill(parent_item: QTreeWidgetItem, groups: list[Any]) -> None:
            for grp in sorted(groups, key=lambda g: self._name_key(g.name or g.id)):
                is_temp = grp.id in temp_ids
                label = f"📌 {grp.name}" if is_temp else (grp.name or grp.id)
                child = self._make_child(label, grp.id)
                if is_temp:
                    font = QFont()
                    font.setItalic(True)
                    child.setFont(0, font)
                parent_item.addChild(child)

        by_folder: dict[str | None, list[Any]] = {}
        for g in doc.groups:
            if group_visible(g):
                by_folder.setdefault(getattr(g, "folder", None), []).append(g)
        folders = self._folders_for_search(all_group_folders(doc), by_folder, searching)
        self._build_folder_tree(cat, "groups", folders, by_folder, fill, searching)

    def _render_unmatched(self, unmatched: list[DiscoveredSession]) -> None:
        """Populate the Discovered (unmatched) category. Hidden when empty."""
        self._cat_discovered.takeChildren()
        if not unmatched:
            self._cat_discovered.setHidden(True)
            return
        self._cat_discovered.setHidden(False)
        for s in unmatched:
            glyph = _DISCOVERED_GLYPHS.get(s.kind, "❓")
            label = self._format_discovered_label(s)
            child = self._make_child(f"{glyph} {label}", f"discovered:{s.pid}")
            font = QFont()
            font.setItalic(True)
            child.setFont(0, font)
            child.setToolTip(0, self._format_discovered_tooltip(s))
            self._cat_discovered.addChild(child)

    def _make_subrow(self, s: DiscoveredSession) -> QTreeWidgetItem:
        """Build a sub-row item for a matched discovered session, intended
        as a child of its Connection's tree item.

        Sub-rows use a compact label since the parent Connection already
        names what they belong to.
        """
        child = self._make_child(self._format_subrow_label(s), f"discovered:{s.pid}")
        font = QFont()
        font.setItalic(True)
        child.setFont(0, font)
        child.setToolTip(0, self._format_discovered_tooltip(s))
        # Sub-rows are not draggable as Connections — make sure the
        # ItemIsDragEnabled flag we inherited from _make_child is cleared.
        flags = child.flags() & ~Qt.ItemFlag.ItemIsDragEnabled
        child.setFlags(flags)
        return child

    @staticmethod
    def _format_subrow_label(s: DiscoveredSession) -> str:
        """Compact label for a discovered sub-row under its Connection."""
        if s.kind == "claude-local":
            return f"↳ outside · claude in {_short_path(s.cwd)}  [PID {s.pid}]"
        if s.kind in ("claude-remote", "ssh-shell"):
            who = f"{s.user}@{s.host}" if s.user else s.host
            kind_label = "ssh+claude" if s.kind == "claude-remote" else "ssh"
            return f"↳ outside · {kind_label} {who}  [PID {s.pid}]"
        return f"↳ outside  [PID {s.pid}]"

    def _make_conn_child(self, conn: Any) -> QTreeWidgetItem:
        glyph = _PROFILE_GLYPHS.get(conn.launch_profile, "?")
        display = conn.name or conn.id
        return self._make_child(f"{glyph} {display}", conn.id)

    # ------------------------------------------------------------------
    # Discovered (outside-CPSM) sessions
    # ------------------------------------------------------------------

    def set_discovered_sessions(
        self,
        sessions: list[DiscoveredSession],
    ) -> None:
        """Update the Discovered display from *sessions*.

        Matched sessions render as italic sub-rows under their parent
        Connection in the Connections category; unmatched sessions go to
        the Discovered (unmatched) category at the bottom of the tree.
        Both are tagged ``"discovered:<pid>"`` in UserRole so click
        handlers route uniformly via :meth:`get_discovered_session`.
        """
        self._discovered = list(sessions)
        self._render()

    def get_discovered_session(self, pid: int) -> DiscoveredSession | None:
        """Look up a previously-set DiscoveredSession by its pid."""
        for s in self._discovered:
            if s.pid == pid:
                return s
        return None

    @staticmethod
    def _format_discovered_label(s: DiscoveredSession) -> str:
        """Produce the visible row text for an unmatched discovered session.

        Matched sessions render as compact sub-rows under their Connection
        (see :meth:`_format_subrow_label`); this format is used only for
        the unmatched category, where there is no parent context.
        """
        if s.kind == "claude-local":
            return f"claude in {_short_path(s.cwd)}  [PID {s.pid}]"
        if s.kind in ("claude-remote", "ssh-shell"):
            who = f"{s.user}@{s.host}" if s.user else s.host
            kind_label = "ssh+claude" if s.kind == "claude-remote" else "ssh"
            return f"{kind_label} {who}  [PID {s.pid}]"
        return f"{s.cmdline[:60]}  [PID {s.pid}]"

    @staticmethod
    def _format_discovered_tooltip(s: DiscoveredSession) -> str:
        lines = [
            f"PID: {s.pid}",
            f"Kind: {s.kind}",
        ]
        # For SSH-based sessions the local cwd is just where the user
        # happened to be when running ssh — it's NOT the remote cwd that
        # would match a Connection's project_folder. Surface remote_cwd
        # (populated by the correlation probe) prominently when known.
        remote_cwd = getattr(s, "remote_cwd", "") or ""
        if remote_cwd:
            lines.append(f"Remote cwd: {remote_cwd}")
        if s.cwd:
            lines.append(
                f"Local cwd (ssh client): {s.cwd}"
                if s.kind in ("claude-remote", "ssh-shell")
                else f"Working dir: {s.cwd}"
            )
        if s.host:
            lines.append(f"Host: {s.host}")
        if s.user:
            lines.append(f"User: {s.user}")
        if s.tty:
            lines.append(f"TTY: {s.tty}")
        if s.cmdline:
            lines.append(f"Command: {s.cmdline}")
        if s.suggested_connection_id:
            lines.append(f"Suggested adopt-as: {s.suggested_connection_id}")
        return "\n".join(lines)

    @property
    def tree(self) -> QTreeWidget:
        """The underlying QTreeWidget (for testing and external access)."""
        return self._tree


def _short_path(path: str) -> str:
    """Replace ``$HOME`` prefix with ``~`` for compact display."""
    if not path:
        return ""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home) :]
    return path
