# -*- coding: utf-8 -*-
"""
tests/lint/test_pane_launch_choke_point.py — CI lint: a static check that pane
launches go through ``build_pane_command`` (or ``build_shell_command`` for a
bare shell), which is where each session is wrapped in its systemd scope.

``cpsm/services/pane_command.py`` is where the command handed to the
multiplexer is built, so it is the place to change to wrap every session.  This
test parses the ``.py`` files under ``cpsm/`` except ``cpsm/platform/`` (the
backends, which implement these primitives).  It is a check of direct and
by-name use, to catch an ordinary new caller; it is not a proof that no other
route exists.

It rejects:

* a ``.send_keys`` attribute, or the string ``"send_keys"``;
* a ``respawn_pane`` call whose command it cannot trace to the helper;
* a ``remove_pane(placeholder_command=...)`` or
  ``ReconnectWorker(launcher_command=...)`` whose value it cannot trace to the
  helper, and either of those two called with ``**kwargs``;
* ``respawn_pane``, ``remove_pane`` or ``ReconnectWorker`` used as a value
  rather than called (which includes subclassing ``ReconnectWorker``), outside
  type annotations;
* ``ReconnectWorker`` imported under another name;
* the string ``"respawn_pane"``;
* the strings ``"send-keys"``, ``"respawn-pane"``, ``"respawnp"`` and
  ``"split-window"``, and any string containing ``tmux send-keys`` or
  ``tmux respawn-pane``;
* an assignment to a ``_launcher_command`` attribute anywhere except
  ``ReconnectWorker.__init__``;
* an ``isolate=`` argument (which turns scope wrapping off) outside the
  placeholder sites listed in ``_UNISOLATED``.

A value is traced to the helper when it is a direct call of
``build_pane_command`` or ``build_shell_command``; a call of a function in the same file whose every
``return`` is such a call (a local ``def`` of that name replaces the imported
helper); or a local name whose every plain assignment (``name = ...``) in that
function is such a call.  Other values are rejected unless listed in
``_ALLOWED``.  Tracing is best-effort, not a data-flow analysis.

Known not to be caught (``test_known_blind_spot`` shows each):

* computed names, such as ``getattr(backend, "respawn" + "_pane")``;
* ``remove_pane`` or ``ReconnectWorker`` looked up by name with ``getattr``;
* a ``_launcher_command`` written with ``setattr``;
* a helper-built local rebound through ``nonlocal`` or ``global`` from another
  function, or by a binding form other than plain assignment (``import ... as``,
  ``except ... as``, a ``match`` capture pattern);
* a parameter, local, module-level name or import that shadows the name of a
  helper-returning function;
* other spellings of tmux commands: the aliases ``send`` and ``splitw``, other
  commands that run a command (``new-window``, ``new-session``), or options
  between ``tmux`` and the command inside one string.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parents[2] / "cpsm"
_HELPER = "build_pane_command"
_HELPERS = frozenset({_HELPER, "build_shell_command"})
_HELPER_MODULE = "cpsm.services.pane_command"

# (file under cpsm/, function, expression that need not come from the helper)
_ALLOWED: frozenset[tuple[str, str, str]] = frozenset(
    {
        # Pass-through parameter; its callers are checked at remove_pane().
        ("services/layout_service.py", "LayoutService.remove_pane", "placeholder_command"),
        # Pass-through attribute; callers are checked at ReconnectWorker().
        # renew_unit only replaces the scope's unit name in that same command.
        (
            "workers/reconnect_worker.py",
            "ReconnectWorker.run",
            "renew_unit(self._launcher_command)",
        ),
    }
)

# (file under cpsm/, function) that may pass ``isolate``: the placeholders, which
# run only ``exec sleep infinity``, and the pass-through in SessionService.
_UNISOLATED: frozenset[tuple[str, str]] = frozenset(
    {
        ("controllers/layout_controller.py", "LayoutController._placeholder_command"),
        ("services/session_service.py", "SessionService._launch_group_with_layout"),
        ("services/session_service.py", "SessionService._respawn_layout_pane"),
        ("services/session_service.py", "SessionService._pane_command"),
    }
)

# Callables whose command argument is checked, so they must be called directly.
_CALL_ONLY = frozenset({"respawn_pane", "remove_pane", "ReconnectWorker"})
_TMUX_WORDS = frozenset({"send-keys", "respawn-pane", "respawnp", "split-window"})
_TMUX_PHRASES = ("tmux send-keys", "tmux respawn-pane")

_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """Yield the nodes of *function*, not descending into nested functions."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (*_FunctionNode.__args__, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


