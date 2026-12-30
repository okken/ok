"""Lazy discovery: walk the file tree and yield test items one at a time.

Nothing here imports test code. Each test file is parsed with ``ast`` to find
its top-level ``test_*`` functions, so items can be queued for workers while
the walk is still going. The first test can start as soon as the first file
is parsed.

Rust candidate: this whole module. A parallel directory walk (the ``ignore``
crate) plus a fast Python parser (``ruff_python_parser``) would make discovery
nearly free even for very large trees.
"""

from __future__ import annotations

import ast
import fnmatch
import os
TYPE_CHECKING = False  # typing costs ~5ms to import; only type checkers need it

if TYPE_CHECKING:
    from typing import Iterator

SKIP_DIRS = {"__pycache__", "node_modules", "venv", "build", "dist", "site-packages"}
FILE_PATTERNS = ("test_*.py", "*_test.py")


#: ``Item.lineno`` of a test that was asked for by id but isn't in its file.
NOT_FOUND = 0


class Item:
    """One test function to run. Plain data, so it pickles cheaply to workers."""

    __slots__ = ("path", "name", "lineno", "relpath", "cases")

    def __init__(self, path: str, name: str, lineno: int, relpath: str, cases: frozenset | None = None):
        self.path = path  # absolute path of the test file
        self.name = name  # function name
        self.lineno = lineno  # NOT_FOUND for a test asked for by id that the file doesn't have
        self.relpath = relpath  # path shown to the user
        self.cases = cases  # case ids asked for by id (``test_x[a]``); None runs every case

    def __repr__(self) -> str:
        return f"Item({self.nodeid!r})"

    @property
    def nodeid(self) -> str:
        return f"{self.relpath}::{self.name}"


def split_nodeid(nodeid: str) -> tuple[str, str | None, str | None]:
    """``("a/test_x.py", "test_y", "1-b")`` for ``a/test_x.py::test_y[1-b]``.

    The name and case are None when the id doesn't have them. A case id is
    everything between the first ``[`` after the name and the final ``]``, so
    ids made from values with brackets or ``::`` in them still split right.
    """
    path, sep, rest = nodeid.partition("::")
    if not sep:
        return nodeid, None, None
    name, bracket, case = rest.partition("[")
    if bracket and case.endswith("]"):
        return path, name, case[:-1]
    return path, rest, None


def _selected(path: str, tests: list, select: dict | None) -> list[tuple[str, int, frozenset | None]]:
    """(name, lineno, cases) for the tests of one file, keeping only those asked for by id.

    ``select`` maps an absolute file path to ``{test name: set of case ids or
    None}``; a file not in it runs whole. A name asked for that the file
    doesn't have still gets an entry (lineno ``NOT_FOUND``) so it is reported.
    """
    wanted = select.get(path) if select else None  # tests run in file order, not the order asked
    if wanted is None:
        return [(t.name, t.lineno, None) for t in tests]
    picked = [(t.name, t.lineno, _frozen(wanted[t.name])) for t in tests if t.name in wanted]
    found = {t.name for t in tests}
    return picked + [(name, NOT_FOUND, _frozen(cases)) for name, cases in wanted.items() if name not in found]


def _frozen(cases) -> frozenset | None:
    return None if cases is None else frozenset(cases)


def is_test_file(filename: str) -> bool:
    return any(fnmatch.fnmatch(filename, p) for p in FILE_PATTERNS)


def iter_test_files(paths: list[str]) -> Iterator[str]:
    """Yield test files depth first, in sorted order, without building a full list."""
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isfile(p):
            yield p
        elif os.path.isdir(p):
            yield from _walk(p)
        else:
            raise FileNotFoundError(p)


def _walk(directory: str) -> Iterator[str]:
    try:
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda e: e.name)
    except PermissionError:
        return
    dirs = []
    for e in entries:
        if e.is_dir(follow_symlinks=False):
            if e.name.startswith(".") or e.name in SKIP_DIRS or e.name.endswith(".egg-info"):
                continue
            dirs.append(e.path)
        elif e.is_file() and is_test_file(e.name):
            yield e.path
    for d in dirs:
        yield from _walk(d)


def scan_file(path: str) -> list[tuple[str, int]]:
    """Return (name, lineno) for each top-level test function, without importing."""
    return [(t.name, t.lineno) for t in _scan(path).tests]


UNKNOWN = "?"  # a resource name discovery can't read (computed); still a resource


