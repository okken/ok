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

    def __init__(self, name, lineno, node=None, resources=(), unknown=()):
        # The ast node is kept so argument names are read only when a resource is in play.
        self.name, self.lineno, self.node, self.resources = name, lineno, node, resources
        self.unknown = unknown  # decorators that may be a shared mark defined elsewhere (see marks.py)


class _FileInfo:
    """What discovery reads from one file: its tests, and the fixtures it defines.

    ``fixtures`` maps a fixture name to (argnames, resources), so discovery can
    follow which fixtures a test reaches without importing anything.
    """

    __slots__ = ("tests", "has_module_fixture", "fixtures", "has_resource", "tree", "ignored")

    def __init__(self, tests, has_module_fixture=False, fixtures=None, tree=None, ignored=()):
        self.tests = tests
        self.ignored = ignored  # what ok leaves out but pytest wouldn't; see Ignored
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
        return _FileInfo([_Test("<module>", getattr(e, "lineno", None) or 1)])
    tests = []
    fixtures = {}
    ignored = []
    pytest_names: dict[str, str] = {}  # what the file calls pytest, or things imported from it
    has_module_fixture = False
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if isinstance(node, ast.ClassDef):
                methods = _test_methods(node)
                if methods:
                    ignored.append((node.name, node.lineno, None, methods))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                pytest_names.update(_pytest_imports(node))
            else:
                ignored += [("pytestmark", node.lineno, _pytest_decorator(m, pytest_names) or "", [])
                            for m in _pytestmark(node)]
            continue
        test_resources: tuple[str, ...] = ()
        unknown = []
        for d in node.decorator_list:
            from_pytest = _pytest_decorator(d, pytest_names) if pytest_names else None
            if from_pytest:
                ignored.append((node.name, node.lineno, from_pytest, []))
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
    return _FileInfo(tests, has_module_fixture, fixtures, tree, ignored)


def _test_methods(node: ast.ClassDef) -> list[str]:
    """The tests pytest would run in a top-level class: ``Test*``, or a subclass of a ``...TestCase``."""
    if not node.name.startswith("Test") and not any((_call_name(b) or "").endswith("TestCase") for b in node.bases):
        return []
    return [n.name for n in node.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]


def _pytest_imports(node: ast.Import | ast.ImportFrom) -> dict[str, str]:
    """``{"pt": "pytest"}`` for ``import pytest as pt``, ``{"mark": "pytest.mark"}`` for ``from pytest import mark``."""
    if isinstance(node, ast.Import):
        return {a.asname or a.name: a.name for a in node.names if a.name == "pytest"}
    if node.module == "pytest":
        return {a.asname or a.name: f"pytest.{a.name}" for a in node.names}
    return {}


def _pytestmark(node: ast.stmt) -> list[ast.expr]:
    """The marks in ``pytestmark = ...``; [] for any other statement."""
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        targets = [node.target]
    else:
        return []
    if not any(getattr(t, "id", None) == "pytestmark" for t in targets):
        return []
    return node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]


def _pytest_decorator(decorator: ast.expr, pytest_names: dict[str, str]) -> str | None:
    """``pytest.fixture`` or ``pytest.mark.skip`` for a decorator that is one, whatever the file calls it."""
    expr = decorator.func if isinstance(decorator, ast.Call) else decorator
    attrs = []
    while isinstance(expr, ast.Attribute):
        attrs.append(expr.attr)
        expr = expr.value
    base = pytest_names.get(getattr(expr, "id", ""))
    dotted = ".".join([base, *reversed(attrs)]) if base else ""
    return dotted if dotted == "pytest.fixture" or dotted.startswith("pytest.mark.") else None