class _Module:
    def __init__(self, tree: ast.Module, relative: str) -> None:
        self.tree = tree
        self.relative = relative
        self.used_allowances: set[tuple[str, str, str]] = set()
        self.violations: list[str] = []
        self.producers = self._producers()
        self.annotations = self._annotation_nodes()
        self.called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}

    def _annotation_nodes(self) -> set[int]:
        roots: list[ast.expr | None] = []
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.arg, ast.AnnAssign)):
                roots.append(node.annotation)
            elif isinstance(node, _FunctionNode):
                roots.append(node.returns)
        return {id(n) for root in roots if root is not None for n in ast.walk(root)}

    def _producers(self) -> set[str]:
        """Names whose call yields a helper-built command."""
        producers: set[str] = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and node.module == _HELPER_MODULE:
                producers |= {a.asname or a.name for a in node.names if a.name in _HELPERS}
        functions: dict[str, list[ast.AST]] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, _FunctionNode):
                functions.setdefault(node.name, []).append(node)
        # A local definition shadows the import.
        producers -= set(functions)
        grew = True
        while grew:
            grew = False
            for name, definitions in functions.items():
                if name in producers:
                    continue
                returns = [
                    [n.value for n in _own_nodes(f) if isinstance(n, ast.Return)]
                    for f in definitions
                ]
                if all(r and all(self._is_call_of(v, producers) for v in r) for r in returns):
                    producers.add(name)
                    grew = True
        return producers

    @staticmethod
    def _is_call_of(node: ast.expr | None, names: set[str]) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in names
        return (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "self"
            and func.attr in names
        )

    def _allowed(self, qualname: str, expression: str) -> bool:
        key = (self.relative, qualname, expression)
        if key in _ALLOWED:
            self.used_allowances.add(key)
            return True
        return False

    def _check_value(self, node: ast.expr, scopes: list[ast.AST], qualname: str) -> bool:
        if self._is_call_of(node, self.producers):
            return True
        if not isinstance(node, ast.Name):
            return self._allowed(qualname, ast.unparse(node))
        for scope in reversed(scopes):
            args = scope.args  # type: ignore[attr-defined]
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            is_param = any(p is not None and p.arg == node.id for p in params)
            stores = [
                n
                for n in _own_nodes(scope)
                if isinstance(n, ast.Name) and n.id == node.id and isinstance(n.ctx, ast.Store)
            ]
            if not stores and not is_param:
                continue
            if is_param and not self._allowed(qualname, node.id):
                return False
            values: dict[int, ast.expr] = {}
            for n in _own_nodes(scope):
                if isinstance(n, ast.Assign):
                    values.update({id(t): n.value for t in n.targets})
                elif isinstance(n, ast.AnnAssign) and n.value is not None:
                    values[id(n.target)] = n.value
            return all(
                id(s) in values
                and (
                    self._is_call_of(values[id(s)], self.producers)
                    or self._allowed(qualname, ast.unparse(values[id(s)]))
                )
                for s in stores
            )
        return False

    def check(self) -> None:
        self._visit(self.tree, [], [])

    def _report(self, node: ast.AST, message: str) -> None:
        line = getattr(node, "lineno", 0)
        self.violations.append(f"cpsm/{self.relative}:{line}: {message}")

    def _visit(self, node: ast.AST, scopes: list[ast.AST], names: list[str]) -> None:
        if isinstance(node, _FunctionNode):
            scopes, names = [*scopes, node], [*names, node.name]
        elif isinstance(node, ast.ClassDef):
            names = [*names, node.name]
        qualname = ".".join(names)

        if isinstance(node, ast.Attribute) and node.attr == "send_keys":
            self._report(node, "send_keys is not allowed; respawn the pane instead")
        if isinstance(node, ast.Constant) and node.value in ("send_keys", "respawn_pane"):
            self._report(node, f"{node.value!r} looked up by name")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # A raw tmux argv or shell line outside the backend bypasses the helper.
            if node.value in _TMUX_WORDS:
                self._report(node, f"tmux {node.value!r} used outside cpsm/platform/")
            for phrase in _TMUX_PHRASES:
                if phrase in node.value:
                    self._report(node, f"string runs {phrase!r} outside cpsm/platform/")
        if (
            isinstance(node, (ast.Name, ast.Attribute))
            and isinstance(node.ctx, ast.Load)
            and id(node) not in self.called
            and id(node) not in self.annotations
        ):
            used = node.id if isinstance(node, ast.Name) else node.attr
            if used in _CALL_ONLY:
                self._report(node, f"{used} taken as a value")
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "_launcher_command"
            and isinstance(node.ctx, ast.Store)
            and (self.relative, qualname)
            != ("workers/reconnect_worker.py", "ReconnectWorker.__init__")
        ):
            self._report(node, "_launcher_command assigned outside ReconnectWorker.__init__")
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "ReconnectWorker" and alias.asname not in (None, alias.name):
                    # The ReconnectWorker check matches by name, so an alias would hide it.
                    self._report(node, "ReconnectWorker must not be imported under another name")

        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", getattr(func, "id", None))
            keywords = {k.arg: k.value for k in node.keywords}
            if "isolate" in keywords and (self.relative, qualname) not in _UNISOLATED:
                self._report(node, "isolate= used outside the placeholder sites")
            command: ast.expr | None = None
            wanted = False
            if name == "respawn_pane":
                wanted = True
                command = keywords.get("command")
                if command is None and len(node.args) > 1:
                    if not any(isinstance(a, ast.Starred) for a in node.args[:2]):
                        command = node.args[1]
            elif name == "remove_pane" and "placeholder_command" in keywords:
                wanted, command = True, keywords["placeholder_command"]
            elif name == "ReconnectWorker":
                wanted, command = True, keywords.get("launcher_command")
            if name in ("remove_pane", "ReconnectWorker") and None in keywords:
                self._report(node, f"{name} called with **kwargs")
            if wanted and (command is None or not self._check_value(command, scopes, qualname)):
                shown = "<not visible>" if command is None else ast.unparse(command)
                self._report(node, f"{name} command {shown} does not come from {_HELPER}")

        for child in ast.iter_child_nodes(node):
            self._visit(child, scopes, names)