class _Test:
    __slots__ = ("name", "lineno", "node", "resources", "unknown")

    def __init__(self, name, lineno, node, resources, unknown=()):
        # The ast node is kept so argument names are read only when a resource is in play.
        self.name, self.lineno, self.node, self.resources = name, lineno, node, resources
        self.unknown = unknown  # decorators that may be a shared mark defined elsewhere (see marks.py)


class _FileInfo:
    """What discovery reads from one file: its tests, and the fixtures it defines.

    ``fixtures`` maps a fixture name to (argnames, resources), so discovery can
    follow which fixtures a test reaches without importing anything.
    """

    __slots__ = ("tests", "has_module_fixture", "fixtures", "has_resource", "tree")

    def __init__(self, tests, has_module_fixture=False, fixtures=None, tree=None):
        self.tests = tests
        self.has_module_fixture = has_module_fixture
        self.fixtures = fixtures or {}
        self.has_resource = any(t.resources for t in tests) or any(r for _, r in self.fixtures.values())
        self.tree = tree if any(t.unknown for t in tests) else None  # only to look those up


def _scan(path: str) -> _FileInfo:
    """Parse a file once: its top-level tests, its fixtures, and whether it may define a module fixture."""
    try:
        with open(path, "rb") as f:
            tree = ast.parse(f.read(), filename=path)
    except (OSError, SyntaxError) as e:
        # Let the worker hit the error on import, so it is reported like any other.
        return _FileInfo([_Test("<module>", getattr(e, "lineno", None) or 1, None, ())])
    tests = []
    fixtures = {}
    has_module_fixture = False
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        test_resources: tuple[str, ...] = ()
        unknown = []
        for d in node.decorator_list:
            name = _call_name(d)
            if name == "fixture":
                has_module_fixture = has_module_fixture or _is_module_fixture(d)
                own = _param_names(node)  # a fixture's own params are values, not fixtures to follow
                args = tuple(a for a in _argnames(node) if a not in own)
                fixtures[_fixture_name(d, node.name)] = (args, _fixture_resources(d))
            elif name == "resource" and isinstance(d, ast.Call):
                test_resources += _resource_mark(d)
            elif not isinstance(d, ast.Call):
                unknown.append(d)
        if node.name.startswith("test"):
            tests.append(_Test(node.name, node.lineno, node, test_resources, unknown))
    return _FileInfo(tests, has_module_fixture, fixtures, tree)


def _resource_mark(expr: ast.expr) -> tuple[str, ...]:
    """The names in ``ok.resource("a", "b")``; () for any other expression."""
    if isinstance(expr, ast.Call) and _call_name(expr) == "resource":
        return tuple(_constant_names(a) for a in expr.args) or (UNKNOWN,)
    return ()


def _param_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Names given by ``@ok.parametrize("a, b", ...)`` decorators whose names are a plain string."""
    names: set[str] = set()
    for d in node.decorator_list:
        if _call_name(d) == "parametrize" and isinstance(d, ast.Call) and d.args:
            first = d.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                names.update(n.strip() for n in first.value.split(",") if n.strip())
    return names


def _call_name(decorator: ast.expr) -> str | None:
    """``fixture`` for ``@fixture``, ``@ok.fixture``, ``@ok.fixture(...)`` and so on."""
    func = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(func, ast.Attribute):
        return func.attr
    return getattr(func, "id", None)


def _argnames(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    """Parameters without defaults, the ones ok fills from fixtures (same rule as the executor)."""
    a = node.args
    positional = a.args[: len(a.args) - len(a.defaults)] if a.defaults else a.args
    if len(a.defaults) > len(a.args):  # defaults that reach into positional-only args
        positional = []
    kwonly = [arg for arg, default in zip(a.kwonlyargs, a.kw_defaults) if default is None]
    return tuple(arg.arg for arg in positional) + tuple(arg.arg for arg in kwonly)


def _keyword(decorator: ast.expr, name: str) -> ast.expr | None:
    if isinstance(decorator, ast.Call):
        for kw in decorator.keywords:
            if kw.arg == name:
                return kw.value
    return None


def _fixture_name(decorator: ast.expr, default: str) -> str:
    value = _keyword(decorator, "name")
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return default


def _constant_names(value: ast.expr) -> str:
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return UNKNOWN


def _fixture_resources(decorator: ast.expr) -> tuple[str, ...]:
    value = _keyword(decorator, "resource")
    if value is None or (isinstance(value, ast.Constant) and value.value is None):
        return ()
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        return tuple(_constant_names(v) for v in value.elts)
    return (_constant_names(value),)


def _is_module_fixture(decorator: ast.expr) -> bool:
    """True for ``@fixture(scope="module")`` or ``@ok.fixture(scope=...)`` with a scope we can't read."""
    value = _keyword(decorator, "scope")
    if value is None:
        return False
    if isinstance(value, ast.Constant):
        return value.value == "module"
    return True  # computed scope: assume module, so the module's tests stay together


