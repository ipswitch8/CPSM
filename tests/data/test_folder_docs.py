# -*- coding: utf-8 -*-
"""The folder YAML examples in README.md and docs/SPEC-v1.3.md are validated.

The fenced blocks are extracted from the documents themselves (nothing is
duplicated here) and loaded through the real repository / schema, so an
example that is edited into something invalid fails this test.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from ruamel.yaml import YAML

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import CpsmDocument, all_connection_folders, all_group_folders


def _safe_load(text: str) -> Any:
    """Plain-data YAML load with ruamel.yaml, the project's YAML library."""
    return YAML(typ="safe", pure=True).load(text)


ROOT = Path(__file__).resolve().parents[2]
DOCS = [ROOT / "README.md", ROOT / "docs" / "SPEC-v1.3.md"]
_FENCE = re.compile(r"^```yaml\n(.*?)^```", re.DOTALL | re.MULTILINE)


def _folder_examples(path: Path) -> list[str]:
    """Fenced yaml blocks that are whole documents using the folder lists."""
    text = path.read_text(encoding="utf-8")
    return [
        block
        for block in _FENCE.findall(text)
        if re.search(r"^connection_folders:", block, re.MULTILINE)
        and re.search(r"^group_folders:", block, re.MULTILINE)
    ]


def _load(tmp_path: Path, block: str) -> CpsmDocument:
    cfg = tmp_path / "example.yaml"
    cfg.write_text(block, encoding="utf-8")
    return CpsmRepository().load(cfg)


@pytest.mark.parametrize("doc_path", DOCS, ids=lambda p: p.name)
def test_each_doc_has_a_folder_example(doc_path: Path) -> None:
    assert _folder_examples(doc_path), f"{doc_path.name} has no folder YAML example"


@pytest.mark.parametrize("doc_path", DOCS, ids=lambda p: p.name)
def test_doc_folder_examples_load_through_real_schema(doc_path: Path, tmp_path: Path) -> None:
    for block in _folder_examples(doc_path):
        raw: dict[str, Any] = _safe_load(block)
        doc = _load(tmp_path, block)

        # Folders genuinely came through, matching what the example says.
        assert doc.connection_folders == raw["connection_folders"]
        assert doc.group_folders == raw["group_folders"]
        assert doc.connection_folders and doc.group_folders
        raw_conn = {c["id"]: c.get("folder") for c in raw["connections"]}
        raw_grp = {g["id"]: g.get("folder") for g in raw["groups"]}
        assert {c.id: c.folder for c in doc.connections} == raw_conn
        assert {g.id: g.folder for g in doc.groups} == raw_grp
        assert any(v for v in raw_conn.values()) and any(v for v in raw_grp.values())

        # Implied ancestors and explicit empties are both part of the tree.
        conn_tree = set(all_connection_folders(doc))
        for f in [*doc.connection_folders, *(v for v in raw_conn.values() if v)]:
            parts = f.split("/")
            assert {"/".join(parts[: i + 1]) for i in range(len(parts))} <= conn_tree
        grp_tree = set(all_group_folders(doc))
        for f in [*doc.group_folders, *(v for v in raw_grp.values() if v)]:
            parts = f.split("/")
            assert {"/".join(parts[: i + 1]) for i in range(len(parts))} <= grp_tree


@pytest.mark.parametrize("doc_path", DOCS, ids=lambda p: p.name)
def test_doc_folder_examples_roundtrip_through_save(doc_path: Path, tmp_path: Path) -> None:
    for block in _folder_examples(doc_path):
        doc = _load(tmp_path, block)
        out = tmp_path / "saved.yaml"
        CpsmRepository().save(doc, out)
        again = CpsmRepository().load(out)
        assert again.connection_folders == doc.connection_folders
        assert again.group_folders == doc.group_folders
        assert [c.folder for c in again.connections] == [c.folder for c in doc.connections]
        assert [g.folder for g in again.groups] == [g.folder for g in doc.groups]


@pytest.mark.parametrize("doc_path", DOCS, ids=lambda p: p.name)
def test_invalid_edit_of_a_doc_example_is_rejected(doc_path: Path, tmp_path: Path) -> None:
    """Guard against a vacuous test: breaking the example makes loading fail."""
    block = _folder_examples(doc_path)[0]
    too_deep = "/".join(["d"] * 9)
    broken = re.sub(
        r"^connection_folders:.*$", f"connection_folders: [{too_deep}]", block, flags=re.M
    )
    assert broken != block
    with pytest.raises((ValidationError, ValueError)):
        _load(tmp_path, broken)