class Ignored:
    """What a run or a listing left out, or ran without, that pytest would have used.

    A test class whose tests never run looks just like a passing suite, so
    these are shown as warnings. ``found`` maps (path, line, message) to None:
    a dict, so a conftest.py that several directories share is there once.

    What one file has is a list of (name, line, decorator, tests): a test
    class (decorator None) with its tests, a function with a pytest
    decorator, or ``pytestmark`` with one of its marks ("" if it can't be
    read). For an imported fixture, ``tests`` are those that use it.
    """

    def __init__(self) -> None:
        self.found: dict[tuple[str, int, str], None] = {}
        self._imports = None  # a marks.Marks, made when a test first needs it
        self._scans: dict[str, _FileInfo] = {}

    def imported(self, root: str, path: str, info: _FileInfo, tests: list[_Test], conftests: _Conftests) -> list:
        """(file, entries) for the pytest fixtures ``tests`` use that ``path`` or a conftest.py imports.

        Imports are followed only for an argument that no fixture discovery
        has seen provides, so most suites never pay for reading more files.
        """
        users: dict[str, list[str]] = {}
        for test in tests:
            if test.node is None:
                continue
            seen = _param_names(test.node) | {"tmp_path", "check"}
            todo = list(_argnames(test.node))
            while todo:
                name = todo.pop()
                if name in seen:
                    continue
                seen.add(name)
                fixture = info.fixtures.get(name) or conftests.fixtures.get(name)
                if fixture:
                    todo.extend(fixture[0])
                else:
                    users.setdefault(name, []).append(test.name)
        found = []
        for name, names in users.items():
            for source in [path, *reversed(conftests.paths)]:
                found += [(file, [(fixture, lineno, decorator, names)])
                          for file, fixture, lineno, decorator in self._pytest_fixture(root, source, name)]
        return found

    def _pytest_fixture(self, root: str, path: str, name: str) -> Iterator[tuple[str, str, int, str]]:
        """Where ``name``, imported by the file ``path``, is defined as a pytest fixture."""
        if self._imports is None:
            from ok.marks import Marks

            self._imports = Marks(root, _resource_mark)
        for file, original in self._imports.sources(path, name):
            if file not in self._scans:
                self._scans[file] = _scan(file)
            for fixture, lineno, decorator, _ in self._scans[file].ignored:
                if fixture == original and decorator == "pytest.fixture":
                    yield os.path.relpath(file, root), fixture, lineno, decorator

    def add(self, relpath: str, ignored, names, keyword: str | None = None, whole_file: bool = True) -> None:
        """Keep what matters to this run from one file's ``_FileInfo.ignored``.

        ``names`` are the tests of the file that were picked; for a
        conftest.py, those of the test file it applies to. A class counts
        unless ``-k`` or a test id left it out.
        """
        for name, lineno, decorator, tests in ignored:
            if decorator is None:
                if whole_file and (not keyword or any(keyword in f"{relpath}::{name}::{t}" for t in tests)):
                    message = f"test class {name} was not run: ok runs only top-level test functions"
                    self.found[relpath, lineno, message] = None
            elif name in names or (names and not name.startswith("test") and (not tests or names & set(tests))):
                what = f"@{decorator} on {name}"
                if name == "pytestmark":
                    what = f"pytestmark = {decorator}" if decorator else name
                message = f"{what} does nothing in ok"
                if decorator in _INSTEAD:
                    message += f"; use {_INSTEAD[decorator]}"
                self.found[relpath, lineno, message] = None


_INSTEAD = {
    "pytest.fixture": "@ok.fixture",
    "pytest.mark.parametrize": "@ok.parametrize",
    "pytest.mark.skip": "ok.skip() in the test",
    "pytest.mark.skipif": "ok.skip() in the test, or @ok.only_if",
    "pytest.mark.xfail": "@ok.xfail",
    "pytest.mark.usefixtures": "a test argument for each fixture",
}


def _resource_mark(expr: ast.expr) -> tuple[str, ...]:
    """The names in ``ok.resource("a", "b")``; () for any other expression."""
    if isinstance(expr, ast.Call) and _call_name(expr) == "resource":
        return tuple(_constant_name(a) for a in expr.args) or (UNKNOWN,)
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
    positional = a.args[: max(0, len(a.args) - len(a.defaults))]  # defaults can reach into positional-only args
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
    name = UNKNOWN if value is None else _constant_name(value)
    return default if name == UNKNOWN else name


def _constant_name(value: ast.expr) -> str:
    """The string ``value`` spells out, or UNKNOWN if it is anything else."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return UNKNOWN


def _fixture_resources(decorator: ast.expr) -> tuple[str, ...]:
    value = _keyword(decorator, "resource")
    if value is None or (isinstance(value, ast.Constant) and value.value is None):
        return ()
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        return tuple(_constant_name(v) for v in value.elts)
    return (_constant_name(value),)


def _is_module_fixture(decorator: ast.expr) -> bool:
    """True for ``@fixture(scope="module")`` or ``@ok.fixture(scope=...)`` with a scope we can't read."""
    value = _keyword(decorator, "scope")
    if value is None:
        return False
    if isinstance(value, ast.Constant):
        return value.value == "module"
    return True  # computed scope: assume module, so the module's tests stay together


