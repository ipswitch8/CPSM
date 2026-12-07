# -*- coding: utf-8 -*-
"""Pure folder operations (cpsm.data.folders): create / rename / delete / move."""

from __future__ import annotations

import pytest

from cpsm.data.folders import (
    FolderError,
    create_folder,
    delete_folder,
    folder_exists,
    folders_of,
    is_same_or_descendant,
    join_folder,
    move_folder,
    move_items,
    parent_of,
    rename_folder,
    validate_folder_name,
)
from cpsm.data.schema import ClaudeLocalConnection, CpsmDocument, Group

C = "connections"
G = "groups"


def _conn(cid: str, folder: str | None = None) -> ClaudeLocalConnection:
    return ClaudeLocalConnection(
        id=cid,
        name=cid.upper(),
        launch_profile="claude-local",
        project_folder="/tmp",
        claude_options="",
        folder=folder,
    )


def _doc() -> CpsmDocument:
    return CpsmDocument(
        connections=[
            _conn("a1", "Prod"),
            _conn("a2", "Prod/Web"),
            _conn("a3", "Prod/Web/Edge"),
            _conn("a4", "Lab"),
            _conn("a5"),
        ],
        groups=[
            Group(id="g1", name="G1", members=["a1"], folder="Prod"),
            Group(id="g2", name="G2", members=["a2"], folder="Prod/Web"),
            Group(id="g3", name="G3", members=[]),
        ],
        connection_folders=["Empty"],
        group_folders=["Prod/Spare"],
    )


def _folder_of(doc: CpsmDocument, kind: str) -> dict[str, str | None]:
    items = doc.connections if kind == C else doc.groups
    return {i.id: i.folder for i in items}


class TestNames:
    def test_valid_name_is_stripped(self) -> None:
        assert validate_folder_name("  Ops ") == "Ops"

    @pytest.mark.parametrize("bad", ["", "  ", "a/b", "a\nb", "a\tb", "x" * 65])
    def test_invalid_names(self, bad: str) -> None:
        with pytest.raises(FolderError):
            validate_folder_name(bad)

    def test_path_helpers(self) -> None:
        assert join_folder(None, "A") == "A"
        assert join_folder("A", "B") == "A/B"
        assert parent_of("A/B/C") == "A/B"
        assert parent_of("A") is None
        assert is_same_or_descendant("A/B", "A")
        assert is_same_or_descendant("A", "A")
        assert not is_same_or_descendant("AB", "A")

    def test_unknown_kind_rejected(self) -> None:
        with pytest.raises(FolderError):
            folders_of(_doc(), "layouts")


class TestCreate:
    def test_create_at_root(self) -> None:
        d = _doc()
        assert create_folder(d, C, None, "New") == "New"
        assert folder_exists(d, C, "New")
        assert "New" in d.connection_folders

    def test_create_nested(self) -> None:
        d = _doc()
        assert create_folder(d, C, "Prod/Web", "Api") == "Prod/Web/Api"
        assert folder_exists(d, C, "Prod/Web/Api")

    def test_duplicate_rejected_without_change(self) -> None:
        d = _doc()
        before = d.model_dump()
        with pytest.raises(FolderError, match="already exists"):
            create_folder(d, C, "Prod", "Web")
        assert d.model_dump() == before

    def test_duplicate_of_implied_ancestor_rejected(self) -> None:
        d = _doc()
        with pytest.raises(FolderError, match="already exists"):
            create_folder(d, C, None, "Prod")

    def test_missing_parent_rejected(self) -> None:
        d = _doc()
        with pytest.raises(FolderError, match="does not exist"):
            create_folder(d, C, "Nope", "x")

    def test_depth_limit_rejected(self) -> None:
        d = CpsmDocument()
        parent = None
        for i in range(8):
            parent = create_folder(d, C, parent, f"d{i}")
        with pytest.raises(FolderError, match="deeper"):
            create_folder(d, C, parent, "one-too-many")

    def test_trees_are_independent(self) -> None:
        d = _doc()
        create_folder(d, C, None, "Same")
        assert not folder_exists(d, G, "Same")
        create_folder(d, G, None, "Same")
        assert folder_exists(d, G, "Same") and folder_exists(d, C, "Same")


