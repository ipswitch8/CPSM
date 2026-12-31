# -*- coding: utf-8 -*-
"""
The launcher templates must parse under bash 3.2, which macOS ships.

bash 3.2 finds the end of ``$( ... )`` by counting parentheses, heredoc bodies
included, so a ``case`` pattern's lone ``)`` ends the substitution early.  CI has
no bash 3.2, hence this look at the text.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[2] / "cpsm" / "resources" / "launcher_templates"
# A heredoc opened inside a "$(" that is still open; group 1 is its delimiter.
_HEREDOC_IN_SUBSTITUTION = re.compile(r"""\$\([^()]*?<<-?[ \t]*\\?['"]?(\w+)""")


def _case_in_substituted_heredoc(text: str) -> list[str]:
    found = []
    for match in _HEREDOC_IN_SUBSTITUTION.finditer(text):
        delimiter = match.group(1)
        body = re.split(rf"^\t*{delimiter}$", text[match.end() :], maxsplit=1, flags=re.M)[0]
        if re.search(r"(^|[;&|(])[ \t]*case[ \t]", body, flags=re.M):
            found.append(delimiter)
    return found


@pytest.mark.parametrize("template", sorted(TEMPLATES.glob("*.sh")), ids=lambda p: p.name)
def test_no_case_inside_a_substituted_heredoc(template: Path) -> None:
    assert _case_in_substituted_heredoc(template.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "opening", ["x=$(cat << 'END'", 'x="$(cat <<-END', "x=$(\n    cat <<\\END"]
)
def test_the_check_finds_the_construct(opening: str) -> None:
    text = f'{opening}\ncase "$1" in\n    a) ;;\nesac\nEND\n)\n'

    assert _case_in_substituted_heredoc(text) == ["END"]


def test_a_heredoc_read_without_substitution_passes() -> None:
    text = "read -r -d '' x << 'END' || true\ncase $1 in a) ;; esac\nEND\ny=$(date)\n"

    assert _case_in_substituted_heredoc(text) == []
