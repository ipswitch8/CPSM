# -*- coding: utf-8 -*-
"""
cpsm.data.reimport — pure merge of a legacy import into an existing document.

Spec section: §4.4 (re-import shows a three-way merge).

``apply_reimport`` is Qt-free and never mutates its inputs.  It exists so
that importing a legacy ``.claude-projects.yaml`` into a config that already
has content can never discard that content.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from cpsm.data.load_errors import ReimportError, field_problems, safe_label
from cpsm.data.schema import Connection, CpsmDocument, Group

__all__ = [
    "LEGACY_OWNED_FIELDS",
    "Decision",
    "apply_reimport",
]

Decision = Literal["add", "update", "skip"]

# Fields the legacy importer (cpsm.data.importer.convert) actually produces
# from a ``.claude-projects.yaml`` entry.  ``id`` and ``launch_profile`` are
# produced too but are handled separately (identity / profile switch).
# ``identity_file_ref`` is deliberately NOT owned: the importer only emits a
# placeholder key reference, which would clobber the user's real key choice.
LEGACY_OWNED_FIELDS: tuple[str, ...] = (
    "name",
    "host",
    "user",
    "sudo_user",
    "project_folder",
    "claude_options",
)

_CONNECTION_ADAPTER: TypeAdapter[Connection] = TypeAdapter(Connection)


def _updated_connection(existing: Any, source: Any) -> Any:
    """Return *existing* with the legacy-owned fields taken from *source*.

    Same launch_profile: ``existing`` is copied and only the owned fields
    present on that model are overwritten.

    Different launch_profile: the result is re-validated through the
    discriminated union as the *source* profile.  It starts from the existing
    connection's data (so ``folder`` and every other CPSM-only field survives
    wherever the new profile still has that field), drops keys the new
    profile does not define, then overlays the owned fields and the new
    ``launch_profile``.  Fields the existing connection leaves unset take the
    new profile's defaults.  If the combination is not valid,
    ``ReimportError`` is raised and nothing is merged.
    """
    owned = {f: getattr(source, f) for f in LEGACY_OWNED_FIELDS if hasattr(source, f)}
    same_profile = existing.launch_profile == source.launch_profile
    data = existing.model_dump(warnings=False)
    if not same_profile:
        # A field left unset takes the new profile's default: a custom
        # connection's ``port`` is None, which claude-remote does not accept.
        allowed = set(type(source).model_fields)
        data = {k: v for k, v in data.items() if k in allowed and v is not None}
    data.update(owned)
    data["launch_profile"] = source.launch_profile

    # Re-validate so the validators run on the new values.
    problems = ""
    try:
        return _CONNECTION_ADAPTER.validate_python(data)
    except ValidationError as exc:
        problems = field_problems(exc)
    # Raised outside the except block, so that no traceback carries the values.
    name = safe_label(existing.id)
    what = (
        f"update connection '{name}'"
        if same_profile
        else f"change connection '{name}' from {existing.launch_profile} to {source.launch_profile}"
    )
    raise ReimportError(f"Cannot {what}: {problems}")


def apply_reimport(
    existing: CpsmDocument,
    source: CpsmDocument,
    decisions: dict[str, Decision],
) -> CpsmDocument:
    """Merge *source* (a converted legacy file) into *existing*.

    Returns a NEW document; neither input is mutated.

    Per-connection rules, keyed by connection id in *decisions* (a missing id
    is treated as ``"skip"``):

    * ``"add"`` — append the source connection when its id is absent from
      *existing*.  If the id already exists the existing connection is kept
      untouched (an add never clobbers).
    * ``"update"`` — for an id present in both, the result is the existing
      connection with the fields the legacy format owns
      (``LEGACY_OWNED_FIELDS``) taken from the source.  Everything the legacy
      format cannot express — ``folder``, ``auth_method``, ``identity_file_ref``,
      tags, env, reconnect settings, ... — is KEPT from the existing
      connection.  If the launch_profile differs, the connection is rebuilt
      as the source profile (see ``_updated_connection``); ``folder`` is
      kept in every case.  An update for an id absent from *existing* is
      treated as an add.
    * ``"skip"`` — the existing connection is unchanged (and a source-only
      connection is not added).

    Connections only in *existing* are always kept, in their original order;
    added connections are appended in source order.

    Everything else (settings, ssh_keys, screen_layouts, scenes,
    launch_templates, connection_folders, group_folders) comes from
    *existing* unchanged.  Groups: existing groups are never modified.  A
    source group whose id is absent from *existing* is added, with its
    members filtered to connections present in the result; a group left with
    no members is not added.  The one ssh key exception: a newly added
    connection that references a key id missing from *existing* gets the
    source's key of that id added (never overwriting), so it does not dangle.
    """
    existing_ids = {c.id for c in existing.connections}
    source_by_id = {c.id: c for c in source.connections}

    merged: list[Any] = []
    for conn in existing.connections:
        src = source_by_id.get(conn.id)
        if decisions.get(conn.id) == "update" and src is not None:
            merged.append(_updated_connection(conn, src))
        else:
            merged.append(conn.model_copy(deep=True))

    added: list[Any] = []
    for sconn in source.connections:
        if sconn.id in existing_ids:
            continue
        if decisions.get(sconn.id) in ("add", "update"):
            added.append(sconn.model_copy(deep=True))
    merged.extend(added)

    result_ids = {c.id for c in merged}
    group_ids = {g.id for g in existing.groups}
    groups: list[Group] = [g.model_copy(deep=True) for g in existing.groups]
    for sgroup in source.groups:
        if sgroup.id in group_ids:
            continue
        members = [m for m in sgroup.members if m in result_ids]
        if not members:
            continue
        groups.append(sgroup.model_copy(deep=True, update={"members": members}))

    key_ids = {k.id for k in existing.ssh_keys}
    source_keys = {k.id: k for k in source.ssh_keys}
    keys = [k.model_copy(deep=True) for k in existing.ssh_keys]
    for conn in added:
        ref = getattr(conn, "identity_file_ref", None)
        if ref and ref not in key_ids and ref in source_keys:
            keys.append(source_keys[ref].model_copy(deep=True))
            key_ids.add(ref)

    return existing.model_copy(
        deep=True,
        update={"connections": merged, "groups": groups, "ssh_keys": keys},
    )
