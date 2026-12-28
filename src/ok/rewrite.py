"""Assert rewriting: tell the reader what the values were when an assert fails.

``assert f(x) == 3`` on its own raises a bare ``AssertionError``. ok rewrites
the ``assert`` statements in test files and ``conftest.py`` when it imports
them, so a failure reads::

    AssertionError: assert 2 == 3
     +  where 2 = f(1)

The message format matches pytest's, so suites that check pytest's assertion
text (Pydantic has a few) pass under ok too.

How it stays cheap:

* Only test files (``test_*.py``, ``*_test.py``) and ``conftest.py`` are
  rewritten. Library code and helper modules are imported as usual.
* Every value is evaluated exactly once, in the original order, and kept in a
  hidden local. The explanation is built only when the assert fails, so a
  passing assert costs a few extra local stores.
* The rewritten code is cached in ``__pycache__`` next to the normal ``.pyc``,
  under its own name (``test_x.cpython-313-ok-rw1.pyc``), so later runs skip
  parsing and rewriting. Python's ``-B`` / ``PYTHONDONTWRITEBYTECODE`` turns off
  writing the cache, as it does for normal bytecode.
* A file whose docstring contains ``OK_DONT_REWRITE`` (or
  ``PYTEST_DONT_REWRITE``) is left alone. ``ok --assert=plain`` turns
  rewriting off for the whole run.

ok does not re-evaluate a failed assert to explain it: pytest dropped that
("reinterpretation") in 3.0 because evaluating twice repeats side effects.

Rust candidate: none really. Parsing and compiling are CPython's own C code,
and the cache means they run once per edited file.
"""

from __future__ import annotations

import ast
import builtins
import difflib
import fnmatch
import importlib.abc
import importlib.machinery
import importlib.util
import marshal
import os
import sys
import types
from typing import Any

# Bump when the rewritten code changes shape, so stale caches are ignored.
REWRITE_VERSION = 1
CACHE_TAG = f"{sys.implementation.cache_tag}-ok-rw{REWRITE_VERSION}"
DEFAULT_PATTERNS = ("test_*.py", "*_test.py")
HELPERS = "@ok_rewrite"  # module-level name the rewritten code reads its helpers from
MAXSIZE = 240  # longest repr shown, same as pytest at default verbosity


def should_rewrite(filename: str, patterns=DEFAULT_PATTERNS) -> bool:
    base = os.path.basename(filename)
    return base == "conftest.py" or any(fnmatch.fnmatch(base, p) for p in patterns)


# --- importing -----------------------------------------------------------------------


class RewritingLoader(importlib.machinery.SourceFileLoader):
    """A source loader whose code has its asserts rewritten, cached under ok's own tag."""

    def get_code(self, fullname: str):
        path = self.get_filename(fullname)
        try:
            st = os.stat(path)
        except OSError:
            return super().get_code(fullname)
        pyc = _cache_path(path)
        code = _read_pyc(pyc, st)
        if code is not None:
            return code
        source = self.get_data(path)
        code = rewrite_source(source, path)
        if not sys.dont_write_bytecode:
            _write_pyc(pyc, code, st)
        return code


class RewriteFinder(importlib.abc.MetaPathFinder):
    """Hands test files and conftest.py found by normal imports to ``RewritingLoader``.

    Covers imports ok doesn't make itself: pytest-style package imports in
    ``--pytest-compat`` mode, and tests that import from other test modules.
    """

    def __init__(self, root: str, patterns=DEFAULT_PATTERNS):
        self.root = os.path.abspath(root)
        self.patterns = tuple(patterns)

    def find_spec(self, fullname, path=None, target=None):
        tail = fullname.rpartition(".")[2]
        if tail != "conftest" and not any(fnmatch.fnmatch(tail + ".py", p) for p in self.patterns):
            return None  # the common case: one string match, no file system work
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
            return None
        origin = spec.origin or ""
        if not origin.startswith(self.root) or not should_rewrite(origin, self.patterns):
            return None
        return importlib.util.spec_from_file_location(
            fullname,
            origin,
            loader=RewritingLoader(fullname, origin),
            submodule_search_locations=spec.submodule_search_locations,
        )


_installed: RewriteFinder | None = None


def install(root: str, patterns=DEFAULT_PATTERNS) -> RewriteFinder:
    """Put the finder first on ``sys.meta_path`` (once per process)."""
    global _installed
    if _installed is None:
        _installed = RewriteFinder(root, patterns)
        sys.meta_path.insert(0, _installed)
    return _installed