def scan(package: Path) -> tuple[list[str], set[tuple[str, str, str]]]:
    """Return (violations, allowances used) for the package at *package*."""
    violations: list[str] = []
    used: set[tuple[str, str, str]] = set()
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package).as_posix()
        if relative.startswith("platform/"):
            continue
        module = _Module(ast.parse(path.read_text(encoding="utf-8")), relative)
        module.check()
        violations += module.violations
        used |= module.used_allowances
    return violations, used


def test_every_pane_launch_uses_the_helper() -> None:
    violations, _used = scan(_PACKAGE)
    assert violations == []


def test_no_allowance_is_stale() -> None:
    _violations, used = scan(_PACKAGE)
    assert used == set(_ALLOWED)


# ---------------------------------------------------------------------------
# The check itself must go red on planted violations
# ---------------------------------------------------------------------------

_IMPORT = "from cpsm.services.pane_command import build_pane_command\n"


@pytest.mark.parametrize(
    "source",
    [
        "def f(b, script):\n    b.send_keys('%1', script)\n",
        "def f(b):\n    send = b.send_keys\n",
        "def f(b, script):\n    b.respawn_pane('%1', script)\n",
        "def f(b, script):\n    b.respawn_pane(target='%1', command=script)\n",
        "def f(b, path):\n    b.respawn_pane('%1', f'bash {path}')\n",
        "def f(b):\n    b.respawn_pane('%1', 'bash')\n",
        "def f(b, a):\n    b.respawn_pane(*a)\n",
        "def f(b):\n    again = b.respawn_pane\n",
        "def f(b):\n    getattr(b, 'respawn_pane')('%1', 'x')\n",
        "def f(b, s):\n    getattr(b, 'send_keys')('%1', s)\n",
        _IMPORT + "def f(b, s):\n    c = build_pane_command(s, 'a')\n    c = s\n"
        "    b.respawn_pane('%1', c)\n",
        _IMPORT + "def f(b, c):\n    b.respawn_pane('%1', c)\n",
        "def build_pane_command(s):\n    return s\n"
        "def f(b, s):\n    b.respawn_pane('%1', build_pane_command(s))\n",
        "def cmd(s):\n    return s\ndef f(b, s):\n    b.respawn_pane('%1', cmd(s))\n",
        "def f(svc, s):\n    svc.remove_pane(1, placeholder_command=s)\n",
        "def f(b, s):\n    ReconnectWorker(b, launcher_command=s)\n",
        "from cpsm.workers.reconnect_worker import ReconnectWorker as RW\n"
        "def f(b, s):\n    RW(b, launcher_command=s)\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'send-keys', s])\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'respawn-pane', '-k', s])\n",
        "def f(svc, s):\n    svc.remove_pane(1, **{'placeholder_command': s})\n",
        "def f(svc, s):\n    r = svc.remove_pane\n    r(placeholder_command=s)\n",
        "def f(b, s):\n    W = ReconnectWorker\n    W(b, launcher_command=s)\n",
        "def f(b, s):\n    W = workers.ReconnectWorker\n    W(b, launcher_command=s)\n",
        "class Sub(ReconnectWorker):\n    pass\n",
        _IMPORT + "def f(b, s, kw):\n    ReconnectWorker(b, launcher_command="
        "build_pane_command(s, 'a'), **kw)\n",
        "def f(b, kw):\n    ReconnectWorker(b, **kw)\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'respawnp', s])\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'split-window', s])\n",
        "import os\ndef f(s):\n    os.system('tmux send-keys ' + s)\n",
        "import os\ndef f(s):\n    os.system(f'tmux respawn-pane -k {s}')\n",
        "def f(w, s):\n    w._launcher_command = s\n",
        _IMPORT
        + "def f(b, s):\n    b.respawn_pane('%1', build_pane_command(s, 'a', isolate=False))\n",
        "class ReconnectWorker:\n    def retry(self, s):\n        self._launcher_command = s\n",
        # A function counts as helper-returning only if EVERY return is a helper call.
        _IMPORT + "def cmd(s, ok):\n    if ok:\n        return build_pane_command(s, 'a')\n"
        "    return s\ndef f(b, s):\n    b.respawn_pane('%1', cmd(s, True))\n",
        # A local def of the helper's name replaces the imported helper.
        _IMPORT + "def build_pane_command(s, label):\n    return s\n"
        "def f(b, s):\n    b.respawn_pane('%1', build_pane_command(s, 'a'))\n",
    ],
)
def test_planted_violation_is_reported(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source, encoding="utf-8")
    violations, _used = scan(tmp_path)
    assert violations, f"not caught:\n{source}"