class TestRename:
    def test_rewrites_folder_descendants_and_items(self) -> None:
        d = _doc()
        assert rename_folder(d, C, "Prod", "Production") == "Production"
        f = _folder_of(d, C)
        assert f == {
            "a1": "Production",
            "a2": "Production/Web",
            "a3": "Production/Web/Edge",
            "a4": "Lab",
            "a5": None,
        }
        folders = folders_of(d, C)
        assert "Prod" not in folders and not any(x.startswith("Prod/") for x in folders)
        assert {"Production", "Production/Web", "Production/Web/Edge"} <= set(folders)
        assert "Empty" in folders

    def test_rename_nested_leaf_keeps_parent(self) -> None:
        d = _doc()
        assert rename_folder(d, C, "Prod/Web", "Site") == "Prod/Site"
        assert _folder_of(d, C)["a3"] == "Prod/Site/Edge"
        assert _folder_of(d, C)["a1"] == "Prod"

    def test_rename_leaves_other_tree_alone(self) -> None:
        d = _doc()
        groups_before = _folder_of(d, G)
        rename_folder(d, C, "Prod", "Production")
        assert _folder_of(d, G) == groups_before
        assert d.group_folders == ["Prod/Spare"]

    def test_rename_explicit_empty_folder(self) -> None:
        d = _doc()
        assert rename_folder(d, C, "Empty", "Void") == "Void"
        assert "Void" in folders_of(d, C) and "Empty" not in folders_of(d, C)

    def test_collision_rejected_without_change(self) -> None:
        d = _doc()
        before = d.model_dump()
        with pytest.raises(FolderError, match="already exists"):
            rename_folder(d, C, "Lab", "Prod")
        assert d.model_dump() == before

    def test_same_name_is_noop(self) -> None:
        d = _doc()
        before = d.model_dump()
        assert rename_folder(d, C, "Prod", "Prod") == "Prod"
        assert d.model_dump() == before

    @pytest.mark.parametrize("bad", ["", "a/b", "bad\nname", "x" * 65])
    def test_invalid_name_rejected_without_change(self, bad: str) -> None:
        d = _doc()
        before = d.model_dump()
        with pytest.raises(FolderError):
            rename_folder(d, C, "Prod", bad)
        assert d.model_dump() == before

    def test_missing_folder_rejected(self) -> None:
        with pytest.raises(FolderError, match="does not exist"):
            rename_folder(_doc(), C, "Nope", "x")


class TestDelete:
    def test_hoists_items_and_subfolders_to_parent(self) -> None:
        d = _doc()
        ids_before = [c.id for c in d.connections]
        assert delete_folder(d, C, "Prod/Web") == "Prod"
        assert [c.id for c in d.connections] == ids_before
        assert _folder_of(d, C) == {
            "a1": "Prod",
            "a2": "Prod",
            "a3": "Prod/Edge",
            "a4": "Lab",
            "a5": None,
        }
        assert not folder_exists(d, C, "Prod/Web")
        assert folder_exists(d, C, "Prod/Edge")

    def test_root_level_delete_moves_to_root(self) -> None:
        d = _doc()
        assert delete_folder(d, C, "Prod") is None
        assert _folder_of(d, C) == {
            "a1": None,
            "a2": "Web",
            "a3": "Web/Edge",
            "a4": "Lab",
            "a5": None,
        }
        assert len(d.connections) == 5

    def test_never_deletes_items_in_either_tree(self) -> None:
        d = _doc()
        conns = [c.id for c in d.connections]
        groups = [g.id for g in d.groups]
        delete_folder(d, G, "Prod")
        assert [c.id for c in d.connections] == conns
        assert [g.id for g in d.groups] == groups
        assert _folder_of(d, G) == {"g1": None, "g2": "Web", "g3": None}
        # explicit empty subfolder re-parented too
        assert "Spare" in folders_of(d, G)

    def test_parent_survives_when_only_implied_by_deleted_child(self) -> None:
        d = CpsmDocument(connection_folders=["A/B"])
        assert delete_folder(d, C, "A/B") == "A"
        assert folders_of(d, C) == ["A"]

    def test_merges_into_existing_same_named_sibling(self) -> None:
        d = CpsmDocument(
            connections=[_conn("xx", "P/Q/Z"), _conn("yy", "P/Z")],
        )
        delete_folder(d, C, "P/Q")
        assert _folder_of(d, C) == {"xx": "P/Z", "yy": "P/Z"}
        assert folders_of(d, C).count("P/Z") == 1

    def test_deleting_other_tree_folder_of_same_name_no_cross_effect(self) -> None:
        d = CpsmDocument(
            connections=[_conn("cc", "Same")],
            groups=[Group(id="gg", name="G", members=[], folder="Same")],
        )
        delete_folder(d, G, "Same")
        assert _folder_of(d, C) == {"cc": "Same"}
        assert _folder_of(d, G) == {"gg": None}

    def test_missing_folder_rejected(self) -> None:
        with pytest.raises(FolderError, match="does not exist"):
            delete_folder(_doc(), C, "Nope")


