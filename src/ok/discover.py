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
    with open(path, "rb") as f:
        source = f.read()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as e:
        # Let the worker hit the error on import, so it is reported like any other.
        return [("<module>", e.lineno or 1)]
    return [
        (node.name, node.lineno)
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")
    ]


def iter_items(paths: list[str], keyword: str | None = None, root: str | None = None) -> Iterator[Item]:
    root = root or os.getcwd()
    for path in iter_test_files(paths):
        rel = os.path.relpath(path, root)
        for name, lineno in scan_file(path):
            item = Item(path, name, lineno, rel)
            if keyword and keyword not in item.nodeid:
                continue
            yield item