@pytest.mark.parametrize(
    "source",
    [
        "def f(b, s):\n    getattr(b, 'respawn' + '_pane')('%1', s)\n",
        "def f(svc, s):\n    getattr(svc, 'remove_pane')(placeholder_command=s)\n",
        "def f(m, b, s):\n    getattr(m, 'ReconnectWorker')(b, launcher_command=s)\n",
        "def f(w, s):\n    setattr(w, '_launcher_command', s)\n",
        _IMPORT + "def f(b, s):\n    c = build_pane_command(s, 'a')\n"
        "    def g():\n        nonlocal c\n        c = s\n"
        "    g()\n    b.respawn_pane('%1', c)\n",
        _IMPORT + "def cmd(s):\n    return build_pane_command(s, 'a')\n"
        "def f(b, cmd, s):\n    b.respawn_pane('%1', cmd(s))\n",
        _IMPORT + "def cmd(s):\n    return build_pane_command(s, 'a')\n"
        "def f(b, s):\n    cmd = str\n    b.respawn_pane('%1', cmd(s))\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'send', s])\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'splitw', s])\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'new-window', s])\n",
        "import subprocess\ndef f(s):\n    subprocess.run(['tmux', 'new-session', s])\n",
        "import os\ndef f(s):\n    os.system('tmux -S sock send-keys ' + s)\n",
        _IMPORT + "def f(b, s):\n    c = build_pane_command(s, 'a')\n"
        "    from os import sep as c\n    b.respawn_pane('%1', c)\n",
        _IMPORT + "def f(b, s):\n    c = build_pane_command(s, 'a')\n"
        "    try:\n        pass\n    except Exception as c:\n        pass\n"
        "    b.respawn_pane('%1', c)\n",
        _IMPORT + "def f(b, s):\n    c = build_pane_command(s, 'a')\n"
        "    match s:\n        case c:\n            pass\n    b.respawn_pane('%1', c)\n",
        _IMPORT + "c = None\ndef g(s):\n    global c\n    c = s\n"
        "def f(b, s):\n    global c\n    c = build_pane_command(s, 'a')\n"
        "    g(s)\n    b.respawn_pane('%1', c)\n",
        _IMPORT + "def cmd(s):\n    return build_pane_command(s, 'a')\n"
        "cmd = str\ndef f(b, s):\n    b.respawn_pane('%1', cmd(s))\n",
    ],
)
def test_known_blind_spot(tmp_path: Path, source: str) -> None:
    """Pins the limits the module docstring states; update both together."""
    (tmp_path / "planted.py").write_text(source, encoding="utf-8")
    assert scan(tmp_path)[0] == []