def _cache_path(path: str) -> str:
    directory, base = os.path.split(path)
    return os.path.join(directory, "__pycache__", f"{base[:-3]}.{CACHE_TAG}.pyc")


def _header(st: os.stat_result) -> bytes:
    return (
        importlib.util.MAGIC_NUMBER
        + (0).to_bytes(4, "little")
        + (int(st.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
        + (st.st_size & 0xFFFFFFFF).to_bytes(4, "little")
    )


def _read_pyc(pyc: str, st: os.stat_result):
    try:
        with open(pyc, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if data[:16] != _header(st):
        return None
    try:
        return marshal.loads(data[16:])
    except (EOFError, ValueError, TypeError):
        return None


def _write_pyc(pyc: str, code, st: os.stat_result) -> None:
    """Write atomically, so workers importing the same file at once never see half a file."""
    try:
        os.makedirs(os.path.dirname(pyc), exist_ok=True)
        tmp = f"{pyc}.{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(_header(st) + marshal.dumps(code))
        os.replace(tmp, pyc)
    except OSError:
        pass  # read-only tree: rewrite again next time


def rewrite_source(source: bytes, filename: str):
    if b"assert" not in source:
        return compile(source, filename, "exec", dont_inherit=True)  # nothing to rewrite: skip the Python-level AST
    tree = ast.parse(source, filename=filename)
    if not _dont_rewrite(tree):
        rewrite_tree(tree)
    return compile(tree, filename, "exec", dont_inherit=True)


def _dont_rewrite(tree: ast.Module) -> bool:
    doc = ast.get_docstring(tree, clean=False) or ""
    return "OK_DONT_REWRITE" in doc or "PYTEST_DONT_REWRITE" in doc


# --- the rewrite -----------------------------------------------------------------------


def rewrite_tree(tree: ast.Module) -> None:
    """Rewrite every assert in the module, at any depth, in place."""
    has_assert = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            has_assert = True
            break
    if not has_assert:
        return
    _rewrite_bodies(tree)
    # ``import ok.rewrite as @ok_rewrite`` after the docstring and __future__ imports.
    pos = 0
    body = tree.body
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
        if isinstance(body[0].value.value, str):
            pos = 1
    while pos < len(body) and isinstance(body[pos], ast.ImportFrom) and body[pos].module == "__future__":
        pos += 1
    lineno = body[pos].lineno if pos < len(body) else 1
    imp = ast.Import([ast.alias("ok.rewrite", HELPERS)])
    _set_location(imp, ast.Pass(lineno=lineno, col_offset=0, end_lineno=lineno, end_col_offset=0))
    body.insert(pos, imp)


_BODY_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")


def _rewrite_bodies(node: ast.AST) -> None:
    for field in _BODY_FIELDS:
        stmts = getattr(node, field, None)
        if not isinstance(stmts, list):
            continue
        new = []
        for stmt in stmts:
            if isinstance(stmt, ast.Assert):
                new.extend(_AssertRewriter(stmt).statements())
            else:
                _rewrite_bodies(stmt)
                new.append(stmt)
        setattr(node, field, new)


def _helper(name: str) -> ast.expr:
    return ast.Attribute(ast.Name(HELPERS, ast.Load()), name, ast.Load())


def _builtin_call(name: str) -> ast.Call:
    return ast.Call(ast.Attribute(_helper("builtins"), name, ast.Load()), [], [])


BINOP = {
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.FloorDiv: "//", ast.Mod: "%",
    ast.Pow: "**", ast.LShift: "<<", ast.RShift: ">>", ast.BitOr: "|", ast.BitXor: "^",
    ast.BitAnd: "&", ast.MatMult: "@",
}
UNARY = {ast.Not: "not %s", ast.Invert: "~%s", ast.USub: "-%s", ast.UAdd: "+%s"}
CMPOP = {
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
    ast.Is: "is", ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in",
}


class _AssertRewriter:
    """Turns one ``assert`` into statements.

    Each sub-expression that isn't a plain name or constant is evaluated once
    into a hidden local (``@ok_N``, a name Python code can't spell). The
    explanation is a template: one constant (nested tuples), so it adds almost
    nothing to compile. Only on failure, ``explain`` renders it from the frame's
    locals and globals. A temp that never ran (the right side of a false
    ``and``) is simply missing there, so it isn't shown.

    Template items: a ``str`` is literal text; ``("r", ref)`` is a value's repr;
    ``("name", id)`` a name (repr for locals and data, the name for globals
    such as functions); ``("cmp", op, left, right, parts)`` a comparison;
    ``("ran", sep, counter, alternatives)`` the operands of ``and``/``or`` that
    ran; ``("last", counter, alternatives)`` the false link of a chain. A ref is
    ``("t", temp)``, ``("n", name)`` or ``("k", constant)``. ``\\n{``, ``\\n}``
    and ``\\n~`` mark "where" lines, as in pytest.
    """

    def __init__(self, node: ast.Assert):
        self.node = node
        self.count = 0
        self.temps: list[str] = []
        self.stmts: list[ast.stmt] = []

    def temp(self) -> str:
        name = f"@ok_{self.count}"
        self.count += 1
        self.temps.append(name)
        return name

    def assign(self, value: ast.expr) -> tuple[ast.Name, tuple]:
        name = self.temp()
        self.stmts.append(ast.Assign([ast.Name(name, ast.Store())], value))
        return ast.Name(name, ast.Load()), ("t", name)

    def statements(self) -> list[ast.stmt]:
        node = self.node
        value, _ref, expl = self.visit(node.test)
        args = [ast.Constant(tuple(expl)), _builtin_call("locals"), _builtin_call("globals")]
        if node.msg is not None:
            args.append(node.msg)  # evaluated only on failure, as with a plain assert
        message = ast.Call(_helper("explain"), args, [])
        raise_ = ast.Raise(ast.Call(ast.Name("AssertionError", ast.Load()), [message], []))
        out = self.stmts + [ast.If(ast.UnaryOp(ast.Not(), value), [raise_], [])]
        if self.temps:
            # Drop references on the passing path, so values aren't kept alive.
            out.append(ast.Assign([ast.Name(t, ast.Store()) for t in self.temps], ast.Constant(None)))
        for stmt in out:
            _set_location(stmt, node)
        return out

    # Each visit returns (expression for the value, ref to the value, explanation items).

    def visit(self, node: ast.expr):
        method = getattr(self, "visit_" + type(node).__name__, None)
        if method is not None:
            return method(node)
        return self.generic(node)

    def generic(self, node: ast.expr):
        res, ref = self.assign(node)
        return res, ref, (("r", ref),)

    def visit_Name(self, node: ast.Name):
        if not isinstance(node.ctx, ast.Load):
            return self.generic(node)
        return node, ("n", node.id), (("name", node.id),)

    def visit_Constant(self, node: ast.Constant):
        ref = ("k", node.value)
        return node, ref, (("r", ref),)  # repr'd on failure only

    def visit_Attribute(self, node: ast.Attribute):
        if not isinstance(node.ctx, ast.Load):
            return self.generic(node)
        value, _, value_expl = self.visit(node.value)
        res, ref = self.assign(ast.Attribute(value, node.attr, ast.Load()))
        r = ("r", ref)
        return res, ref, (r, "\n{", r, " = ", *value_expl, "." + node.attr, "\n}")

    def visit_Call(self, node: ast.Call):
        func, _, func_expl = self.visit(node.func)
        args, arg_expls = [], []
        for a in node.args:
            if isinstance(a, ast.Starred):
                v, _, e = self.visit(a.value)
                args.append(ast.Starred(v, ast.Load()))
                arg_expls.append(("*", *e))
            else:
                v, _, e = self.visit(a)
                args.append(v)
                arg_expls.append(e)
        keywords = []
        for kw in node.keywords:
            v, _, e = self.visit(kw.value)
            keywords.append(ast.keyword(kw.arg, v))
            arg_expls.append((f"{kw.arg}=" if kw.arg else "**", *e))
        res, ref = self.assign(ast.Call(func, args, keywords))
        r = ("r", ref)
        call_expl: list = [*func_expl, "("]
        for i, e in enumerate(arg_expls):
            if i:
                call_expl.append(", ")
            call_expl.extend(e)
        call_expl.append(")")
        return res, ref, (r, "\n{", r, " = ", *call_expl, "\n}")

    def visit_UnaryOp(self, node: ast.UnaryOp):
        operand, _, expl = self.visit(node.operand)
        res, ref = self.assign(ast.UnaryOp(node.op, operand))
        before, _, after = UNARY[type(node.op)].partition("%s")
        return res, ref, (before, *expl, after)

    def visit_BinOp(self, node: ast.BinOp):
        left, _, lexpl = self.visit(node.left)
        right, _, rexpl = self.visit(node.right)
        res, ref = self.assign(ast.BinOp(left, node.op, right))
        return res, ref, ("(", *lexpl, f" {BINOP[type(node.op)]} ", *rexpl, ")")

    def visit_BoolOp(self, node: ast.BoolOp):
        """``a and b``: evaluate b only if a is true, and explain only what ran."""
        res = self.temp()
        ran = self.temp()  # how many operands were evaluated
        outer = current = self.stmts
        expls = []
        for i, operand in enumerate(node.values):
            self.stmts = current
            value, _, expl = self.visit(operand)
            current.append(ast.Assign([ast.Name(res, ast.Store())], value))
            current.append(ast.Assign([ast.Name(ran, ast.Store())], ast.Constant(i + 1)))
            expls.append(tuple(expl))
            if i < len(node.values) - 1:
                cond: ast.expr = ast.Name(res, ast.Load())
                if isinstance(node.op, ast.Or):
                    cond = ast.UnaryOp(ast.Not(), cond)
                inner: list[ast.stmt] = []
                current.append(ast.If(cond, inner, []))
                current = inner
        self.stmts = outer
        sep = " and " if isinstance(node.op, ast.And) else " or "
        return ast.Name(res, ast.Load()), ("t", res), ("(", ("ran", sep, ran, tuple(expls)), ")")

    def visit_Compare(self, node: ast.Compare):
        """Chains short-circuit like Python: ``a < b < c`` stops after a false link."""
        left, lref, lexpl = self.visit(node.left)
        if len(node.ops) == 1:
            right, rref, rexpl = self.visit(node.comparators[0])
            res, ref = self.assign(ast.Compare(left, node.ops, [right]))
            sym = CMPOP[type(node.ops[0])]
            return res, ref, (("cmp", sym, lref, rref, (*lexpl, f" {sym} ", *rexpl)),)
        # A chain: evaluate link by link, stop at the first false one; explain that one.
        res = self.temp()
        ran = self.temp()
        outer = current = self.stmts
        links = []
        for i, (op, comp) in enumerate(zip(node.ops, node.comparators)):
            self.stmts = current
            right, rref, rexpl = self.visit(comp)
            current.append(ast.Assign([ast.Name(res, ast.Store())], ast.Compare(left, [op], [right])))
            current.append(ast.Assign([ast.Name(ran, ast.Store())], ast.Constant(i + 1)))
            sym = CMPOP[type(op)]
            links.append((("cmp", sym, lref, rref, (*lexpl, f" {sym} ", *rexpl)),))
            if i < len(node.ops) - 1:
                inner: list[ast.stmt] = []
                current.append(ast.If(ast.Name(res, ast.Load()), inner, []))
                current = inner
            left, lref, lexpl = right, rref, rexpl
        self.stmts = outer
        return ast.Name(res, ast.Load()), ("t", res), (("last", ran, tuple(links)),)

    # Expressions with their own scope or evaluation rules are evaluated as a whole.
    visit_Lambda = visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = generic
    visit_Await = visit_Yield = visit_YieldFrom = visit_NamedExpr = visit_IfExp = generic
    visit_Starred = generic


def _set_location(node: ast.AST, like: ast.stmt) -> None:
    """Every new node points at the assert, so tracebacks show the assert line.

    Nodes from the original assert already have a location, and so does
    everything under them, so the walk stops there.
    """
    todo = [node]
    lineno, col, end_lineno, end_col = like.lineno, like.col_offset, like.end_lineno, like.end_col_offset
    while todo:
        n = todo.pop()
        if "lineno" in n._attributes:
            if getattr(n, "lineno", None) is not None:
                continue
            n.lineno, n.col_offset, n.end_lineno, n.end_col_offset = lineno, col, end_lineno, end_col
        for field in n._fields:
            value = getattr(n, field, None)
            if isinstance(value, ast.AST):
                todo.append(value)
            elif isinstance(value, list):
                todo.extend(v for v in value if isinstance(v, ast.AST))


# --- helpers the rewritten code calls (only on failure, apart from nothing) -------------


def saferepr(obj: Any, maxsize: int = MAXSIZE) -> str:
    if isinstance(obj, types.MethodType):
        return obj.__name__  # "m", not "<bound method Obj.m of <...>>", as pytest shows it
    try:
        text = repr(obj)
    except BaseException as e:  # noqa: BLE001 - a broken repr must not hide the failure
        try:
            exc = repr(e)
        except BaseException:  # noqa: BLE001
            exc = f"unpresentable exception ({type(e).__name__})"
        text = f"<[{exc} raised in repr()] {type(obj).__name__} object at 0x{id(obj):x}>"
    if len(text) > maxsize:
        i = max(0, (maxsize - 3) // 2)
        j = max(0, maxsize - 3 - i)
        text = text[:i] + "..." + text[len(text) - j :]
    return text.replace("\n", "\\n")


_saferepr = saferepr


_MISSING = object()


def explain(template: tuple, local_ns: dict, global_ns: dict, *msg) -> str:
    """Build the failure message: the assert's message (if any), then "assert ..." with "where" lines."""
    text = "".join(_render(template, local_ns, global_ns))
    if msg:
        text = format_assertmsg(msg[0]) + "\n>assert " + text
    else:
        text = "assert " + text
    return format_explanation(text)


def _lookup(ref: tuple, local_ns: dict, global_ns: dict) -> Any:
    kind, key = ref
    if kind == "k":
        return key
    if key in local_ns:
        return local_ns[key]
    if key in global_ns:
        return global_ns[key]
    return getattr(builtins, key, _MISSING)


def _render(items, local_ns, global_ns):
    for item in items:
        if isinstance(item, str):
            yield item
            continue
        kind = item[0]
        if kind == "r":
            yield saferepr(_lookup(item[1], local_ns, global_ns))
        elif kind == "name":
            name = item[1]
            value = _lookup(("n", name), local_ns, global_ns)
            yield saferepr(value) if name in local_ns or should_repr_global_name(value) else name
        elif kind == "cmp":
            _, op, lref, rref, parts = item
            default = "".join(_render(parts, local_ns, global_ns))
            yield reprcompare(op, _lookup(lref, local_ns, global_ns), _lookup(rref, local_ns, global_ns), default)
        elif kind == "ran":
            _, sep, counter, alternatives = item
            n = local_ns.get(counter, global_ns.get(counter, 1))
            yield sep.join("".join(_render(a, local_ns, global_ns)) for a in alternatives[:n])
        elif kind == "last":
            _, counter, alternatives = item
            n = local_ns.get(counter, global_ns.get(counter, 1))
            yield "".join(_render(alternatives[n - 1], local_ns, global_ns))


def should_repr_global_name(obj: Any) -> bool:
    if callable(obj):
        return False
    try:
        return not hasattr(obj, "__name__")
    except Exception:  # noqa: BLE001
        return True


def format_assertmsg(obj: Any) -> str:
    if isinstance(obj, str):
        return obj.replace("\n", "\n~")
    return saferepr(obj).replace("\\n", "\n~")


def reprcompare(op: str, left: Any, right: Any, default: str) -> str:
    """A detailed explanation for some comparisons (``==`` of strings, lists, dicts...)."""
    try:
        lines = _compare_detail(op, left, right)
    except Exception:  # noqa: BLE001 - explaining must never be the error
        lines = None
    if not lines:
        return default
    maxsize = (80 - 15 - len(op) - 2) // 2  # as pytest: 15 for the indent, a space each side of op
    summary = f"{saferepr(left, maxsize)} {op} {saferepr(right, maxsize)}"
    return "\n~".join([summary, "", *lines])


def _compare_detail(op: str, left: Any, right: Any) -> list[str] | None:
    if op == "==":
        if isinstance(left, str) and isinstance(right, str):
            return _diff_text(left, right)
        more = "Use -v to get more diff"
        if type(left) is type(right) and isinstance(left, (list, tuple)):
            return _diff_sequence(left, right) + [more]
        if isinstance(left, (set, frozenset)) and isinstance(right, (set, frozenset)):
            return _diff_set(left, right) + [more]
        if isinstance(left, dict) and isinstance(right, dict):
            return _diff_dict(left, right) + [more]
    elif op == "not in" and isinstance(left, str) and isinstance(right, str):
        return _notin_text(left, right)
    return None


def _diff_text(left: str, right: str) -> list[str]:
    """pytest's text diff at default verbosity, cut at 40 lines."""
    lines = []
    i = 0
    for i in range(min(len(left), len(right))):
        if left[i] != right[i]:
            break
    if i > 42:
        i -= 10  # keep some context
        lines.append(f"Skipping {i} identical leading characters in diff, use -v to show")
        left, right = left[i:], right[i:]
    if len(left) == len(right):
        for i in range(1, len(left) + 1):
            if left[-i] != right[-i]:
                break
        if i > 42:
            i -= 10
            lines.append(f"Skipping {i} identical trailing characters in diff, use -v to show")
            left, right = left[:-i], right[:-i]
    if left.isspace() or right.isspace():
        left, right = repr(left), repr(right)
        lines.append("Strings contain only whitespace, escaping them using repr()")
    # right is the expected text that left is compared against, as in pytest
    lines += [line.strip("\n") for line in difflib.ndiff(right.splitlines(True), left.splitlines(True))]
    return lines[:40] + (["...diff cut at 40 lines"] if len(lines) > 40 else [])


def _notin_text(term: str, text: str) -> list[str]:
    """Where ``term`` is in ``text``: the diff against ``text`` without it, as pytest shows it."""
    i = text.find(term)
    lines = [f"{saferepr(term, 42)} is contained here:"]
    for line in _diff_text(text, text[:i] + text[i + len(term):]):
        if line.startswith(("Skipping", "- ")):
            continue
        lines.append("  " + line[2:] if line.startswith("+ ") else line)
    return lines


def _diff_sequence(left, right) -> list[str]:
    for i, (a, b) in enumerate(zip(left, right)):
        if a != b:
            return [f"At index {i} diff: {saferepr(a)} != {saferepr(b)}"]
    if len(left) == len(right):
        return []
    side, longer, n = ("Left", left, len(right)) if len(left) > len(right) else ("Right", right, len(left))
    extra = len(longer) - n
    if extra == 1:
        return [f"{side} contains one more item: {saferepr(longer[n])}"]
    return [f"{side} contains {extra} more items, first extra item: {saferepr(longer[n])}"]


def _diff_set(left, right) -> list[str]:
    lines = []
    extra_left, extra_right = left - right, right - left
    if extra_left:
        lines.append("Extra items in the left set:")
        lines += [saferepr(x) for x in extra_left]
    if extra_right:
        lines.append("Extra items in the right set:")
        lines += [saferepr(x) for x in extra_right]
    return lines


def _diff_dict(left, right) -> list[str]:
    lines = []
    same = sum(1 for k in left if k in right and left[k] == right[k])
    if same:
        lines.append(f"Omitting {same} identical items, use -vv to show")
    diff = [k for k in left if k in right and left[k] != right[k]]
    if diff:
        lines.append("Differing items:")
        lines += [f"{{{saferepr(k)}: {saferepr(left[k])}}} != {{{saferepr(k)}: {saferepr(right[k])}}}" for k in diff]
    only_left = [k for k in left if k not in right]
    if only_left:
        lines.append(f"Left contains {len(only_left)} more item{'s' if len(only_left) > 1 else ''}:")
        lines += _pformat({k: left[k] for k in only_left})
    only_right = [k for k in right if k not in left]
    if only_right:
        lines.append(f"Right contains {len(only_right)} more item{'s' if len(only_right) > 1 else ''}:")
        lines += _pformat({k: right[k] for k in only_right})
    return lines


def _pformat(obj) -> list[str]:
    import pprint  # only when a dict comparison failed

    return pprint.pformat(obj).splitlines()


def format_explanation(explanation: str) -> str:
    """Turn the ``\\n{``, ``\\n}``, ``\\n~`` markers into indented "where" lines (pytest's format)."""
    raw = explanation.split("\n")
    lines = [raw[0]]
    for line in raw[1:]:
        if line and line[0] in "{}~>":
            lines.append(line)
        else:
            lines[-1] += "\\n" + line
    result = lines[:1]
    stack = [0]
    stackcnt = [0]
    for line in lines[1:]:
        if line.startswith("{"):
            s = "and   " if stackcnt[-1] else "where "
            stack.append(len(result))
            stackcnt[-1] += 1
            stackcnt.append(0)
            result.append(" +" + "  " * (len(stack) - 1) + s + line[1:])
        elif line.startswith("}"):
            stack.pop()
            stackcnt.pop()
            result[stack[-1]] += line[1:]
        else:
            stack[-1] += 1
            indent = len(stack) if line.startswith("~") else len(stack) - 1
            result.append("  " * indent + line[1:])
    return "\n".join(result)
