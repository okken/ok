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


def _call(name: str, *args: ast.expr) -> ast.Call:
    return ast.Call(_helper(name), list(args), [])


def _s(text: str) -> ast.Constant:
    return ast.Constant(text)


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

    Each sub-expression is evaluated once into a hidden local (``@ok_N``, a
    name Python code can't spell). The explanation is a list of string parts:
    constants plus expressions over those locals, joined only on failure.
    Markers follow pytest: ``\\n{`` opens a "where" line, ``\\n}`` closes it,
    ``\\n~`` continues one.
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

    def assign(self, value: ast.expr) -> ast.Name:
        name = self.temp()
        self.stmts.append(ast.Assign([ast.Name(name, ast.Store())], value))
        return ast.Name(name, ast.Load())

    def statements(self) -> list[ast.stmt]:
        node = self.node
        value, expl = self.visit(node.test)
        parts: list[ast.expr] = []
        if node.msg is not None:
            # The message is evaluated only on failure, like a plain assert.
            parts.append(_call("format_assertmsg", node.msg))
            parts.append(_s("\n>assert "))
        else:
            parts.append(_s("assert "))
        parts.extend(expl)
        joined = ast.Call(ast.Attribute(_s(""), "join", ast.Load()), [ast.List(parts, ast.Load())], [])
        raise_ = ast.Raise(ast.Call(ast.Name("AssertionError", ast.Load()), [_call("format_explanation", joined)], []))
        fail = ast.If(ast.UnaryOp(ast.Not(), value), [raise_], [])
        out = self.stmts + [fail]
        if self.temps:
            # Drop references on the passing path, so values aren't kept alive.
            out.append(ast.Assign([ast.Name(t, ast.Store()) for t in self.temps], ast.Constant(None)))
        for stmt in out:
            _set_location(stmt, node)
        return out

    # Each visit returns (expression for the value, explanation parts).

    def visit(self, node: ast.expr) -> tuple[ast.expr, list[ast.expr]]:
        method = getattr(self, "visit_" + type(node).__name__, None)
        if method is not None:
            return method(node)
        return self.generic(node)

    def generic(self, node: ast.expr):
        res = self.assign(node)
        return res, [_call("saferepr", res)]

    def visit_Name(self, node: ast.Name):
        # Show the value for locals and plain data; show the name for functions,
        # classes and modules that come from globals. Same rule as pytest.
        res = node
        shown = ast.IfExp(
            ast.BoolOp(
                ast.Or(),
                [
                    ast.Compare(_s(node.id), [ast.In()], [ast.Call(ast.Name("locals", ast.Load()), [], [])]),
                    _call("should_repr_global_name", res),
                ],
            ),
            _call("saferepr", res),
            _s(node.id),
        )
        return res, [shown]

    def visit_Constant(self, node: ast.Constant):
        return node, [_s(_saferepr(node.value))]

    def visit_Attribute(self, node: ast.Attribute):
        if not isinstance(node.ctx, ast.Load):
            return self.generic(node)
        value, value_expl = self.visit(node.value)
        res = self.assign(ast.Attribute(value, node.attr, ast.Load()))
        r = _call("saferepr", res)
        return res, [r, _s("\n{"), r, _s(" = "), *value_expl, _s("." + node.attr), _s("\n}")]

    def visit_Call(self, node: ast.Call):
        func, func_expl = self.visit(node.func)
        args, arg_expls = [], []
        for a in node.args:
            if isinstance(a, ast.Starred):
                v, e = self.visit(a.value)
                args.append(ast.Starred(v, ast.Load()))
                arg_expls.append([_s("*"), *e])
            else:
                v, e = self.visit(a)
                args.append(v)
                arg_expls.append(e)
        keywords = []
        for kw in node.keywords:
            v, e = self.visit(kw.value)
            keywords.append(ast.keyword(kw.arg, v))
            arg_expls.append([_s(f"{kw.arg}=" if kw.arg else "**"), *e])
        res = self.assign(ast.Call(func, args, keywords))
        r = _call("saferepr", res)
        call_expl: list[ast.expr] = [*func_expl, _s("(")]
        for i, e in enumerate(arg_expls):
            if i:
                call_expl.append(_s(", "))
            call_expl.extend(e)
        call_expl.append(_s(")"))
        return res, [r, _s("\n{"), r, _s(" = "), *call_expl, _s("\n}")]

    def visit_Starred(self, node: ast.Starred):
        value, expl = self.visit(node.value)
        return ast.Starred(value, ast.Load()), [_s("*"), *expl]

    def visit_UnaryOp(self, node: ast.UnaryOp):
        operand, expl = self.visit(node.operand)
        res = self.assign(ast.UnaryOp(node.op, operand))
        before, _, after = UNARY[type(node.op)].partition("%s")
        return res, [_s(before), *expl, _s(after)]

    def visit_BinOp(self, node: ast.BinOp):
        left, lexpl = self.visit(node.left)
        right, rexpl = self.visit(node.right)
        res = self.assign(ast.BinOp(left, node.op, right))
        return res, [_s("("), *lexpl, _s(f" {BINOP[type(node.op)]} "), *rexpl, _s(")")]

    def visit_BoolOp(self, node: ast.BoolOp):
        """``a and b``: evaluate b only if a is true, and explain only what ran."""
        res = self.temp()
        ran = self.temp()  # how many operands were evaluated
        outer = self.stmts
        expls = []
        current = outer
        for i, operand in enumerate(node.values):
            self.stmts = current
            value, expl = self.visit(operand)
            self.stmts.append(ast.Assign([ast.Name(res, ast.Store())], value))
            self.stmts.append(ast.Assign([ast.Name(ran, ast.Store())], ast.Constant(i + 1)))
            expls.append(expl)
            if i < len(node.values) - 1:
                cond: ast.expr = ast.Name(res, ast.Load())
                if isinstance(node.op, ast.Or):
                    cond = ast.UnaryOp(ast.Not(), cond)
                inner: list[ast.stmt] = []
                self.stmts.append(ast.If(cond, inner, []))
                current = inner
        self.stmts = outer
        sep = " and " if isinstance(node.op, ast.And) else " or "
        # On failure: join the explanations of the operands that ran.
        items = []
        for i, expl in enumerate(expls):
            joined = ast.Call(ast.Attribute(_s(""), "join", ast.Load()), [ast.List(expl, ast.Load())], [])
            if i == 0:
                items.append(joined)
            else:
                ok = ast.Compare(ast.Name(ran, ast.Load()), [ast.Gt()], [ast.Constant(i)])
                items.append(ast.IfExp(ok, joined, ast.Constant(None)))
        return ast.Name(res, ast.Load()), [_s("("), _call("join_ran", _s(sep), ast.List(items, ast.Load())), _s(")")]

    def visit_Compare(self, node: ast.Compare):
        """Chains short-circuit like Python: ``a < b < c`` stops after a false link."""
        left, lexpl = self.visit(node.left)
        if len(node.ops) == 1:
            right, rexpl = self.visit(node.comparators[0])
            res = self.assign(ast.Compare(left, node.ops, [right]))
            sym = CMPOP[type(node.ops[0])]
            default = ast.Call(
                ast.Attribute(_s(""), "join", ast.Load()), [ast.List([*lexpl, _s(f" {sym} "), *rexpl], ast.Load())], []
            )
            return res, [_call("reprcompare", _s(sym), left, right, default)]
        # A chain: evaluate link by link, stop at the first false one.
        res = self.temp()
        ran = self.temp()
        outer = self.stmts
        current = outer
        links = []
        for i, (op, comp) in enumerate(zip(node.ops, node.comparators)):
            self.stmts = current
            right, rexpl = self.visit(comp)
            link = ast.Compare(left, [op], [right])
            self.stmts.append(ast.Assign([ast.Name(res, ast.Store())], link))
            self.stmts.append(ast.Assign([ast.Name(ran, ast.Store())], ast.Constant(i + 1)))
            sym = CMPOP[type(op)]
            default = ast.Call(
                ast.Attribute(_s(""), "join", ast.Load()), [ast.List([*lexpl, _s(f" {sym} "), *rexpl], ast.Load())], []
            )
            text = _call("reprcompare", _s(sym), left, right, default)
            links.append(text if i == 0 else ast.IfExp(
                ast.Compare(ast.Name(ran, ast.Load()), [ast.Gt()], [ast.Constant(i)]), text, ast.Constant(None)
            ))
            if i < len(node.ops) - 1:
                inner: list[ast.stmt] = []
                self.stmts.append(ast.If(ast.Name(res, ast.Load()), inner, []))
                current = inner
            left, lexpl = right, rexpl
        self.stmts = outer
        # Like pytest, explain only the last link that ran (the false one).
        return ast.Name(res, ast.Load()), [_call("last_ran", ast.List(links, ast.Load()))]

    # Expressions with their own scope or evaluation rules are evaluated as a whole.
    visit_Lambda = visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = generic
    visit_Await = visit_Yield = visit_YieldFrom = visit_NamedExpr = visit_IfExp = generic


def _set_location(stmt: ast.stmt, like: ast.stmt) -> None:
    """Every new node points at the assert, so tracebacks show the assert line."""
    for n in ast.walk(stmt):
        if "lineno" in n._attributes:
            if getattr(n, "lineno", None) is None:
                n.lineno = like.lineno
                n.col_offset = like.col_offset
            if getattr(n, "end_lineno", None) is None:
                n.end_lineno = like.end_lineno
                n.end_col_offset = like.end_col_offset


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


def join_ran(sep: str, parts: list) -> str:
    return sep.join(p for p in parts if p is not None)


def last_ran(parts: list) -> str:
    return [p for p in parts if p is not None][-1]


def reprcompare(op: str, left: Any, right: Any, default: str) -> str:
    """A detailed explanation for some comparisons (``==`` of strings, lists, dicts...)."""
    try:
        lines = _compare_detail(op, left, right)
    except Exception:  # noqa: BLE001 - explaining must never be the error
        lines = None
    if not lines:
        return default
    summary = f"{saferepr(left, 120)} {op} {saferepr(right, 120)}"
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
        i = right.find(left)
        return [f"{saferepr(left)} is contained here:", f"  {saferepr(right)}", "  " + " " * (i + 1) + "^" * len(saferepr(left)[1:-1])]
    return None


def _diff_text(left: str, right: str) -> list[str]:
    lines = [line.rstrip("\n") for line in difflib.ndiff(right.splitlines(True), left.splitlines(True))]
    return lines[:40] + (["...diff cut at 40 lines"] if len(lines) > 40 else [])


def _diff_sequence(left, right) -> list[str]:
    for i, (a, b) in enumerate(zip(left, right)):
        if a != b:
            return [f"At index {i} diff: {saferepr(a)} != {saferepr(b)}"]
    if len(left) > len(right):
        return [f"Left contains {len(left) - len(right)} more items, first extra item: {saferepr(left[len(right)])}"]
    if len(right) > len(left):
        return [f"Right contains {len(right) - len(left)} more items, first extra item: {saferepr(right[len(left)])}"]
    return []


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
        lines += [f"{{{saferepr(k)}: {saferepr(left[k])}}}" for k in only_left]
    only_right = [k for k in right if k not in left]
    if only_right:
        lines.append(f"Right contains {len(only_right)} more item{'s' if len(only_right) > 1 else ''}:")
        lines += [f"{{{saferepr(k)}: {saferepr(right[k])}}}" for k in only_right]
    return lines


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
