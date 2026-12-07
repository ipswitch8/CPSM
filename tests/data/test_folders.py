# -*- coding: utf-8 -*-
"""Tests for folder fields, the shared path normalizer and folder persistence."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import (
    MAX_FOLDER_DEPTH,
    MAX_FOLDER_SEGMENT_LENGTH,
    ClaudeLocalConnection,
    ClaudeRemoteConnection,
    Connection,
    CpsmDocument,
    CustomConnection,
    Group,
    LocalShellConnection,
    SshShellConnection,
    all_connection_folders,
    all_group_folders,
    normalize_folder_path,
)

FIXTURE = Path(__file__).parent / "fixtures" / "valid-cpsm.yaml"

_CONNS: list[tuple[str, type, dict[str, Any]]] = [
    (
        "claude-remote",
        ClaudeRemoteConnection,
        {
            "host": "h.example.com",
            "user": "u",
            "project_folder": "/opt/app",
            "claude_options": "--resume",
        },
    ),
    (
        "claude-local",
        ClaudeLocalConnection,
        {"project_folder": "~/p", "claude_options": "--resume"},
    ),
    ("ssh-shell", SshShellConnection, {"host": "h.example.com", "user": "u"}),
    ("local-shell", LocalShellConnection, {"project_folder": "~/s"}),
    ("custom", CustomConnection, {"custom_template_id": "tpl-x"}),
]


def _conn(profile: str, extra: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"id": "c-one", "launch_profile": profile, **extra, **kw}


def _strip_project_folder(text: str) -> str:
    return text.replace("project_folder", "")


class TestNormalizeFolderPath:
    def test_accepts_simple(self) -> None:
        assert normalize_folder_path("Prod") == "Prod"

    def test_strips_whitespace_around_segments(self) -> None:
        assert normalize_folder_path(" Prod / Web ") == "Prod/Web"

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_rejects_empty_string(self, bad: str) -> None:
        with pytest.raises(ValueError):
            normalize_folder_path(bad)

    @pytest.mark.parametrize("bad", ["Prod//Web", "Prod/ /Web"])
    def test_rejects_empty_segments(self, bad: str) -> None:
        with pytest.raises(ValueError, match="empty segments"):
            normalize_folder_path(bad)

    def test_rejects_leading_slash(self) -> None:
        with pytest.raises(ValueError, match="start or end"):
            normalize_folder_path("/Prod")

    def test_rejects_trailing_slash(self) -> None:
        with pytest.raises(ValueError, match="start or end"):
            normalize_folder_path("Prod/")

    def test_depth_at_max_ok(self) -> None:
        path = "/".join(f"d{i}" for i in range(MAX_FOLDER_DEPTH))
        assert normalize_folder_path(path) == path

    def test_rejects_depth_beyond_max(self) -> None:
        path = "/".join(f"d{i}" for i in range(MAX_FOLDER_DEPTH + 1))
        with pytest.raises(ValueError, match="deeper"):
            normalize_folder_path(path)

    @pytest.mark.parametrize(
        "bad",
        ["Pr\nod", "Pr\tod", "Prod\n", "Pr\x00od", "Prod/We\rb", "Pr\x7fod", "Pr\x85od"],
    )
    def test_rejects_control_characters(self, bad: str) -> None:
        with pytest.raises(ValueError, match="control"):
            normalize_folder_path(bad)

    def test_segment_at_max_length_ok(self) -> None:
        name = "a" * MAX_FOLDER_SEGMENT_LENGTH
        assert normalize_folder_path(f"x/{name}") == f"x/{name}"

    def test_rejects_segment_over_max_length(self) -> None:
        with pytest.raises(ValueError, match="longer than"):
            normalize_folder_path("x/" + "a" * (MAX_FOLDER_SEGMENT_LENGTH + 1))

    def test_length_cap_applies_after_stripping(self) -> None:
        name = "a" * MAX_FOLDER_SEGMENT_LENGTH
        assert normalize_folder_path(f"  {name}  ") == name

    def test_model_rejects_control_characters(self) -> None:
        with pytest.raises(ValidationError):
            Group(id="g", name="G", members=[], folder="a\nb")


class TestFolderOnModels:
    @pytest.mark.parametrize(("profile", "cls", "extra"), _CONNS)
    def test_union_parses_folder_for_each_type(
        self, profile: str, cls: type, extra: dict[str, Any]
    ) -> None:
        conn = TypeAdapter(Connection).validate_python(_conn(profile, extra, folder=" A / B "))
        assert isinstance(conn, cls)
        assert conn.folder == "A/B"

    @pytest.mark.parametrize(("profile", "cls", "extra"), _CONNS)
    def test_folder_defaults_none(self, profile: str, cls: type, extra: dict[str, Any]) -> None:
        conn = TypeAdapter(Connection).validate_python(_conn(profile, extra))
        assert conn.folder is None

    @pytest.mark.parametrize(("profile", "cls", "extra"), _CONNS)
    @pytest.mark.parametrize("bad", ["", "/x", "x/", "a//b"])
    def test_connection_rejects_bad_folder(
        self, profile: str, cls: type, extra: dict[str, Any], bad: str
    ) -> None:
        with pytest.raises(ValidationError):
            TypeAdapter(Connection).validate_python(_conn(profile, extra, folder=bad))

    @pytest.mark.parametrize(("profile", "cls", "extra"), _CONNS)
    def test_connection_extra_key_still_forbidden(
        self, profile: str, cls: type, extra: dict[str, Any]
    ) -> None:
        with pytest.raises(ValidationError):
            TypeAdapter(Connection).validate_python(_conn(profile, extra, folderr="x"))

    def test_group_folder_normalized_and_validated(self) -> None:
        assert Group(id="g-one", name="G", folder=" X / Y ").folder == "X/Y"
        assert Group(id="g-one", name="G").folder is None
        with pytest.raises(ValidationError):
            Group(id="g-one", name="G", folder="")
        with pytest.raises(ValidationError):
            Group(id="g-one", name="G", folder="a//b")

    def test_group_extra_key_still_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            Group.model_validate({"id": "g-one", "name": "G", "bogus": 1})

    def test_document_extra_key_still_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            CpsmDocument.model_validate({"folders": []})

    def test_schema_version_unchanged(self) -> None:
        assert CpsmDocument().schema_version == 1


class TestDocFolderLists:
    def test_default_empty(self) -> None:
        doc = CpsmDocument()
        assert doc.connection_folders == []
        assert doc.group_folders == []

    def test_normalized_and_deduplicated_order_stable(self) -> None:
        doc = CpsmDocument(
            connection_folders=["Z", " A / B ", "A/B", "Z", "M"],
            group_folders=["g2", "g1", "g2"],
        )
        assert doc.connection_folders == ["Z", "A/B", "M"]
        assert doc.group_folders == ["g2", "g1"]

    @pytest.mark.parametrize("field", ["connection_folders", "group_folders"])
    @pytest.mark.parametrize("bad", ["", "/a", "a/", "a//b"])
    def test_lists_reject_bad_entries(self, field: str, bad: str) -> None:
        with pytest.raises(ValidationError):
            CpsmDocument.model_validate({field: ["ok", bad]})

    def test_item_folder_implies_ancestors_without_listing(self) -> None:
        doc = CpsmDocument.model_validate(
            {
                "connections": [_conn("local-shell", {"project_folder": "~/s"}, folder="A/B/C")],
                "groups": [{"id": "g-one", "name": "G", "folder": "X/Y"}],
            }
        )
        assert doc.connection_folders == []
        assert all_connection_folders(doc) == ["A", "A/B", "A/B/C"]
        assert all_group_folders(doc) == ["X", "X/Y"]

    def test_full_set_merges_explicit_and_implied_without_duplicates(self) -> None:
        doc = CpsmDocument.model_validate(
            {
                "connection_folders": ["Empty/Leaf", "A"],
                "connections": [_conn("local-shell", {"project_folder": "~/s"}, folder="A/B")],
                "group_folders": ["G1"],
            }
        )
        assert all_connection_folders(doc) == ["Empty", "Empty/Leaf", "A", "A/B"]
        assert all_group_folders(doc) == ["G1"]

    def test_full_set_empty_for_no_folders(self) -> None:
        assert all_connection_folders(CpsmDocument()) == []
        assert all_group_folders(CpsmDocument()) == []


def _folder_doc() -> CpsmDocument:
    return CpsmDocument.model_validate(
        {
            "connection_folders": ["Prod/Empty", "Dev"],
            "group_folders": ["Teams/Core", "Lonely"],
            "connections": [
                _conn("local-shell", {"project_folder": "~/s"}, id="c-one", folder="Prod/Web"),
                _conn(
                    "claude-local",
                    {"project_folder": "~/p", "claude_options": "--resume"},
                    id="c-two",
                ),
            ],
            "groups": [
                {"id": "g-one", "name": "One", "members": ["c-one"], "folder": "Teams/Core"},
                {"id": "g-two", "name": "Two", "members": ["c-two"]},
            ],
        }
    )


class TestPersistence:
    def test_nested_round_trip_equality(self, tmp_path: Path) -> None:
        doc = _folder_doc()
        path = tmp_path / "cfg.yaml"
        CpsmRepository().save(doc, path)
        loaded = CpsmRepository().load(path)
        assert loaded == doc
        assert "Prod/Empty" in loaded.connection_folders
        assert all_connection_folders(loaded) == ["Prod", "Prod/Empty", "Dev", "Prod/Web"]

    def test_no_folder_doc_round_trips_byte_for_byte_without_keys(self, tmp_path: Path) -> None:
        canonical = tmp_path / "canonical.yaml"
        repo = CpsmRepository()
        repo.save(repo.load(FIXTURE), canonical)
        original = canonical.read_bytes()

        repo2 = CpsmRepository()
        doc = repo2.load(canonical)
        assert all(c.folder is None for c in doc.connections)
        resaved = tmp_path / "resaved.yaml"
        repo2.save(doc, resaved)

        assert resaved.read_bytes() == original
        text = _strip_project_folder(resaved.read_text(encoding="utf-8"))
        assert "folder" not in text

    def test_fixture_has_no_folder_keys_after_save(self) -> None:
        repo = CpsmRepository()
        text = _strip_project_folder(repo.serialize_to_string(repo.load(FIXTURE)))
        assert "folder" not in text

    def test_clearing_folders_removes_stale_keys(self, tmp_path: Path) -> None:
        path = tmp_path / "cfg.yaml"
        repo = CpsmRepository()
        repo.save(_folder_doc(), path)
        before = path.read_text(encoding="utf-8")
        assert "connection_folders" in before
        assert "group_folders" in before
        assert "folder: Prod/Web" in before

        repo2 = CpsmRepository()
        doc = repo2.load(path)
        doc.connection_folders = []
        doc.group_folders = []
        for c in doc.connections:
            c.folder = None
        for g in doc.groups:
            g.folder = None
        repo2.save(doc, path)

        after = _strip_project_folder(path.read_text(encoding="utf-8"))
        assert "folder" not in after
        assert CpsmRepository().load(path) == doc

    def test_partial_clear_keeps_other_list(self, tmp_path: Path) -> None:
        path = tmp_path / "cfg.yaml"
        repo = CpsmRepository()
        repo.save(_folder_doc(), path)
        repo2 = CpsmRepository()
        doc = repo2.load(path)
        doc.group_folders = []
        repo2.save(doc, path)
        text = path.read_text(encoding="utf-8")
        assert "group_folders" not in text
        assert "connection_folders" in text
