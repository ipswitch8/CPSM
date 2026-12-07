# -*- coding: utf-8 -*-
"""
cpsm.data.folders — pure folder operations on a :class:`CpsmDocument`.

No Qt, no I/O.  The Connections and Groups trees are independent: every
operation takes a ``kind`` (``"connections"`` or ``"groups"``) and only ever
touches that tree's explicit folder list and that kind's items.

A folder exists when it is listed explicitly (``connection_folders`` /
``group_folders``), is referenced by an item's ``folder``, or is an ancestor of
either (see ``all_connection_folders`` / ``all_group_folders``).  Mutations
here keep the explicit lists consistent and are all-or-nothing: every new path
is computed and validated first, and the document is only changed afterwards,
so a :class:`FolderError` always means "nothing changed".
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from cpsm.data.schema import (
    CpsmDocument,
    all_connection_folders,
    all_group_folders,
    normalize_folder_path,
)

__all__ = [
    "KIND_CONNECTIONS",
    "KIND_GROUPS",
    "FolderError",
    "create_folder",
    "delete_folder",
    "folder_exists",
    "folders_of",
    "is_same_or_descendant",
    "items_of",
    "join_folder",
    "move_folder",
    "move_items",
    "parent_of",
    "rename_folder",
    "validate_folder_name",
]

KIND_CONNECTIONS = "connections"
KIND_GROUPS = "groups"
_KINDS = (KIND_CONNECTIONS, KIND_GROUPS)


class FolderError(ValueError):
    """A folder operation was rejected; the document was left unchanged."""


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _check_kind(kind: str) -> None:
    if kind not in _KINDS:
        raise FolderError(f"unknown folder tree '{kind}'")


def validate_folder_name(name: str) -> str:
    """Validate a single folder *name* (one path segment) and return it stripped.

    Rejects everything ``normalize_folder_path`` rejects, plus ``/`` (a name
    is one segment, nesting is expressed by choosing a parent).
    """
    if not isinstance(name, str):
        raise FolderError("folder name must be a string")
    if "/" in name:
        raise FolderError("folder name must not contain '/'")
    try:
        return normalize_folder_path(name)
    except ValueError as exc:
        raise FolderError(str(exc)) from exc


def join_folder(parent: str | None, name: str) -> str:
    """``join_folder('Prod', 'Web')`` is ``'Prod/Web'``; a ``None`` parent is the root."""
    return name if parent is None else f"{parent}/{name}"


def parent_of(path: str) -> str | None:
    """Parent folder of *path*, or ``None`` when *path* is a top-level folder."""
    return path.rsplit("/", 1)[0] if "/" in path else None


def is_same_or_descendant(path: str, ancestor: str) -> bool:
    """True when *path* equals *ancestor* or lives anywhere beneath it."""
    return path == ancestor or path.startswith(ancestor + "/")


def _rebase(path: str, old: str, new: str) -> str:
    """Rewrite *path* (equal to or beneath *old*) so the *old* prefix becomes *new*."""
    return new + path[len(old) :]


# ---------------------------------------------------------------------------
# Document accessors
# ---------------------------------------------------------------------------


def folders_of(doc: CpsmDocument, kind: str) -> list[str]:
    """Every folder of the *kind* tree (explicit, referenced and ancestors)."""
    _check_kind(kind)
    return all_connection_folders(doc) if kind == KIND_CONNECTIONS else all_group_folders(doc)


def items_of(doc: CpsmDocument, kind: str) -> list[Any]:
    """The live item list of the *kind* tree (connections or groups)."""
    _check_kind(kind)
    return doc.connections if kind == KIND_CONNECTIONS else doc.groups


def folder_exists(doc: CpsmDocument, kind: str, path: str) -> bool:
    """True when *path* is a folder of the *kind* tree."""
    return path in folders_of(doc, kind)


def _explicit(doc: CpsmDocument, kind: str) -> list[str]:
    return doc.connection_folders if kind == KIND_CONNECTIONS else doc.group_folders


def _set_explicit(doc: CpsmDocument, kind: str, value: Iterable[str]) -> None:
    unique = list(dict.fromkeys(value))
    if kind == KIND_CONNECTIONS:
        doc.connection_folders = unique
    else:
        doc.group_folders = unique


def pin_folders(doc: CpsmDocument, kind: str) -> None:
    """Record every folder of the *kind* tree in its explicit list.

    A folder can exist only because an item sits in it (an implied folder).
    Call this before anything that removes an item or changes its folder --
    delete, editor save, move -- so that folder outlives the item leaving it.
    """
    _check_kind(kind)
    _set_explicit(doc, kind, folders_of(doc, kind))


def _apply_remap(
    doc: CpsmDocument, kind: str, mapping: Callable[[str], str | None], scope: str
) -> None:
    """Rewrite every folder and item folder equal to or under *scope*.

    *mapping* gives the new path; ``None`` means the root (an item moves to the
    root, a folder entry is dropped).  The explicit list is first widened to
    the full folder set so an ancestor that existed only because of a child
    does not vanish when that child moves away.
    """
    explicit: list[str] = []
    for f in folders_of(doc, kind):
        if is_same_or_descendant(f, scope):
            mapped = mapping(f)
            if mapped is not None:
                explicit.append(mapped)
        else:
            explicit.append(f)
    _set_explicit(doc, kind, explicit)
    for item in items_of(doc, kind):
        if item.folder is not None and is_same_or_descendant(item.folder, scope):
            item.folder = mapping(item.folder)


def _validated(paths: Iterable[str | None]) -> None:
    """Re-run the schema normalizer over computed paths (depth / length)."""
    for p in paths:
        if p is None:
            continue
        try:
            normalize_folder_path(p)
        except ValueError as exc:
            raise FolderError(str(exc)) from exc


def _affected(doc: CpsmDocument, kind: str, scope: str) -> list[str]:
    """Every existing folder equal to or beneath *scope* (incl. implied ones)."""
    return [f for f in folders_of(doc, kind) if is_same_or_descendant(f, scope)]


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def create_folder(doc: CpsmDocument, kind: str, parent: str | None, name: str) -> str:
    """Create folder *name* under *parent* (``None`` = root); return its path.

    Raises :class:`FolderError` for an invalid name, a missing parent, a
    duplicate, or exceeding the depth limit.
    """
    _check_kind(kind)
    clean = validate_folder_name(name)
    if parent is not None and not folder_exists(doc, kind, parent):
        raise FolderError(f"parent folder '{parent}' does not exist")
    path = join_folder(parent, clean)
    _validated([path])
    if folder_exists(doc, kind, path):
        raise FolderError(f"folder '{path}' already exists")
    _set_explicit(doc, kind, [*_explicit(doc, kind), path])
    return path


def rename_folder(doc: CpsmDocument, kind: str, path: str, new_name: str) -> str:
    """Rename the last segment of *path* to *new_name*; return the new path.

    The folder, every descendant folder and every item inside the tree are
    rewritten.  Renaming to the current name is a no-op.
    """
    _check_kind(kind)
    clean = validate_folder_name(new_name)
    if not folder_exists(doc, kind, path):
        raise FolderError(f"folder '{path}' does not exist")
    new_path = join_folder(parent_of(path), clean)
    if new_path == path:
        return path
    if folder_exists(doc, kind, new_path):
        raise FolderError(f"folder '{new_path}' already exists")
    _validated(_rebase(f, path, new_path) for f in _affected(doc, kind, path))
    _apply_remap(doc, kind, lambda f: _rebase(f, path, new_path), path)
    return new_path


def delete_folder(doc: CpsmDocument, kind: str, path: str) -> str | None:
    """Delete folder *path*, hoisting its contents to its parent; return the parent.

    Items directly inside move to the parent (or the root); subfolders are
    re-parented (``A/B/C`` becomes ``A/C`` when deleting ``A/B``).  If the
    parent already has a folder of the same name the two are merged.  No
    connection or group is ever removed.
    """
    _check_kind(kind)
    if not folder_exists(doc, kind, path):
        raise FolderError(f"folder '{path}' does not exist")
    parent = parent_of(path)
    prefix = path + "/"

    def hoist(f: str) -> str | None:
        if f == path:
            return parent
        rest = f[len(prefix) :]
        return join_folder(parent, rest)

    _validated(hoist(f) for f in _affected(doc, kind, path))
    _apply_remap(doc, kind, hoist, path)
    return parent


def move_items(
    doc: CpsmDocument, kind: str, item_ids: Iterable[str], dest: str | None
) -> list[str]:
    """Move the *kind* items named in *item_ids* into *dest* (``None`` = root).

    Ids that are not items of this tree are ignored (so a mixed selection
    only moves the matching type).  Returns the ids that actually changed
    folder, in the order given.  *dest* must be an existing folder.
    """
    _check_kind(kind)
    if dest is not None and not folder_exists(doc, kind, dest):
        raise FolderError(f"folder '{dest}' does not exist")
    wanted = list(dict.fromkeys(item_ids))
    by_id = {it.id: it for it in items_of(doc, kind)}
    changing = [i for i in wanted if i in by_id and by_id[i].folder != dest]
    if changing:
        # A folder that exists only because an item sits in it must outlive
        # that item leaving it, so pin the full set before moving anything.
        pin_folders(doc, kind)
    for item_id in changing:
        by_id[item_id].folder = dest
    return changing


def move_folder(doc: CpsmDocument, kind: str, path: str, dest_parent: str | None) -> str:
    """Move folder *path* (with everything in it) under *dest_parent*; return the new path.

    Rejected: moving into itself or a descendant, a name collision at the
    destination, a missing source/destination, or exceeding the depth limit.
    Moving to the folder's current parent is a no-op.
    """
    _check_kind(kind)
    if not folder_exists(doc, kind, path):
        raise FolderError(f"folder '{path}' does not exist")
    if dest_parent is not None:
        if is_same_or_descendant(dest_parent, path):
            raise FolderError("a folder cannot be moved into itself or one of its subfolders")
        if not folder_exists(doc, kind, dest_parent):
            raise FolderError(f"folder '{dest_parent}' does not exist")
    if dest_parent == parent_of(path):
        return path
    new_path = join_folder(dest_parent, path.rsplit("/", 1)[-1])
    if folder_exists(doc, kind, new_path):
        raise FolderError(f"folder '{new_path}' already exists")
    _validated(_rebase(f, path, new_path) for f in _affected(doc, kind, path))
    _apply_remap(doc, kind, lambda f: _rebase(f, path, new_path), path)
    return new_path
