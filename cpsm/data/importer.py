# -*- coding: utf-8 -*-
"""
Legacy `.claude-projects.yaml` → `.cpsm.yaml` converter.

Spec sections: §4.2, §4.3

This module is pure conversion logic.  It accepts a parsed legacy dict
(from ``ruamel.yaml`` or ``yaml.safe_load``) and returns a ``(CpsmDocument,
ImportPreview)`` pair.  It **never** opens any file for write.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

from cpsm.data.load_errors import LegacyFormatError, ignore_yaml_warnings, safe_label
from cpsm.data.schema import (
    ClaudeRemoteConnection,
    CpsmDocument,
    Group,
    Settings,
    SshKey,
)

# ---------------------------------------------------------------------------
# Public data structures (transient UI artefacts — plain dataclasses)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportTransform:
    """A single recorded transformation from the import run.

    ``kind`` values:
    - ``"added"``       — new connection or group synthesised from legacy entry.
    - ``"renamed"``     — connection id suffixed due to slug collision.
    - ``"skipped"``     — legacy entry could not be mapped (unknown/invalid field).
    - ``"warning"``     — legacy entry had a field the new schema cannot represent.
    - ``"synthesized"`` — placeholder resource created (e.g. the default SSH key).
    """

    kind: Literal["added", "renamed", "skipped", "warning", "synthesized"]
    target_path: str  # e.g. "connections[web01]" or "settings.default_claude_options"
    detail: str


@dataclass(frozen=True)
class ImportPreview:
    """Result of an import run.

    ``document`` is the fully-validated ``CpsmDocument`` ready to be saved.
    ``transforms`` is the ordered list of every change made during conversion.
    ``source_path`` is the path of the legacy file that was read.
    """

    source_path: Path
    transforms: list[ImportTransform]
    document: CpsmDocument


# ---------------------------------------------------------------------------
# Placeholder SSH key constants
# ---------------------------------------------------------------------------

_PLACEHOLDER_KEY_ID = "imported-default"
_PLACEHOLDER_KEY_NAME = "Imported default key"
_PLACEHOLDER_KEY_PRIVATE = "~/.ssh/id_ed25519"
_PLACEHOLDER_KEY_PUBLIC = "~/.ssh/id_ed25519.pub"

# ---------------------------------------------------------------------------
# Slug helpers
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_NON_SLUG_CHAR_RE = re.compile(r"[^a-z0-9-]+")


_TOO_FEW = "the name needs at least two letters or digits"
_NO_ID = f"cannot derive id slug: {_TOO_FEW}"


def _slugify(name: str) -> str:
    """Convert *name* to a valid CPSM id slug.

    Rules (§2.5 + spec notes in the importer task):
    - Lowercase.
    - Replace runs of non-``[a-z0-9-]`` characters with ``-``.
    - Strip leading/trailing dashes.
    - Must match ``^[a-z0-9][a-z0-9-]{1,62}$``.

    Raises ``ValueError`` if the result is empty after stripping.
    """
    lowered = name.lower()
    slugged = _NON_SLUG_CHAR_RE.sub("-", lowered)
    stripped = slugged.strip("-")
    if not stripped:
        raise ValueError(
            f"Cannot derive a valid slug from name '{name}': result is empty after stripping."
        )
    # Enforce maximum length (spec allows up to 63 chars: [a-z0-9] + {1,62})
    truncated = stripped[:63]
    # Re-strip in case truncation lands on a dash
    truncated = truncated.strip("-")
    if not truncated:
        raise ValueError(
            f"Cannot derive a valid slug from name '{name}': truncated result is empty."
        )
    if not _SLUG_RE.match(truncated):
        raise ValueError(
            f"Derived slug '{truncated}' from name '{name}' does not match "
            r"^[a-z0-9][a-z0-9-]{1,62}$"
        )
    return truncated


def _unique_slug(base: str, seen: set[str]) -> tuple[str, bool]:
    """Return *(slug, collided)*.

    If *base* is already in *seen* the slug is suffixed with ``-2``, ``-3``, …
    until a free slot is found.  ``collided`` is ``True`` when a suffix was
    applied.
    """
    if base not in seen:
        return base, False
    counter = 2
    while True:
        suffix = f"-{counter}"
        candidate = base[: 63 - len(suffix)].rstrip("-") + suffix
        if candidate not in seen:
            return candidate, True
        counter += 1


# ---------------------------------------------------------------------------
# Group slug helper (preserve display name but slug the id)
# ---------------------------------------------------------------------------


def _group_slug(group_name: str) -> str:
    """Derive a stable group id slug from the display name."""
    return _slugify(group_name)


# ---------------------------------------------------------------------------
# Core conversion
# ---------------------------------------------------------------------------


_TEXT_FIELDS = ("host", "ssh_user", "sudo_user", "project_folder", "claude_options")


def _text_problem(value: Any) -> str | None:
    """Why *value* cannot be a text field of the config; ``None`` if it can."""
    if value is None:
        return None
    if not isinstance(value, str):
        return "is not text"
    # A lone surrogate is written as an escape that then fails to load.
    if any("\ud800" <= ch <= "\udfff" for ch in value):
        return "is not valid Unicode"
    return None


def _as_text(value: Any) -> Any:
    """A YAML number, boolean or date used as a name, as the text it stands for.

    Anything else is returned as it is.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, date)):
        try:
            return str(value)
        except ValueError:  # an integer too long to print: not usable text
            return value
    return value


