"""Find marks that are defined once and shared, without importing anything.

    # marks.py
    workdir = ok.resource("workdir")

    # test_config.py
    from marks import workdir

    @workdir
    def test_writes_config(): ...

Discovery has to know which tests share a resource before a worker imports
them. When a test has a decorator it doesn't recognize, ``Marks`` looks up
where that name was assigned, through imports of the project's own files,
parsing each file at most once. It gives up quietly on anything else (a name
that is computed, an installed package).

``Marks.sources`` follows imports the same way for a fixture, so ok can warn
when a test uses one that was made with pytest.

Only runs that meet such a decorator, or a test argument that no fixture in
sight provides, import this module.
"""

from __future__ import annotations

import ast
import os

TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing import Callable, Iterator


def dotted(expr: ast.expr) -> list[str] | None:
    """``["a", "b"]`` for the expression ``a.b``; None for anything but names and dots."""
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if not isinstance(expr, ast.Name):
        return None
    parts.append(expr.id)
    return parts[::-1]


class Marks:
    """``names(expr, path)``: the resource names a mark expression in ``path`` stands for.

    ``read`` recognizes a mark written out in full, such as
    ``ok.resource("db")``: it returns its names, or () if ``expr`` isn't one.
    ``extra`` holds directories to look for modules in besides those between
    the importing file and ``root``.
    """

    def __init__(self, root: str, read: Callable[[ast.expr], tuple[str, ...]], extra: tuple[str, ...] = ()):
        self.root = os.path.abspath(root)
        self.read = read
        self.extra = extra
        self._bindings: dict[str, tuple[dict, list]] = {}
        self._found: dict[tuple[str, str], str | None] = {}

    def names(self, expr: ast.expr, path: str, tree: ast.Module | None = None) -> tuple[str, ...]:
        """``tree`` is ``path`` already parsed, if the caller has it."""
        if tree is not None and path not in self._bindings:
            self._bindings[path] = _module_bindings(tree)
        return self._names(expr, path, set())

    def sources(self, path: str, name: str) -> Iterator[tuple[str, str]]:
        """(file, name there) for each project file that ``name`` in ``path`` may be imported from."""
        todo = [(path, name)]
        seen = set()
        while todo:
            here = todo.pop(0)
            if here in seen:  # files that import each other
                continue
            seen.add(here)
            source, name = here
            bindings, stars = self._read_bindings(source)
            bound = bindings.get(name)
            if bound is None:
                froms = [(level, module, name) for level, module in reversed(stars)]
            else:
                froms = [bound[1:]] if bound[0] == "from" else []
            for level, module, original in froms:
                file = self._find(source, level, module)
                if file:
                    todo.append((file, original))
                    yield file, original

    def _names(self, expr: ast.expr, path: str, seen: set) -> tuple[str, ...]:
        direct = self.read(expr)
        if direct:
            return direct
        if isinstance(expr, (ast.List, ast.Tuple)):  # pytestmark = [a, b]
            return tuple(n for e in expr.elts for n in self._names(e, path, seen))
        parts = dotted(expr)
        return self._lookup(path, parts, seen) if parts else ()

    def _lookup(self, path: str | None, parts: list[str], seen: set) -> tuple[str, ...]:
        """Follow the name ``parts`` (split at the dots) as seen from inside the file ``path``."""
        key = (path, tuple(parts))
        if path is None or key in seen:
            return ()
        seen.add(key)
        bindings, stars = self._read_bindings(path)
        bound = bindings.get(parts[0])
        if bound is None:
            for level, module in reversed(stars):  # from x import *
                names = self._lookup(self._find(path, level, module), parts, seen)
                if names:
                    return names
            return ()
        kind, *what = bound
        if kind == "value":
            return self._names(what[0], path, seen) if len(parts) == 1 else ()
        if kind == "from":  # from module import name
            level, module, name = what
            names = self._lookup(self._find(path, level, module), [name, *parts[1:]], seen)
            if names or len(parts) == 1:
                return names
            return self._lookup(self._find(path, level, f"{module}.{name}" if module else name), parts[1:], seen)
        if kind == "module":  # import a.b as m
            return self._lookup(self._find(path, 0, what[0]), parts[1:], seen) if len(parts) > 1 else ()
        for end in range(len(parts) - 1, 0, -1):  # import a.b, used as a.b.name
            found = self._find(path, 0, ".".join(parts[:end]))
            if found:
                return self._lookup(found, parts[end:], seen)
        return ()

    def _read_bindings(self, path: str) -> tuple[dict, list]:
        found = self._bindings.get(path)
        if found is None:
            try:
                with open(path, "rb") as f:
                    found = _module_bindings(ast.parse(f.read(), filename=path))
            except (OSError, SyntaxError, ValueError):
                found = ({}, [])
            self._bindings[path] = found
        return found

    def _find(self, path: str, level: int, module: str) -> str | None:
        """The project's file for an import written in ``path``; None if it isn't one."""
        directory = os.path.dirname(path)
        if level:
            for _ in range(level - 1):
                directory = os.path.dirname(directory)
            return _module_file(directory, module)
        key = (directory, module)
        if key not in self._found:
            self._found[key] = next(
                (f for d in self._search_path(directory) if (f := _module_file(d, module))), None
            )
        return self._found[key]

    def _search_path(self, directory: str):
        """Closest directory first, as test files find the helpers next to them."""
        while True:
            yield directory
            parent = os.path.dirname(directory)
            if directory == self.root or parent == directory or not directory.startswith(self.root):
                break
            directory = parent
        yield from self.extra


def _module_file(directory: str, module: str) -> str | None:
    base = os.path.join(directory, *module.split(".")) if module else directory
    candidates = [os.path.join(base, "__init__.py")]
    if module:
        candidates.append(base + ".py")
    return next((c for c in candidates if os.path.isfile(c)), None)


def _module_bindings(tree: ast.Module) -> tuple[dict, list]:
    """What each module-level name is bound to (the last one wins), and the ``import *`` lines."""
    names: dict[str, tuple] = {}
    stars: list[tuple[int, str]] = []

    def visit(body):
        for node in body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names[target.id] = ("value", node.value)
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.value is not None:
                    names[node.target.id] = ("value", node.value)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        stars.append((node.level, node.module or ""))
                    else:
                        names[alias.asname or alias.name] = ("from", node.level, node.module or "", alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        names[alias.asname] = ("module", alias.name)
                    else:
                        names[alias.name.partition(".")[0]] = ("package",)
            elif isinstance(node, ast.If):
                visit(node.orelse)
                visit(node.body)
            elif isinstance(node, ast.Try):
                for handler in node.handlers:
                    visit(handler.body)
                visit(node.orelse)
                visit(node.body)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.pop(node.name, None)

    visit(tree.body)
    return names, stars
