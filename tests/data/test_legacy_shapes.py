# -*- coding: utf-8 -*-
"""Every shape a legacy file can take, and what the importer does with it.

These pin what README.md says about ``File → Import`` and ``cpsm import``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cpsm.cli import dispatch
from cpsm.data.importer import ImportPreview, load_and_convert
from cpsm.data.load_errors import LegacyFormatError, describe_load_error
from cpsm.data.repository import CpsmRepository

# Values that are not text.  Those holding anything carry a marker that must
# not be repeated.
_CONTAINERS = {
    "empty-list": "[]",
    "list": "[Hunter2SECRET]",
    "empty-mapping": "{}",
    "mapping": "{a: Hunter2SECRET}",
    "binary": "!!binary SHVudGVyMlNFQ1JFVA==",
    "set": "!!set {Hunter2SECRET: null}",
}
_SCALARS = {
    "zero": ("0", "0"),
    "int": ("2024", "2024"),
    "float": ("1.5", "1.5"),
    "true": ("true", "true"),
    "false": ("false", "false"),
    "date": ("2024-01-02", "2024-01-02"),
}
_NOT_TEXT = {**_CONTAINERS, **{key: yaml for key, (yaml, _) in _SCALARS.items()}}
_FIELDS = ["host", "ssh_user", "sudo_user", "project_folder", "claude_options"]

_GOOD = "  - {name: alpha, host: a.example.com, ssh_user: deploy}\n"


def _write(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "legacy.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def _import(tmp_path: Path, content: str) -> ImportPreview:
    return load_and_convert(_write(tmp_path, content))


def _entry(tmp_path: Path, **fields: str) -> ImportPreview:
    """Import a good entry followed by one made of *fields* (YAML text)."""
    base = {"name": "beta", "host": "b.example.com", "ssh_user": "u", **fields}
    body = ", ".join(f"{key}: {value}" for key, value in base.items() if value != "<missing>")
    return _import(tmp_path, f"projects:\n{_GOOD}  - {{{body}}}\n")


def _skipped(preview: ImportPreview) -> list[tuple[str, str]]:
    return [(t.target_path, t.detail) for t in preview.transforms if t.kind == "skipped"]


def _names(preview: ImportPreview) -> list[str]:
    return [c.name for c in preview.document.connections]


def _assert_no_marker(text: str) -> None:
    assert "SECRET" not in text and "SHVudGVy" not in text, text


# -- the file, projects and defaults -----------------------------------------


@pytest.mark.parametrize(
    "content", ["", "null\n", "{}\n", "projects:\n", "projects: []\n", "other: 1\n"]
)
def test_a_file_with_no_projects_imports_nothing(tmp_path: Path, content: str) -> None:
    preview = _import(tmp_path, content)

    assert _names(preview) == [] and _skipped(preview) == []


_WRONG_PART = {
    **{
        f"file-{key}": (f"{value}\n", "the file must be a mapping")
        for key, value in {
            **_NOT_TEXT,
            "text": "Hunter2SECRET",
            "empty-text": '""',
        }.items()
        if key not in ("empty-mapping", "mapping", "set")
    },
    "file-set": ("!!set {Hunter2SECRET: null}\n", "the file must be a mapping"),
    **{
        f"projects-{key}": (f"projects: {value}\n", "'projects' must be a list")
        for key, value in {**_NOT_TEXT, "text": "Hunter2SECRET", "empty-text": '""'}.items()
        if key not in ("empty-list", "list")
    },
    **{
        f"defaults-{key}": (f"defaults: {value}\n", "'defaults' must be a mapping")
        for key, value in {**_NOT_TEXT, "text": "Hunter2SECRET", "empty-text": '""'}.items()
        if key not in ("empty-mapping", "mapping")
    },
    **{
        f"{option}-{key}": (
            f"defaults: {{{option}: {value}}}\n",
            f"'defaults.{option}' must be text",
        )
        for option in ("claude_options", "ssh_options")
        for key, value in _NOT_TEXT.items()
    },
}


@pytest.mark.parametrize("content, named", _WRONG_PART.values(), ids=_WRONG_PART.keys())
def test_a_wrong_part_stops_the_import_and_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str, named: str
) -> None:
    source = _write(tmp_path, content)
    target = tmp_path / "out.yaml"

    with pytest.raises(LegacyFormatError) as raised:
        load_and_convert(source)
    assert named in describe_load_error(source, raised.value)

    assert dispatch(["import", str(source), "-o", str(target)]) != 0
    out, err = capsys.readouterr()
    assert named in err and not target.exists()
    _assert_no_marker(out + err)


@pytest.mark.parametrize(
    "defaults",
    [
        "",
        "null",
        "{}",
        "{claude_options: null, ssh_options: null}",
        "{unknown: [1], 5: {a: b}}",
    ],
)
def test_defaults_that_may_be_left_out(tmp_path: Path, defaults: str) -> None:
    preview = _import(tmp_path, f"defaults: {defaults}\nprojects:\n{_GOOD}")

    assert _names(preview) == ["alpha"]
    assert preview.document.connections[0].claude_options == "--resume"


def test_empty_default_options_are_kept_empty(tmp_path: Path) -> None:
    preview = _import(tmp_path, f'defaults: {{claude_options: ""}}\nprojects:\n{_GOOD}')

    assert preview.document.connections[0].claude_options == ""


# -- entries -------------------------------------------------------------------


@pytest.mark.parametrize(
    "entry", ["null", "Hunter2SECRET", "5", "true", "[Hunter2SECRET]", "2024-01-02"]
)
def test_an_entry_that_is_not_a_mapping_is_skipped(tmp_path: Path, entry: str) -> None:
    preview = _import(tmp_path, f"projects:\n{_GOOD}  - {entry}\n")

    [(_, detail)] = _skipped(preview)
    assert detail.startswith("entry is not a mapping")
    _assert_no_marker(detail)
    assert _names(preview) == ["alpha"]


@pytest.mark.parametrize("name", ["<missing>", "null", '""'])
def test_name_is_required(tmp_path: Path, name: str) -> None:
    preview = _entry(tmp_path, name=name)

    assert _skipped(preview) == [("projects[]", "entry has no 'name' field — skipped")]
    assert _names(preview) == ["alpha"]


@pytest.mark.parametrize("field", ["name", "group"])
@pytest.mark.parametrize("value", _CONTAINERS.values(), ids=_CONTAINERS.keys())
def test_a_name_or_group_that_is_not_a_scalar_skips_the_entry(
    tmp_path: Path, field: str, value: str
) -> None:
    preview = _entry(tmp_path, **{field: value})

    [(where, detail)] = _skipped(preview)
    assert detail == f"'{field}' is not text — skipped"
    _assert_no_marker(where + detail)
    assert _names(preview) == ["alpha"]


@pytest.mark.parametrize("value, text", _SCALARS.values(), ids=_SCALARS.keys())
def test_a_number_boolean_or_date_name_or_group_is_text(
    tmp_path: Path, value: str, text: str
) -> None:
    preview = _entry(tmp_path, name=value, group=value)

    if len(text) < 2:  # too short for an id, like any one-character name
        assert [where for where, _ in _skipped(preview)] == [f"projects[name='{text}']"]
    else:
        assert _names(preview) == ["alpha", text]
        assert [g.name for g in preview.document.groups] == [text]


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("value", _NOT_TEXT.values(), ids=_NOT_TEXT.keys())
def test_a_field_that_is_not_text_skips_the_entry(tmp_path: Path, field: str, value: str) -> None:
    preview = _entry(tmp_path, **{field: value})

    assert _skipped(preview) == [("projects[name='beta']", f"'{field}' is not text — skipped")]
    assert _names(preview) == ["alpha"]


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("value", ["<missing>", "null", '""', "some-text"])
def test_a_field_that_is_text_or_left_out_is_imported(
    tmp_path: Path, field: str, value: str
) -> None:
    preview = _entry(tmp_path, **{field: value})

    assert _skipped(preview) == []
    assert _names(preview) == ["alpha", "beta"]


@pytest.mark.parametrize("field", ["host", "ssh_user", "sudo_user"])
def test_a_leading_dash_skips_the_entry(tmp_path: Path, field: str) -> None:
    preview = _entry(tmp_path, **{field: "-x"})

    [(where, detail)] = _skipped(preview)
    assert where == "projects[name='beta']" and "must not start with '-'" in detail


@pytest.mark.parametrize("value", [*_NOT_TEXT.values(), "text", "null"])
def test_another_key_is_dropped_with_a_warning_whatever_its_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    source = _write(
        tmp_path,
        f"projects:\n  - {{name: beta, host: b.example.com, extra: {value}, 7: {value}}}\n",
    )

    assert dispatch(["import", str(source), "-o", str(tmp_path / "out.yaml")]) == 0

    transforms = json.loads(capsys.readouterr().out)["transforms"]
    warned = [t["detail"] for t in transforms if t["kind"] == "warning"]
    assert [d.split("'")[1] for d in warned] == ["7", "extra"]
    _assert_no_marker(" ".join(warned))


@pytest.mark.parametrize("name", ["x", '"!!!"', '"   "', '"' + "!" * 500 + '"'])
def test_the_reason_a_name_gives_no_id_is_short(tmp_path: Path, name: str) -> None:
    preview = _entry(tmp_path, name=name)

    for _, detail in _skipped(preview):
        assert detail == "cannot derive id slug: the name needs at least two letters or digits"


def test_long_names_that_collide_are_all_imported(tmp_path: Path) -> None:
    entry = f"  - {{name: {'n' * 80}, host: h.example.com, group: {'g' * 80}}}\n"
    other = f"  - {{name: {'n' * 81}, host: h.example.com, group: {'g' * 81}}}\n"

    preview = _import(tmp_path, "projects:\n" + entry + entry + other)

    ids = [c.id for c in preview.document.connections]
    assert len(set(ids)) == 3 and all(len(i) <= 63 for i in ids)
    assert len({g.id for g in preview.document.groups}) == 2


def test_a_group_that_gives_no_id_is_listed_and_its_entries_kept(tmp_path: Path) -> None:
    preview = _entry(tmp_path, group='"!"')

    assert [where for where, _ in _skipped(preview)] == ["groups[name='!']"]
    assert _names(preview) == ["alpha", "beta"]


@pytest.mark.parametrize(
    "fields",
    [
        "name: beta, extra: 1, host: 5",
        "name: [x], extra: 1",
        "name: beta, group: {}, extra: 1",
        "extra: 1",
        "name: beta, host: -x, extra: 1",
    ],
    ids=["field-not-text", "name-not-text", "group-not-text", "no-name", "dashed"],
)
def test_a_skipped_entry_is_still_warned_about_its_other_keys(tmp_path: Path, fields: str) -> None:
    preview = _import(tmp_path, f"projects:\n  - {{{fields}}}\n")

    assert len(_skipped(preview)) == 1
    [warning] = [t for t in preview.transforms if t.kind == "warning"]
    assert warning.detail.startswith("field 'extra' ")


# -- text that cannot be written -----------------------------------------------

_SURROGATE = r'"Hunter2SECRET\ud800"'


@pytest.mark.parametrize("field", ["name", "group", *_FIELDS])
def test_text_with_a_surrogate_skips_the_entry_and_the_rest_loads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    fields = {"name": "beta", "host": "b.example.com", "ssh_user": "u", field: _SURROGATE}
    body = ", ".join(f"{key}: {value}" for key, value in fields.items())
    source = _write(tmp_path, f"projects:\n{_GOOD}  - {{{body}}}\n")
    target = tmp_path / "out.yaml"

    assert dispatch(["import", str(source), "-o", str(target)]) == 0

    transforms = json.loads(capsys.readouterr().out)["transforms"]
    [skipped] = [t for t in transforms if t["kind"] == "skipped"]
    assert skipped["detail"] == f"'{field}' is not valid Unicode — skipped"
    if field != "name":  # a name is how the entry is identified
        assert "SECRET" not in skipped["detail"] + skipped["target_path"]
    assert [c.id for c in CpsmRepository().load(target).connections] == ["alpha"]


@pytest.mark.parametrize("option", ["claude_options", "ssh_options"])
def test_a_default_with_a_surrogate_stops_the_import(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    source = _write(tmp_path, f"defaults: {{{option}: {_SURROGATE}}}\nprojects:\n{_GOOD}")
    target = tmp_path / "out.yaml"

    assert dispatch(["import", str(source), "-o", str(target)]) != 0

    out, err = capsys.readouterr()
    assert f"'defaults.{option}' is not valid Unicode" in err and not target.exists()
    _assert_no_marker(out + err)


@pytest.mark.parametrize("field", ["name", "group"])
def test_an_integer_too_long_to_print_is_not_usable_text(tmp_path: Path, field: str) -> None:
    preview = _entry(tmp_path, **{field: "0x" + "f" * 5000})

    [(_, detail)] = _skipped(preview)
    assert detail == f"'{field}' is not text — skipped"
    assert _names(preview) == ["alpha"]