def convert(
    legacy: dict[str, Any],
    source_path: Path,
) -> ImportPreview:
    """Convert a parsed legacy dict to a ``CpsmDocument`` + ``ImportPreview``.

    Parameters
    ----------
    legacy:
        A plain Python dict as returned by ``ruamel.yaml.YAML().load(...)``
        (after stripping ruamel comment wrappers, or from ``yaml.safe_load``).
    source_path:
        The path the legacy YAML was read from.  Stored in ``ImportPreview``
        so callers can surface it in the UI.  This function does **not** open
        or write to this path.

    Returns
    -------
    ImportPreview
        Contains the validated ``CpsmDocument`` and the full transform log.
    """
    transforms: list[ImportTransform] = []

    # ------------------------------------------------------------------
    # 1. Settings from defaults block
    # ------------------------------------------------------------------
    if not isinstance(legacy, dict):
        raise LegacyFormatError("the file must be a mapping")
    defaults = legacy.get("defaults")
    if defaults is None:
        defaults = {}
    if not isinstance(defaults, dict):
        raise LegacyFormatError("'defaults' must be a mapping")
    for key in ("claude_options", "ssh_options"):
        problem = _text_problem(defaults.get(key))
        if problem == "is not text":
            raise LegacyFormatError(f"'defaults.{key}' must be text")
        if problem:
            raise LegacyFormatError(f"'defaults.{key}' {problem}")
    raw_claude_opts: str | None = defaults.get("claude_options")
    raw_ssh_opts: str | None = defaults.get("ssh_options")

    settings_kwargs: dict[str, Any] = {}
    if raw_claude_opts is not None:
        settings_kwargs["default_claude_options"] = raw_claude_opts
        transforms.append(
            ImportTransform(
                kind="added",
                target_path="settings.default_claude_options",
                detail=f"mapped from defaults.claude_options='{raw_claude_opts}'",
            )
        )
    if raw_ssh_opts is not None:
        settings_kwargs["default_ssh_options"] = raw_ssh_opts
        transforms.append(
            ImportTransform(
                kind="added",
                target_path="settings.default_ssh_options",
                detail=f"mapped from defaults.ssh_options='{raw_ssh_opts}'",
            )
        )

    settings = Settings(**settings_kwargs)

    # ------------------------------------------------------------------
    # 2. Placeholder SSH key (§4.3 SSH key synthesis note)
    # ------------------------------------------------------------------
    placeholder_key = SshKey(
        id=_PLACEHOLDER_KEY_ID,
        name=_PLACEHOLDER_KEY_NAME,
        type="ed25519",
        private_path=_PLACEHOLDER_KEY_PRIVATE,
        public_path=_PLACEHOLDER_KEY_PUBLIC,
        passphrase_ref=None,
    )
    transforms.append(
        ImportTransform(
            kind="synthesized",
            target_path=f"ssh_keys[{_PLACEHOLDER_KEY_ID}]",
            detail=("placeholder key — replace via SSH Key Manager before launching"),
        )
    )

    # ------------------------------------------------------------------
    # 3. Connections and groups
    # ------------------------------------------------------------------
    raw_projects = legacy.get("projects")
    if raw_projects is None:
        raw_projects = []
    if not isinstance(raw_projects, list):
        raise LegacyFormatError("'projects' must be a list")

    connections: list[ClaudeRemoteConnection] = []
    conn_id_set: set[str] = set()

    # group_name → list of connection ids
    group_members: dict[str, list[str]] = {}

    _KNOWN_FIELDS = {
        "name",
        "group",
        "host",
        "ssh_user",
        "sudo_user",
        "project_folder",
        "claude_options",
    }

    for entry in raw_projects:
        if not isinstance(entry, dict):
            transforms.append(
                ImportTransform(
                    kind="skipped",
                    target_path="projects[]",
                    detail=f"entry is not a mapping (it is of type {type(entry).__name__})",
                )
            )
            continue

        name = _as_text(entry.get("name"))
        unnamed = name is None or name == ""
        clean = _text_problem(name) is None
        where = (
            "projects[]" if unnamed else f"projects[name='{name if clean else safe_label(name)}']"
        )

        # Warn about unknown/unsupported fields, whether or not the entry is
        # then skipped.
        unknown_fields = set(entry.keys()) - _KNOWN_FIELDS
        for uf in sorted(safe_label(field) for field in unknown_fields):
            transforms.append(
                ImportTransform(
                    kind="warning",
                    target_path=where,
                    detail=(f"field '{uf}' is not representable in the new schema and was dropped"),
                )
            )

        if unnamed:
            transforms.append(
                ImportTransform(
                    kind="skipped",
                    target_path="projects[]",
                    detail="entry has no 'name' field — skipped",
                )
            )
            continue

        # Contents of anything that is not usable text are not shown.
        group_name = _as_text(entry.get("group"))
        fields = {"name": name, "group": group_name}
        fields.update((field, entry.get(field)) for field in _TEXT_FIELDS)
        problems = [
            f"'{field}' {problem}"
            for field, value in fields.items()
            if (problem := _text_problem(value))
        ]
        if problems:
            transforms.append(
                ImportTransform(
                    kind="skipped",
                    target_path=where,
                    detail="; ".join(problems) + " — skipped",
                )
            )
            continue

        # Derive id
        try:
            base_slug = _slugify(name)
        except ValueError:
            transforms.append(
                ImportTransform(
                    kind="skipped",
                    target_path=f"projects[name='{name}']",
                    detail=_NO_ID,
                )
            )
            continue

        conn_id, collided = _unique_slug(base_slug, conn_id_set)

        # Build connection.  Each of these is text or left out (checked above).
        host: str = entry.get("host") or ""
        user: str = entry.get("ssh_user") or ""
        sudo_user: str | None = entry.get("sudo_user") or None
        project_folder: str = entry.get("project_folder") or ""

        # Per-entry claude_options; fall back to defaults
        per_entry_opts: str | None = entry.get("claude_options")
        if per_entry_opts is None:
            per_entry_opts = "--resume" if raw_claude_opts is None else raw_claude_opts

        # ssh and sudo would read these as options; the schema refuses them.
        dashed = [
            field
            for field, value in (("host", host), ("ssh_user", user), ("sudo_user", sudo_user))
            if value and value.startswith("-")
        ]
        if dashed:
            transforms.append(
                ImportTransform(
                    kind="skipped",
                    target_path=f"projects[name='{name}']",
                    detail=f"{', '.join(dashed)} must not start with '-' — skipped",
                )
            )
            continue

        conn = ClaudeRemoteConnection(
            id=conn_id,
            name=name,
            launch_profile="claude-remote",
            host=host,
            user=user,
            sudo_user=sudo_user,
            identity_file_ref=_PLACEHOLDER_KEY_ID,
            project_folder=project_folder,
            claude_options=per_entry_opts,
        )
        connections.append(conn)
        conn_id_set.add(conn_id)

        if collided:
            transforms.append(
                ImportTransform(
                    kind="renamed",
                    target_path=f"connections[{conn_id}]",
                    detail=(f"id derived as '{conn_id}' from name='{name}' (collision suffixed)"),
                )
            )

        transforms.append(
            ImportTransform(
                kind="added",
                target_path=f"connections[{conn_id}]",
                detail=f"imported from projects[].name='{name}'",
            )
        )

        # Group membership
        if group_name:
            group_members.setdefault(group_name, []).append(conn_id)

    # ------------------------------------------------------------------
    # 4. Synthesize Group objects
    # ------------------------------------------------------------------
    groups: list[Group] = []
    group_id_set: set[str] = set()

    for group_display_name, member_ids in group_members.items():
        try:
            base_gslug = _group_slug(group_display_name)
        except ValueError:
            transforms.append(
                ImportTransform(
                    kind="skipped",
                    target_path=f"groups[name='{group_display_name}']",
                    detail=f"cannot derive group id slug: {_TOO_FEW}",
                )
            )
            continue

        gid, g_collided = _unique_slug(base_gslug, group_id_set)
        group_id_set.add(gid)

        if g_collided:
            transforms.append(
                ImportTransform(
                    kind="renamed",
                    target_path=f"groups[{gid}]",
                    detail=(
                        f"id derived as '{gid}' from group='{group_display_name}' "
                        f"(collision suffixed)"
                    ),
                )
            )

        groups.append(
            Group(
                id=gid,
                name=group_display_name,
                members=member_ids,
            )
        )

        transforms.append(
            ImportTransform(
                kind="added",
                target_path=f"groups[{gid}]",
                detail=f"synthesized from group='{group_display_name}'",
            )
        )

    # ------------------------------------------------------------------
    # 5. Assemble and validate the document
    # ------------------------------------------------------------------
    document = CpsmDocument(
        schema_version=1,
        settings=settings,
        ssh_keys=[placeholder_key],
        connections=connections,
        groups=groups,
    )

    return ImportPreview(
        source_path=source_path,
        transforms=transforms,
        document=document,
    )