def _test_resources(test: _Test, fixtures: dict[str, tuple]) -> set[str]:
    """Resources a test reaches through its fixtures (closest definition wins), plus its own marks."""
    found = set(test.resources)
    seen: set[str] = set()
    todo = list(_argnames(test.node)) if test.node is not None else []
    while todo:
        name = todo.pop()
        if name in seen or name not in fixtures:
            continue
        seen.add(name)
        argnames, resources = fixtures[name]
        found.update(resources)
        todo.extend(argnames)
    return found


def _conftests_between(root: str, directory: str) -> list[str]:
    """conftest.py files from a test file's directory up to root, same walk as the executor."""
    found = []
    d = directory
    while True:
        candidate = os.path.join(d, "conftest.py")
        if os.path.isfile(candidate):
            found.append(candidate)
        if d == root or os.path.dirname(d) == d or not d.startswith(root):
            break
        d = os.path.dirname(d)
    return found


def iter_items(
    paths: list[str], keyword: str | None = None, root: str | None = None, select: dict | None = None
) -> Iterator[Item]:
    root = root or os.getcwd()
    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        for name, lineno, cases in _selected(path, _scan(path).tests, select):
            item = Item(path, name, lineno, rel, cases)
            if keyword and keyword not in item.nodeid:
                continue
            yield item


def iter_batches(
    paths: list[str], keyword: str | None = None, root: str | None = None, select: dict | None = None
) -> Iterator[tuple[Item | list[Item], bool]]:
    """Yield ``(work, uses_resource)`` for workers.

    ``work`` is a whole file (a list) when it may use a module fixture, else a
    single item. A module fixture is cached per worker, so a file whose tests
    are spread over several workers would set it up once on each. Keeping such
    a file on one worker makes it run once per module. Files without one are
    split up, so one big file can still use every worker.

    ``uses_resource`` is true when a test reaches a fixture declared with
    ``resource=`` (or is marked with ``ok.resource``). The runner sends that
    work to the one worker that runs resource tests, one at a time.

    ``select`` keeps only the tests (and cases) asked for by id; see ``_selected``.
    """
    root = os.path.abspath(root or os.getcwd())
    by_dir: dict[str, tuple[bool, dict, bool]] = {}
    marks = None

    def conftest_info(directory: str) -> tuple[bool, dict, bool]:
        """(any module fixture, fixtures by name with the closest conftest winning, any resource)."""
        # Cached per directory: a stat per file in a feeder thread costs GIL switches.
        if directory not in by_dir:
            module, fixtures, resource = False, {}, False
            for c in reversed(_conftests_between(root, directory)):  # root first, closest last
                info = _scan(c)
                module = module or info.has_module_fixture
                fixtures.update(info.fixtures)
                resource = resource or info.has_resource
            by_dir[directory] = (module, fixtures, resource)
        return by_dir[directory]

    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        info = _scan(path)
        tests = info.tests
        if select and path in select:
            by_name = {t.name: t for t in tests}
            picked = _selected(path, tests, select)
            tests = [by_name.get(n) or _Test(n, NOT_FOUND, None, ()) for n, _, _ in picked]
            cases_for = {n: c for n, _, c in picked}
        else:
            cases_for = None
        if keyword:
            tests = [t for t in tests if keyword in f"{rel}::{t.name}"]
        if not tests:
            continue
        if info.tree is not None:
            if marks is None:
                from ok.marks import Marks

                marks = Marks(root, _resource_mark)
            for t in tests:
                for d in t.unknown:
                    t.resources += marks.names(d, path, info.tree)
                info.has_resource = info.has_resource or bool(t.resources)
        module_in_conftest, conftest_fixtures, resource_in_conftest = conftest_info(os.path.dirname(path))
        uses = set()
        if info.has_resource or resource_in_conftest:
            fixtures = {**conftest_fixtures, **info.fixtures}
            uses = {t.name for t in tests if _test_resources(t, fixtures)}
        if cases_for is None:
            items = [Item(path, t.name, t.lineno, rel) for t in tests]
        else:
            items = [Item(path, t.name, t.lineno, rel, cases_for[t.name]) for t in tests]
        if info.has_module_fixture or module_in_conftest:
            yield items, bool(uses)
        else:
            for item in items:
                yield item, item.name in uses