class TestMoveItems:
    def test_move_into_folder_and_back_to_root(self) -> None:
        d = _doc()
        assert move_items(d, C, ["a5", "a4"], "Prod") == ["a5", "a4"]
        assert _folder_of(d, C)["a5"] == "Prod" and _folder_of(d, C)["a4"] == "Prod"
        assert move_items(d, C, ["a5"], None) == ["a5"]
        assert _folder_of(d, C)["a5"] is None

    def test_only_matching_type_is_moved(self) -> None:
        d = _doc()
        moved = move_items(d, C, ["a5", "g3"], "Prod")
        assert moved == ["a5"]
        assert _folder_of(d, G)["g3"] is None

    def test_unchanged_items_not_reported(self) -> None:
        d = _doc()
        assert move_items(d, C, ["a1"], "Prod") == []

    def test_destination_must_exist(self) -> None:
        d = _doc()
        with pytest.raises(FolderError):
            move_items(d, C, ["a5"], "Nope")
        assert _folder_of(d, C)["a5"] is None

    def test_implied_folder_survives_its_last_item_leaving(self) -> None:
        d = CpsmDocument(connections=[_conn("aa", "Only")])
        assert folders_of(d, C) == ["Only"]
        move_items(d, C, ["aa"], None)
        assert folders_of(d, C) == ["Only"]

    def test_same_named_folders_in_both_trees_do_not_cross(self) -> None:
        d = CpsmDocument(
            connections=[_conn("c1")],
            groups=[Group(id="g1", name="G", members=[])],
            connection_folders=["Shared"],
            group_folders=["Shared"],
        )
        move_items(d, C, ["c1", "g1"], "Shared")
        assert _folder_of(d, C) == {"c1": "Shared"}
        assert _folder_of(d, G) == {"g1": None}
        move_items(d, G, ["g1"], "Shared")
        assert _folder_of(d, G) == {"g1": "Shared"}


class TestMoveFolder:
    def test_move_into_another_folder(self) -> None:
        d = _doc()
        assert move_folder(d, C, "Prod/Web", "Lab") == "Lab/Web"
        assert _folder_of(d, C)["a2"] == "Lab/Web"
        assert _folder_of(d, C)["a3"] == "Lab/Web/Edge"
        assert _folder_of(d, C)["a1"] == "Prod"
        assert folder_exists(d, C, "Prod")

    def test_move_to_root(self) -> None:
        d = _doc()
        assert move_folder(d, C, "Prod/Web", None) == "Web"
        assert _folder_of(d, C)["a3"] == "Web/Edge"

    def test_move_to_same_parent_is_noop(self) -> None:
        d = _doc()
        before = d.model_dump()
        assert move_folder(d, C, "Prod/Web", "Prod") == "Prod/Web"
        assert move_folder(d, C, "Prod", None) == "Prod"
        assert d.model_dump() == before

    @pytest.mark.parametrize("dest", ["Prod", "Prod/Web", "Prod/Web/Edge"])
    def test_into_itself_or_descendant_rejected(self, dest: str) -> None:
        d = _doc()
        before = d.model_dump()
        # moving "Prod" under itself / descendant
        with pytest.raises(FolderError, match="itself"):
            move_folder(d, C, "Prod", dest)
        assert d.model_dump() == before

    def test_collision_at_destination_rejected(self) -> None:
        d = CpsmDocument(connection_folders=["A/X", "B/X"])
        before = d.model_dump()
        with pytest.raises(FolderError, match="already exists"):
            move_folder(d, C, "A/X", "B")
        assert d.model_dump() == before

    def test_depth_overflow_rejected_without_change(self) -> None:
        deep = "/".join(f"d{i}" for i in range(7))
        d = CpsmDocument(connection_folders=[deep, "Other/Sub/Leaf"])
        before = d.model_dump()
        with pytest.raises(FolderError, match="deeper"):
            move_folder(d, C, "Other", deep)
        assert d.model_dump() == before

    def test_missing_source_or_destination_rejected(self) -> None:
        d = _doc()
        with pytest.raises(FolderError):
            move_folder(d, C, "Nope", None)
        with pytest.raises(FolderError):
            move_folder(d, C, "Lab", "Nope")

    def test_groups_tree_independent(self) -> None:
        d = _doc()
        move_folder(d, G, "Prod/Web", None)
        assert _folder_of(d, G)["g2"] == "Web"
        assert _folder_of(d, C)["a2"] == "Prod/Web"
