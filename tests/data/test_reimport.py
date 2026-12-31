# -*- coding: utf-8 -*-
"""Unit tests for cpsm.data.reimport.apply_reimport (pure, no Qt)."""

from __future__ import annotations

import warnings

import pytest

from cpsm.data.load_errors import ReimportError
from cpsm.data.reimport import apply_reimport
from cpsm.data.schema import (
    ClaudeLocalConnection,
    ClaudeRemoteConnection,
    CpsmDocument,
    GeometryPct,
    Group,
    Monitor,
    ScreenLayout,
    SshKey,
    SshShellConnection,
    Viewport,
)


def _key(kid: str = "mykey") -> SshKey:
    return SshKey(
        id=kid,
        name=kid,
        private_path=f"~/.ssh/{kid}",
        public_path=f"~/.ssh/{kid}.pub",
    )


def _remote(cid: str, **kw: object) -> ClaudeRemoteConnection:
    base: dict[str, object] = {
        "id": cid,
        "name": cid.upper(),
        "launch_profile": "claude-remote",
        "host": "old.example.com",
        "user": "ubuntu",
        "project_folder": f"/opt/{cid}",
        "claude_options": "--resume",
    }
    base.update(kw)
    return ClaudeRemoteConnection(**base)  # type: ignore[arg-type]


def _layout() -> ScreenLayout:
    vp = Viewport(id="vp1", geometry_pct=GeometryPct(x=0, y=0, w=100, h=100))
    return ScreenLayout(id="lay1", name="Lay", monitors=[Monitor(viewports=[vp])])


@pytest.fixture()
def existing() -> CpsmDocument:
    return CpsmDocument(
        ssh_keys=[_key()],
        connections=[
            _remote(
                "alpha",
                folder="Prod/Web",
                auth_method="key",
                identity_file_ref="mykey",
                tags=["keepme"],
                notes="mine",
                port=2222,
            ),
            _remote("only-here", folder="Lab"),
        ],
        groups=[Group(id="g-main", name="Main", members=["alpha"])],
        screen_layouts=[_layout()],
        connection_folders=["Empty"],
        group_folders=["Spare"],
    )


@pytest.fixture()
def source() -> CpsmDocument:
    return CpsmDocument(
        ssh_keys=[_key("imported-default")],
        connections=[
            _remote(
                "alpha",
                host="new.example.com",
                user="deploy",
                sudo_user="svc",
                project_folder="/srv/alpha",
                claude_options="--continue",
                identity_file_ref="imported-default",
            ),
            _remote("beta", identity_file_ref="imported-default"),
        ],
        groups=[
            Group(id="g-main", name="Source Main", members=["alpha", "beta"]),
            Group(id="newgrp", name="New", members=["alpha", "beta"]),
            Group(id="emptygrp", name="Empty", members=["beta"]),
        ],
    )


def _by_id(doc: CpsmDocument) -> dict[str, object]:
    return {c.id: c for c in doc.connections}


def test_update_takes_owned_fields_and_keeps_folder(
    existing: CpsmDocument, source: CpsmDocument
) -> None:
    out = apply_reimport(existing, source, {"alpha": "update"})
    alpha = _by_id(out)["alpha"]
    assert alpha.host == "new.example.com"
    assert alpha.user == "deploy"
    assert alpha.sudo_user == "svc"
    assert alpha.project_folder == "/srv/alpha"
    assert alpha.claude_options == "--continue"
    # CPSM-only data survives
    assert alpha.folder == "Prod/Web"
    assert alpha.auth_method == "key"
    assert alpha.identity_file_ref == "mykey"
    assert alpha.tags == ["keepme"]
    assert alpha.notes == "mine"
    assert alpha.port == 2222


def test_update_keeps_folder_when_source_folder_differs(
    existing: CpsmDocument, source: CpsmDocument
) -> None:
    source.connections[0].folder = "Elsewhere"
    out = apply_reimport(existing, source, {"alpha": "update"})
    assert _by_id(out)["alpha"].folder == "Prod/Web"


def test_update_with_identical_fields_keeps_folder(existing: CpsmDocument) -> None:
    src = CpsmDocument(connections=[_remote("alpha")])  # same owned fields, no folder
    out = apply_reimport(existing, src, {"alpha": "update"})
    assert _by_id(out)["alpha"].folder == "Prod/Web"


def test_update_with_profile_change_keeps_folder_and_rebuilds(
    source: CpsmDocument,
) -> None:
    local = ClaudeLocalConnection(
        id="alpha",
        name="ALPHA",
        folder="Prod/Web",
        launch_profile="claude-local",
        project_folder="/tmp/alpha",
        tags=["t"],
    )
    existing = CpsmDocument(connections=[local])
    out = apply_reimport(existing, source, {"alpha": "update"})
    alpha = out.connections[0]
    assert isinstance(alpha, ClaudeRemoteConnection)
    assert alpha.launch_profile == "claude-remote"
    assert alpha.host == "new.example.com"
    assert alpha.folder == "Prod/Web"
    assert alpha.tags == ["t"]


def test_update_profile_change_from_ssh_shell_drops_unknown_fields_only(
    source: CpsmDocument,
) -> None:
    shell = SshShellConnection(
        id="alpha",
        name="ALPHA",
        folder="F",
        launch_profile="ssh-shell",
        host="h",
        user="u",
        jump_host=None,
        auth_method="password",
    )
    out = apply_reimport(CpsmDocument(connections=[shell]), source, {"alpha": "update"})
    alpha = out.connections[0]
    assert alpha.launch_profile == "claude-remote"
    assert alpha.folder == "F"
    assert alpha.auth_method == "password"


