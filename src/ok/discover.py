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
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Iterator

SKIP_DIRS = {"__pycache__", "node_modules", "venv", "build", "dist", "site-packages"}
FILE_PATTERNS = ("test_*.py", "*_test.py")


class Item:
    """One test function to run. Plain data, so it pickles cheaply to workers."""

    __slots__ = ("path", "name", "lineno", "relpath")

    def __init__(self, path: str, name: str, lineno: int, relpath: str):
        self.path = path  # absolute path of the test file
        self.name = name  # function name
        self.lineno = lineno
        self.relpath = relpath  # path shown to the user

    def __repr__(self) -> str:
        return f"Item({self.nodeid!r})"

    @property
    def nodeid(self) -> str:
        return f"{self.relpath}::{self.name}"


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
    return _scan(path)[0]


def _scan(path: str) -> tuple[list[tuple[str, int]], bool]:
    """Parse a file once: its top-level tests, and whether it may define a module fixture."""
    with open(path, "rb") as f:
        source = f.read()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as e:
        # Let the worker hit the error on import, so it is reported like any other.
        return [("<module>", e.lineno or 1)], False
    funcs = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    tests = [(node.name, node.lineno) for node in funcs if node.name.startswith("test")]
    return tests, any(_is_module_fixture(d) for node in funcs for d in node.decorator_list)


def _is_module_fixture(decorator: ast.expr) -> bool:
    """True for ``@fixture(scope="module")`` or ``@ok.fixture(scope=...)`` with a scope we can't read."""
    if not isinstance(decorator, ast.Call):
        return False
    func = decorator.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name != "fixture":
        return False
    for kw in decorator.keywords:
        if kw.arg == "scope":
            if isinstance(kw.value, ast.Constant):
                return kw.value.value == "module"
            return True  # computed scope: assume module, so the module's tests stay together
    return False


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


def iter_items(paths: list[str], keyword: str | None = None, root: str | None = None) -> Iterator[Item]:
    root = root or os.getcwd()
    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        for name, lineno in scan_file(path):
            item = Item(path, name, lineno, rel)
            if keyword and keyword not in item.nodeid:
                continue
            yield item


def iter_batches(
    paths: list[str], keyword: str | None = None, root: str | None = None
) -> Iterator[Item | list[Item]]:
    """Yield work for workers: a whole file (a list) when it may use a module fixture, else single items.

    A module fixture is cached per worker, so a file whose tests are spread over
    several workers would set it up once on each. Keeping such a file on one
    worker makes it run once per module. Files without one are split up, so one
    big file can still use every worker.
    """
    root = os.path.abspath(root or os.getcwd())
    by_dir: dict[str, bool] = {}  # does a conftest.py for this directory define a module fixture?

    def conftests_have_module_fixture(directory: str) -> bool:
        # Cached per directory: a stat per file in a feeder thread costs GIL switches.
        if directory not in by_dir:
            by_dir[directory] = any(_scan(c)[1] for c in _conftests_between(root, directory))
        return by_dir[directory]

    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        tests, has_module_fixture = _scan(path)
        items = [Item(path, name, lineno, rel) for name, lineno in tests]
        if keyword:
            items = [i for i in items if keyword in i.nodeid]
        if not items:
            continue
        if has_module_fixture or conftests_have_module_fixture(os.path.dirname(path)):
            yield items
        else:
            yield from items