def _selected(path: str, tests: list[_Test], select: dict | None) -> list[tuple[_Test, frozenset | None]]:
    """(test, case ids) for the tests of one file, keeping only those asked for by id.

    ``select`` maps an absolute file path to ``{test name: set of case ids or
    None}``; a file not in it runs whole. A name asked for that the file
    doesn't have still gets an entry (lineno ``NOT_FOUND``) so it is reported.
    """
    wanted = select.get(path) if select else None
    if wanted is None:
        return [(t, None) for t in tests]
    found = {t.name for t in tests}
    missing = [_Test(name, NOT_FOUND) for name in wanted if name not in found]
    # Tests run in file order, not the order asked.
    picked = [t for t in tests if t.name in wanted] + missing
    return [(t, None if wanted[t.name] is None else frozenset(wanted[t.name])) for t in picked]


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


def conftests_between(root: str, directory: str) -> list[str]:
    """The conftest.py files that apply to test files in ``directory``: the root's first, the closest last."""
    found = []
    d = directory
    while True:
        candidate = os.path.join(d, "conftest.py")
        if os.path.isfile(candidate):
            found.append(candidate)
        if d == root or os.path.dirname(d) == d or not d.startswith(root):
            break
        d = os.path.dirname(d)
    return found[::-1]


class _Conftests:
    """What the conftest.py files that apply to one directory define, taken together."""

    __slots__ = ("paths", "has_module_fixture", "fixtures", "has_resource", "ignored")

    def __init__(self, root: str, directory: str):
        self.paths = conftests_between(root, directory)
        infos = [_scan(c) for c in self.paths]
        # pytestmark in a conftest.py does nothing in pytest either.
        self.ignored = [(os.path.relpath(c, root), [e for e in i.ignored if e[0] != "pytestmark"])
                        for c, i in zip(self.paths, infos) if i.ignored]
        self.has_module_fixture = any(i.has_module_fixture for i in infos)
        self.has_resource = any(i.has_resource for i in infos)
        self.fixtures: dict[str, tuple] = {}
        for info in infos:
            self.fixtures.update(info.fixtures)  # the closest definition wins


def iter_items(
    paths: list[str], keyword: str | None = None, root: str | None = None, select: dict | None = None,
    ignored: Ignored | None = None,
) -> Iterator[Item]:
    root = os.path.abspath(root or os.getcwd())
    by_dir: dict[str, _Conftests] = {}
    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        info = _scan(path)
        picked = [(test, Item(path, test.name, test.lineno, rel, cases))
                  for test, cases in _selected(path, info.tests, select)]
        picked = [(test, item) for test, item in picked if not keyword or keyword in item.nodeid]
        if ignored is not None:
            names = {test.name for test, _ in picked}
            if info.ignored:
                ignored.add(rel, info.ignored, names, keyword, not select or path not in select)
            directory = os.path.dirname(path)
            if directory not in by_dir:
                by_dir[directory] = _Conftests(root, directory)
            conftests = by_dir[directory]
            for file, found in conftests.ignored + ignored.imported(root, path, info, [t for t, _ in picked], conftests):
                ignored.add(file, found, names, whole_file=False)
        yield from (item for _, item in picked)


def iter_batches(
    paths: list[str], keyword: str | None = None, root: str | None = None, select: dict | None = None,
    ignored: Ignored | None = None,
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
    ``ignored`` collects what those files have that ok doesn't use; see ``Ignored``.
    """
    root = os.path.abspath(root or os.getcwd())
    by_dir: dict[str, _Conftests] = {}  # a stat per file and directory above it would add up
    marks = None

    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        info = _scan(path)
        picked = []
        for test, cases in _selected(path, info.tests, select):
            item = Item(path, test.name, test.lineno, rel, cases)
            if not keyword or keyword in item.nodeid:
                picked.append((test, item))
        names = {item.name for _, item in picked}
        if ignored is not None and info.ignored:
            ignored.add(rel, info.ignored, names, keyword, not select or path not in select)
        if not picked:
            continue
        if info.tree is not None:
            if marks is None:
                from ok.marks import Marks

                marks = Marks(root, _resource_mark)
            for test, _ in picked:
                for d in test.unknown:
                    test.resources += marks.names(d, path, info.tree)
                info.has_resource = info.has_resource or bool(test.resources)
        directory = os.path.dirname(path)
        if directory not in by_dir:
            by_dir[directory] = _Conftests(root, directory)
        conftests = by_dir[directory]
        if ignored is not None:
            for file, found in conftests.ignored + ignored.imported(root, path, info, [t for t, _ in picked], conftests):
                ignored.add(file, found, names, whole_file=False)
        uses: set[str] = set()  # names of the tests that use a resource
        if info.has_resource or conftests.has_resource:
            fixtures = {**conftests.fixtures, **info.fixtures}
            uses = {test.name for test, _ in picked if _test_resources(test, fixtures)}
        if info.has_module_fixture or conftests.has_module_fixture:
            yield [item for _, item in picked], bool(uses)
        else:
            for _, item in picked:
                yield item, item.name in uses