def test_skip_leaves_existing_unchanged(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"alpha": "skip", "beta": "skip"})
    assert out.connections == existing.connections
    assert out.connections[0].host == "old.example.com"


def test_missing_decision_is_skip(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {})
    assert out.connections == existing.connections


def test_add_appends_new_connection(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"beta": "add"})
    assert [c.id for c in out.connections] == ["alpha", "only-here", "beta"]
    assert _by_id(out)["alpha"].host == "old.example.com"


def test_add_never_clobbers_existing_id(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"alpha": "add"})
    assert [c.id for c in out.connections] == ["alpha", "only-here"]
    assert out.connections[0] == existing.connections[0]


def test_update_on_absent_id_is_an_add(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"beta": "update"})
    assert "beta" in _by_id(out)


def test_skip_does_not_add_source_only(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"beta": "skip"})
    assert "beta" not in _by_id(out)


def test_existing_only_connections_are_kept(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"alpha": "update", "beta": "add"})
    assert _by_id(out)["only-here"] == existing.connections[1]
    assert _by_id(out)["only-here"].folder == "Lab"


def test_non_connection_data_untouched(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"alpha": "update", "beta": "add"})
    assert out.settings == existing.settings
    assert out.screen_layouts == existing.screen_layouts
    assert out.scenes == existing.scenes
    assert out.launch_templates == existing.launch_templates
    assert out.connection_folders == ["Empty"]
    assert out.group_folders == ["Spare"]
    assert out.ssh_keys[0] == existing.ssh_keys[0]
    assert out.schema_version == existing.schema_version


def test_existing_group_never_overwritten(existing: CpsmDocument, source: CpsmDocument) -> None:
    out = apply_reimport(existing, source, {"alpha": "update", "beta": "add"})
    g = next(g for g in out.groups if g.id == "g-main")
    assert g == existing.groups[0]
    assert g.name == "Main"
    assert g.members == ["alpha"]


def test_new_source_group_added_with_members_filtered(
    existing: CpsmDocument, source: CpsmDocument
) -> None:
    out = apply_reimport(existing, source, {"alpha": "update", "beta": "skip"})
    new = next(g for g in out.groups if g.id == "newgrp")
    # beta was not added, so it is not a member; alpha exists in the result
    assert new.members == ["alpha"]
    # a group whose members are all absent from the result is not added
    assert "emptygrp" not in {g.id for g in out.groups}


def test_new_source_group_includes_added_members(
    existing: CpsmDocument, source: CpsmDocument
) -> None:
    out = apply_reimport(existing, source, {"beta": "add"})
    new = next(g for g in out.groups if g.id == "newgrp")
    assert new.members == ["alpha", "beta"]
    assert "emptygrp" in {g.id for g in out.groups}


def test_added_connection_pulls_its_missing_key_only(
    existing: CpsmDocument, source: CpsmDocument
) -> None:
    out = apply_reimport(existing, source, {"beta": "add"})
    assert [k.id for k in out.ssh_keys] == ["mykey", "imported-default"]
    # not pulled in when nothing added references it
    out2 = apply_reimport(existing, source, {"alpha": "update"})
    assert [k.id for k in out2.ssh_keys] == ["mykey"]


def test_inputs_not_mutated(existing: CpsmDocument, source: CpsmDocument) -> None:
    before_e = existing.model_dump()
    before_s = source.model_dump()
    out = apply_reimport(existing, source, {"alpha": "update", "beta": "add"})
    assert existing.model_dump() == before_e
    assert source.model_dump() == before_s
    assert out is not existing
    # the result shares no connection objects with the inputs
    for c in out.connections:
        assert all(c is not x for x in existing.connections + source.connections)
    out.connections[0].host = "mutated"
    out.groups[0].members.append("zzz")
    assert existing.model_dump() == before_e


@pytest.mark.parametrize(
    "existing",
    [
        {"launch_profile": "custom", "custom_template_id": "tmpl"},
        {"launch_profile": "claude-local", "project_folder": "/srv"},
        {"launch_profile": "ssh-shell", "host": "h.example.com", "user": "u"},
        {"launch_profile": "local-shell", "project_folder": "/srv"},
    ],
    ids=lambda fields: fields["launch_profile"],
)
def test_updating_a_minimal_connection_of_any_profile_succeeds(existing: dict) -> None:
    before = CpsmDocument.model_validate({"connections": [{"id": "alpha", **existing}]})
    source = CpsmDocument.model_validate(
        {
            "connections": [
                {
                    "id": "alpha",
                    "launch_profile": "claude-remote",
                    "host": "new.example.com",
                    "user": "deploy",
                    "project_folder": "/srv/alpha",
                }
            ]
        }
    )

    [alpha] = apply_reimport(before, source, {"alpha": "update"}).connections

    assert (alpha.launch_profile, alpha.host, alpha.port) == (
        "claude-remote",
        "new.example.com",
        22,
    )


def test_a_failed_merge_warns_about_no_value() -> None:
    """``model_dump`` warns about a mistyped field and quotes it, unless told not to."""
    existing = CpsmDocument.model_validate(
        {"connections": [{"id": "alpha", "launch_profile": "local-shell", "project_folder": "/s"}]}
    )
    broken = existing.connections[0].model_copy(update={"env": "Hunter2SECRET"})
    existing = existing.model_copy(update={"connections": [broken]})

    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        with pytest.raises(ReimportError):
            apply_reimport(existing, existing.model_copy(deep=False), {"alpha": "update"})

    assert not [str(w.message) for w in seen if "SECRET" in str(w.message)]