# ---------------------------------------------------------------------------
# Convenience: load a legacy file and convert
# ---------------------------------------------------------------------------


def load_and_convert(source_path: Path, *, log_warnings: bool = True) -> ImportPreview:
    """Read the legacy YAML at *source_path* (read-only) and run ``convert``.

    The file is **never** opened for write.

    Parameters
    ----------
    source_path:
        Path to a ``.claude-projects.yaml`` file.
    log_warnings:
        ``False`` when the caller reads the same file again and that read logs.

    Returns
    -------
    ImportPreview
    """
    from ruamel.yaml import YAML

    # pure: the C parser, installed on some machines only, behaves differently.
    yaml = YAML(typ="safe", pure=True)
    yaml.preserve_quotes = False  # safe loader, no round-trip needed

    with open(source_path, encoding="utf-8") as fh, ignore_yaml_warnings(log=log_warnings):
        raw = yaml.load(fh)

    if raw is None:
        raw = {}

    # ruamel safe loader already returns plain dicts/lists, but guard anyway
    plain = _to_plain(raw)
    return convert(plain, source_path)


def _to_plain(obj: Any) -> Any:
    """Recursively convert ruamel CommentedMap/Seq to plain Python types."""
    # Import here so the module doesn't hard-depend on ruamel internals at top level
    try:
        from ruamel.yaml.comments import CommentedMap, CommentedSeq

        if isinstance(obj, CommentedMap):
            return {k: _to_plain(v) for k, v in obj.items()}
        if isinstance(obj, CommentedSeq):
            return [_to_plain(v) for v in obj]
    except ImportError:
        pass
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_plain(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Public surface
# ---------------------------------------------------------------------------

__all__ = [
    "ImportPreview",
    "ImportTransform",
    "convert",
    "load_and_convert",
]