def test_annotations_are_not_value_uses(tmp_path: Path) -> None:
    source = "def f(w: ReconnectWorker) -> ReconnectWorker:\n    x: ReconnectWorker = w\n"
    (tmp_path / "fine.py").write_text(source, encoding="utf-8")
    assert scan(tmp_path)[0] == []


def test_helper_built_commands_are_accepted(tmp_path: Path) -> None:
    source = _IMPORT + (
        "class C:\n"
        "    def _cmd(self, s):\n"
        "        return build_pane_command(s, 'a')\n"
        "    def f(self, b, s):\n"
        "        b.respawn_pane('%1', build_pane_command(s, 'a'))\n"
        "        b.respawn_pane('%1', command=self._cmd(s))\n"
        "        command = self._cmd(s)\n"
        "        b.respawn_pane('%1', command, kill_existing=True)\n"
    )
    (tmp_path / "fine.py").write_text(source, encoding="utf-8")
    assert scan(tmp_path)[0] == []


def test_allowances_do_not_extend_to_other_functions(tmp_path: Path) -> None:
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "layout_service.py").write_text(
        "class LayoutService:\n"
        "    def other(self, b, placeholder_command):\n"
        "        b.respawn_pane('%1', placeholder_command)\n",
        encoding="utf-8",
    )
    assert scan(tmp_path)[0]
