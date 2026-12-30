"""pytest compatibility mode: ``ok --pytest-compat``.

Good enough to run many existing pytest suites unchanged, so ok can be checked
(and timed) against pytest on real projects. It is not a full pytest: there
are few hooks, little plugin support, and only the common marks.

What it understands:

* ``@pytest.fixture`` (scope, params, ids, autouse, name), fixtures in test
  classes, overriding a fixture of the same name, ``pytest_plugins``.
* ``request`` (param, node, config, addfinalizer, getfixturevalue, ...).
* ``Test*`` classes (a fresh instance per test), ``pytestmark``.
* marks: parametrize (with ``pytest.param``, ids, indirect), skip, skipif,
  xfail, usefixtures, filterwarnings, anyio.
* built-in fixtures: tmp_path, tmp_path_factory, monkeypatch, capsys,
  capfd, caplog, recwarn, pytestconfig; from plugins when installed:
  anyio_backend (anyio), mocker (pytest-mock), benchmark (pytest-benchmark,
  just calls the function once).
* ``filterwarnings`` from the ini file and marks, applied per test.
* pytest's "prepend" import mode, so ``tests`` packages and their relative
  imports work.

It uses pytest itself as a library for the parts tests call directly
(``pytest.raises``, ``approx``, ``MonkeyPatch``, parametrize ids), so pytest
must be installed. Discovery and running stay ok's: lazy, streaming, and
parallel.
"""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import importlib
import inspect
import io
import logging
import os
import sys
import time
import warnings
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Iterator

from ok.api import Skipped as OkSkipped
from ok.discover import SKIP_DIRS, Item, _call_name, _constant_name, _keyword, conftests_between
from ok.execute import (
    ERROR,
    FAILED,
    PASSED,
    SKIPPED,
    XFAILED,
    XPASSED,
    Executor,
    _format_exc,
    _maybe_capture,
    raise_if_interrupted,
)

SCOPES = ("function", "class", "module", "package", "session")
_HIGH_SCOPES = ("module", "class", "package")  # keep a file on one worker when it uses these
_NOTSET = object()

# --- ini file ----------------------------------------------------------------

LINELISTS = {
    "filterwarnings",
    "markers",
    "testpaths",
    "python_files",
    "python_classes",
    "python_functions",
    "norecursedirs",
    "usefixtures",
    "addopts",
    "pythonpath",
}
INI_DEFAULTS: dict[str, Any] = {
    "python_files": ["test_*.py", "*_test.py"],
    "python_classes": ["Test"],
    "python_functions": ["test"],
    "filterwarnings": [],
    "markers": [],
    "testpaths": [],
    "usefixtures": [],
    "addopts": [],
    "pythonpath": [],
    "norecursedirs": [],
    "xfail_strict": False,
    "strict_xfail": False,
    "strict": False,
    "empty_parameter_set_mark": "skip",
    "disable_test_id_escaping_and_forfeit_all_rights_to_community_support": False,
    "enable_assertion_pass_hook": False,
    "parametrize_long_str_id_strategy": "short",
    "strict_parametrization_ids": None,
    "anyio_mode": "strict",
    "mock_use_standalone_module": False,
    "mock_traceback_monkeypatch": True,
    "console_output_style": "progress",
    "log_level": None,
}


def find_ini(start: str) -> tuple[str, str | None, dict[str, Any]]:
    """Find pytest's config the way pytest does (roughly): the nearest file with a pytest section."""
    d = os.path.abspath(start)
    while True:
        for name in ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
            path = os.path.join(d, name)
            if os.path.isfile(path):
                ini = _read_ini(path)
                if ini is not None:
                    return d, path, ini
        parent = os.path.dirname(d)
        if parent == d:
            return os.path.abspath(start), None, {}
        d = parent


def _read_ini(path: str) -> dict[str, Any] | None:
    name = os.path.basename(path)
    if name == "pyproject.toml":
        import tomllib

        with open(path, "rb") as f:
            data = tomllib.load(f)
        section = data.get("tool", {}).get("pytest")
        if section is None:
            return None
        section = section.get("ini_options", section)
        return {k: v for k, v in section.items() if not isinstance(v, dict)}
    import configparser

    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path, encoding="utf-8")
    sect = "tool:pytest" if name == "setup.cfg" else "pytest"
    if not cp.has_section(sect):
        return {} if name in ("pytest.ini", ".pytest.ini") else None
    out: dict[str, Any] = {}
    for k, v in cp.items(sect):
        if k in LINELISTS:
            out[k] = [line.strip() for line in v.splitlines() if line.strip()]
        else:
            out[k] = v
    return out


def _ini_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return value.split() if "\n" not in value else [v.strip() for v in value.splitlines() if v.strip()]
    return list(value)


def _ini_names(ini: dict[str, Any], key: str) -> list[str]:
    """A list setting such as ``python_files``; pytest's default when the ini file has none."""
    return _ini_list(ini.get(key)) or INI_DEFAULTS[key]


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


# --- config ------------------------------------------------------------------


class _Stash(dict):
    """Stands in for ``config.stash``. Unknown keys give a harmless object."""

    def __missing__(self, key):
        value = SimpleNamespace(trace=lambda *a, **k: None, hook=None, mode="plain")
        self[key] = value
        return value


class _PluginManager:
    def has_plugin(self, name: str) -> bool:
        return False

    hasplugin = has_plugin

    def getplugin(self, name: str):
        return None

    def register(self, *args, **kwargs):
        return None

    def unregister(self, *args, **kwargs):
        return None

    def get_plugins(self):
        return set()

    def list_name_plugin(self):
        return []


class _Hooks:
    """``config.hook``: calls the few conftest hooks ok supports; first non-None result wins."""

    def __init__(self) -> None:
        self.impls: dict[str, list] = {}

    def register(self, module: ModuleType) -> None:
        for name in ("pytest_make_parametrize_id",):
            func = getattr(module, name, None)
            if callable(func):
                self.impls.setdefault(name, []).insert(0, func)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def call(**kwargs):
            for func in self.impls.get(name, ()):
                params = inspect.signature(func).parameters
                result = func(**{k: v for k, v in kwargs.items() if k in params})
                if result is not None:
                    return result
            return None

        return call


class Config:
    """The small part of ``pytest.Config`` that test code and fixtures tend to touch."""

    def __init__(self, rootdir: str, inipath: str | None, ini: dict[str, Any]):
        self.rootpath = Path(rootdir)
        self.rootdir = self.rootpath
        self.inipath = Path(inipath) if inipath else None
        self.inifile = self.inipath
        self._ini = dict(ini)
        self.option = SimpleNamespace(
            verbose=0,
            capture="fd",
            tbstyle="auto",
            keyword="",
            markexpr="",
            assertmode="plain",
            usepdb=False,
            basetemp=None,
            pythonwarnings=None,
            numprocesses=None,
        )
        self.known_args_namespace = self.option
        self.stash = _Stash()
        self.pluginmanager = _PluginManager()
        self.hook = _Hooks()
        self.load_plugins = lambda: None  # set by CompatExecutor: loads pytest11 plugins on demand
        self.invocation_params = SimpleNamespace(args=(), plugins=None, dir=Path(os.getcwd()))
        self.args: list[str] = []
        self._ok_parser = _Parser(self)

    def getoption(self, name: str, default: Any = _NOTSET, skip: bool = False) -> Any:
        dest = name.lstrip("-").replace("-", "_")
        if hasattr(self.option, dest):
            value = getattr(self.option, dest)
            if value is None and skip:
                _pytest_outcomes().skip(f"no {name!r} option found")
            return value
        if default is not _NOTSET:
            return default
        if self.load_plugins():  # maybe an installed plugin adds this option
            return self.getoption(name, default, skip)
        if skip:
            _pytest_outcomes().skip(f"no {name!r} option found")
        raise ValueError(f"no option named {name!r}")

    getvalue = getoption

    def getini(self, name: str) -> Any:
        if name in self._ini:
            value = self._ini[name]
        elif name in INI_DEFAULTS:
            value = INI_DEFAULTS[name]
        else:
            raise ValueError(f"unknown configuration value: {name!r}")
        if name in LINELISTS:
            return _ini_list(value)
        return value

    def addinivalue_line(self, name: str, line: str) -> None:
        self._ini[name] = _ini_list(self._ini.get(name, INI_DEFAULTS.get(name))) + [line]

    def issue_config_time_warning(self, warning: Warning, stacklevel: int) -> None:
        warnings.warn(warning, stacklevel=stacklevel + 1)

    def add_cleanup(self, func) -> None:
        pass

    # what ok decides from the ini file
    def strict_xfail(self) -> bool:
        return any(_truthy(self._ini.get(k)) for k in ("xfail_strict", "strict_xfail", "strict"))

    def run_conftest_addoption(self, module: ModuleType) -> None:
        hook = getattr(module, "pytest_addoption", None)
        if callable(hook):
            try:
                params = inspect.signature(hook).parameters
                kwargs = {k: v for k, v in (("parser", self._ok_parser), ("pluginmanager", self.pluginmanager)) if k in params}
                hook(**kwargs)
            except Exception:  # noqa: BLE001 - a missing option default is the worst case
                pass


class _Parser:
    """Collects option and ini defaults from ``pytest_addoption`` hooks."""

    def __init__(self, config: Config):
        self.config = config

    def addoption(self, *names: str, **kw: Any) -> None:
        dest = kw.get("dest") or next((n for n in names if n.startswith("--")), names[0]).lstrip("-").replace("-", "_")
        action = kw.get("action")
        if "default" in kw:
            default = kw["default"]
        elif action == "store_true":
            default = False
        elif action == "store_false":
            default = True
        elif action == "count":
            default = 0
        else:
            default = None
        if not hasattr(self.config.option, dest):
            setattr(self.config.option, dest, default)

    _addoption = addoption

    def addini(self, name: str, help: str = "", type: str | None = None, default: Any = None, **kw) -> None:
        if name not in self.config._ini and name not in INI_DEFAULTS:
            if default is None:
                default = [] if type in ("linelist", "args", "paths") else ("" if type in (None, "string") else default)
            self.config._ini[name] = default

    def getgroup(self, *args, **kwargs) -> _Parser:
        return self


# --- pytest pieces, imported only when needed ---------------------------------


def _pytest_outcomes():
    import _pytest.outcomes

    return _pytest.outcomes


def _outcome_kind(exc: BaseException) -> str | None:
    """Map pytest's (and ok's) control-flow exceptions to an outcome."""
    if isinstance(exc, OkSkipped):
        return SKIPPED
    mod = _pytest_outcomes()
    if isinstance(exc, mod.XFailed):
        return XFAILED
    if isinstance(exc, mod.Skipped):
        return SKIPPED
    if isinstance(exc, mod.Failed):
        return FAILED
    if isinstance(exc, mod.Exit):
        return "exit"
    return None


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """getattr that survives objects whose attributes raise (proxies like flask.request)."""
    try:
        return getattr(obj, name, default)
    except Exception:  # noqa: BLE001
        return default


# --- marks -------------------------------------------------------------------


def _norm_marks(raw: Any) -> list:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    out = []
    for m in raw:
        m = _attr(m, "mark", m)  # MarkDecorator -> Mark
        if _attr(m, "name") is not None and _attr(m, "args") is not None and _attr(m, "kwargs") is not None:
            out.append(m)
    return out


def _func_marks(func) -> list:
    return _norm_marks(_attr(func, "pytestmark"))


def _class_marks(cls) -> list:
    marks: list = []
    for klass in reversed(cls.__mro__):
        marks += _norm_marks(klass.__dict__.get("pytestmark"))
    return marks


def _mark_conditions(mark) -> list:
    """The conditions of a skipif or xfail mark, by position or as ``condition=``; [] when it has none."""
    return list(mark.args) or ([mark.kwargs["condition"]] if "condition" in mark.kwargs else [])


class _Parametrize:
    """One parametrize mark. Its arguments are named here so Python matches them up, however they were passed."""

    def __init__(self, argnames, argvalues, *_, indirect=False, ids=None, **_kwargs):
        from _pytest.mark.structures import ParameterSet

        self.argnames = argnames
        self.argvalues = argvalues
        self.ids = ids
        self.names: list[str] = list(ParameterSet._parse_parametrize_args(argnames, ())[0])
        #: The names whose values go to a fixture.
        self.indirect = set(self.names) if indirect is True else set(indirect or ())


# --- fixtures ----------------------------------------------------------------


class Fix:
    """One fixture definition, pytest or ok style."""

    __slots__ = ("name", "func", "scope", "params", "ids", "autouse", "origin", "argnames", "is_async", "in_class")

    def __init__(self, name, func, scope="function", params=None, ids=None, autouse=False, origin="", in_class=False):
        self.name = name
        self.in_class = in_class  # a method: bound to the test's instance at setup
        self.func = func
        self.scope = scope if scope in SCOPES else ("session" if callable(scope) else "function")
        self.params = list(params) if params is not None else None
        self.ids = ids
        self.autouse = autouse
        self.origin = origin
        if isinstance(func, staticmethod):
            self.func = func = func.__func__
            self.in_class = in_class = False
        raw = func.__func__ if isinstance(func, classmethod) else func
        self.argnames = _argnames(raw)[1:] if in_class else _argnames(raw)
        self.is_async = inspect.iscoroutinefunction(raw) or inspect.isasyncgenfunction(raw)

    def __repr__(self) -> str:
        return f"<fixture {self.name} scope={self.scope} from {self.origin}>"


def _argnames(func) -> list[str]:
    """Arguments without defaults, like pytest's getfuncargnames (minus mock.patch arguments)."""
    try:
        params = list(inspect.signature(func).parameters.values())
    except (TypeError, ValueError):
        return []
    names = [
        p.name
        for p in params
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.default is p.empty
    ]
    patchings = getattr(func, "patchings", None)
    if patchings:
        import unittest.mock

        n = sum(1 for p in patchings if not p.attribute_name and p.new is unittest.mock.DEFAULT)
        names = names[n:]
    return names


def fixtures_in(namespace: dict[str, Any], origin: str, in_class: bool = False) -> list[Fix]:
    """Fixtures defined in a module (or class) namespace."""
    found = []
    for attr, obj in list(namespace.items()):
        if isinstance(obj, (int, str, float, bytes, tuple, list, dict, set, ModuleType)) or obj is None:
            continue
        marker = _attr(obj, "_fixture_function_marker")
        if marker is None or _attr(obj, "_get_wrapped_function") is None:
            spec = _attr(obj, "__ok_fixture__")  # ok's own @ok.fixture
            if spec is not None and callable(obj):
                found.append(Fix(spec.name, obj, spec.scope, origin=origin, in_class=in_class))
            continue
        func = obj._get_wrapped_function()
        name = marker.name or _attr(obj, "name") or attr
        found.append(
            Fix(
                name,
                func,
                marker.scope,
                params=marker.params,
                ids=marker.ids,
                autouse=marker.autouse,
                origin=origin,
                in_class=in_class and (inspect.isfunction(func) or isinstance(func, (classmethod, staticmethod))),
            )
        )
    return found


class FixtureLookup:
    """Every fixture visible from one test: name -> definitions, outermost first."""

    def __init__(self) -> None:
        self.defs: dict[str, list[Fix]] = {}
        self.autouse: list[str] = []

    def add(self, fixes: list[Fix]) -> None:
        for f in fixes:
            self.defs.setdefault(f.name, []).append(f)
            if f.autouse:
                if f.name in self.autouse:
                    self.autouse.remove(f.name)
                self.autouse.append(f.name)

    def copy(self) -> FixtureLookup:
        new = FixtureLookup()
        new.defs = {k: list(v) for k, v in self.defs.items()}
        new.autouse = list(self.autouse)
        return new

    def get(self, name: str, below: Fix | None = None) -> Fix | None:
        """The closest definition, or the one that ``below`` overrides."""
        chain = self.defs.get(name)
        if not chain:
            return None
        if below is not None and below.name == name:
            i = chain.index(below)
            return chain[i - 1] if i > 0 else None
        return chain[-1]

    def parametrized(self, name: str) -> Fix | None:
        """The definition of ``name`` whose params a test runs with: the closest that has any.

        One without params passes on those of the one it overrides only if it uses it.
        """
        for fix in reversed(self.defs.get(name, ())):
            if fix.params is not None:
                return fix
            if name not in fix.argnames:
                return None
        return None

    def closure(self, initial: list[str], ignore: set[str]) -> list[str]:
        """Names of every fixture a test needs, in setup order (like pytest's names_closure).

        Depth first, following override chains, then sorted by scope (higher first),
        as pytest 9 does. ``ignore`` holds names parametrized directly on the test.
        """
        out: list[str] = []
        current: dict[str, int] = {}

        def visit(name: str) -> None:
            index = current.get(name)
            if index == -1:
                return
            if index is None:
                out.append(name)
                current[name] = -1
            chain = None if name in ignore else self.defs.get(name)
            if not chain:
                return
            index = current.get(name, -1)
            if -index > len(chain):
                return
            current[name] = index - 1
            for dep in chain[index].argnames:
                visit(dep)
            current[name] = index

        for name in initial:
            visit(name)

        def scope_of(name):
            chain = self.defs.get(name)
            return SCOPES.index(chain[-1].scope) if chain and name not in ignore else 0

        out.sort(key=scope_of, reverse=True)  # stable: higher scopes first
        return out


# --- built-in fixtures ---------------------------------------------------------


def _fx(name, scope="function"):
    def mark(func):
        func.__ok_compat_builtin__ = (name, scope)
        return func

    return mark


@_fx("tmp_path_factory", "session")
def _tmp_path_factory(request):
    from _pytest.tmpdir import TempPathFactory

    factory = TempPathFactory(None, 3, "all", _ispytest=True, trace=lambda *a: None)
    factory._given_basetemp = None
    yield factory


@_fx("tmp_path")
def _tmp_path(request, tmp_path_factory):
    import re

    name = re.sub(r"[\W]", "_", request.node.name)[:30]
    yield tmp_path_factory.mktemp(name, numbered=True)


@_fx("tmpdir")
def _tmpdir(tmp_path):
    from _pytest.compat import legacy_path

    return legacy_path(tmp_path)


@_fx("monkeypatch")
def _monkeypatch():
    from _pytest.monkeypatch import MonkeyPatch

    mp = MonkeyPatch()
    yield mp
    mp.undo()


class CaptureFixture:
    """``capsys``/``capfd``: swap sys.stdout/stderr while the test runs."""

    def __init__(self, binary: bool = False):
        self.binary = binary
        self._out = io.StringIO()
        self._err = io.StringIO()
        self._saved = (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = self._out, self._err

    def readouterr(self):
        from _pytest.capture import CaptureResult

        out, err = self._out.getvalue(), self._err.getvalue()
        self._out.seek(0)
        self._out.truncate()
        self._err.seek(0)
        self._err.truncate()
        if self.binary:
            out, err = out.encode(), err.encode()
        return CaptureResult(out, err)

    @contextlib.contextmanager
    def disabled(self):
        current = (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = self._saved
        try:
            yield
        finally:
            sys.stdout, sys.stderr = current

    def close(self):
        sys.stdout, sys.stderr = self._saved


@_fx("capsys")
def _capsys():
    cap = CaptureFixture()
    yield cap
    cap.close()


@_fx("capfd")
def _capfd():
    cap = CaptureFixture()
    yield cap
    cap.close()


@_fx("capsysbinary")
def _capsysbinary():
    cap = CaptureFixture(binary=True)
    yield cap
    cap.close()


class _LogHandler(logging.Handler):
    def __init__(self):
        super().__init__(0)
        self.records: list[logging.LogRecord] = []
        self.stream = io.StringIO()
        self.setFormatter(logging.Formatter("%(levelname)-8s %(name)s:%(filename)s:%(lineno)d %(message)s"))

    def emit(self, record):
        self.records.append(record)
        self.stream.write(self.format(record) + "\n")

    def reset(self):
        self.records = []
        self.stream = io.StringIO()


class LogCaptureFixture:
    """``caplog``: records log messages that reach the root logger."""

    def __init__(self):
        self.handler = _LogHandler()
        self._levels: list[tuple[logging.Logger, int]] = []
        self._handler_level = self.handler.level
        logging.getLogger().addHandler(self.handler)

    @property
    def records(self):
        return self.handler.records

    @property
    def text(self):
        return self.handler.stream.getvalue()

    @property
    def messages(self):
        return [r.getMessage() for r in self.records]

    @property
    def record_tuples(self):
        return [(r.name, r.levelno, r.getMessage()) for r in self.records]

    def get_records(self, when):
        return self.records

    def clear(self):
        self.handler.reset()

    def set_level(self, level, logger=None):
        log = logging.getLogger(logger)
        self._levels.append((log, log.level))
        log.setLevel(level)
        self.handler.setLevel(level)

    @contextlib.contextmanager
    def at_level(self, level, logger=None):
        log = logging.getLogger(logger)
        old, old_handler = log.level, self.handler.level
        log.setLevel(level)
        self.handler.setLevel(level)
        try:
            yield
        finally:
            log.setLevel(old)
            self.handler.setLevel(old_handler)

    @contextlib.contextmanager
    def filtering(self, filter_):
        self.handler.addFilter(filter_)
        try:
            yield
        finally:
            self.handler.removeFilter(filter_)

    def close(self):
        for log, level in reversed(self._levels):
            log.setLevel(level)
        logging.getLogger().removeHandler(self.handler)


@_fx("caplog")
def _caplog():
    cap = LogCaptureFixture()
    yield cap
    cap.close()


@_fx("recwarn")
def _recwarn():
    from _pytest.recwarn import WarningsRecorder

    rec = WarningsRecorder(_ispytest=True)
    with rec:
        warnings.simplefilter("default")
        yield rec


@_fx("pytestconfig", "session")
def _pytestconfig(request):
    return request.config


@_fx("anyio_backend", "module")
def _anyio_backend(request):
    return request.param


@_fx("anyio_backend_name")
def _anyio_backend_name(anyio_backend):
    return anyio_backend if isinstance(anyio_backend, str) else anyio_backend[0]


@_fx("anyio_backend_options")
def _anyio_backend_options(anyio_backend):
    return {} if isinstance(anyio_backend, str) else anyio_backend[1]


def _mocker_for(scope):
    @_fx({"function": "mocker"}.get(scope, f"{scope}_mocker"), scope)
    def _mocker(pytestconfig):
        from pytest_mock import MockerFixture

        m = MockerFixture(pytestconfig)
        yield m
        m.stopall()

    return _mocker


class _Benchmark:
    """``benchmark`` with benchmarks disabled: call the function once."""

    disabled = True
    group = None
    name = ""
    extra_info: dict = {}

    def __call__(self, func, *args, **kwargs):
        return func(*args, **kwargs)

    def pedantic(self, target, args=(), kwargs=None, setup=None, rounds=1, iterations=1, warmup_rounds=0):
        if setup is not None:
            result = setup()
            if result is not None:
                args, kwargs = result
        return target(*args, **(kwargs or {}))

    def __getattr__(self, name):
        return None


@_fx("benchmark")
def _benchmark():
    return _Benchmark()


def _builtin_fixtures() -> list[Fix]:
    funcs = [
        _tmp_path_factory,
        _tmp_path,
        _tmpdir,
        _monkeypatch,
        _capsys,
        _capfd,
        _capsysbinary,
        _caplog,
        _recwarn,
        _pytestconfig,
        _benchmark,
    ]
    if _importable("anyio"):
        funcs += [_anyio_backend, _anyio_backend_name, _anyio_backend_options]
    if _importable("pytest_mock"):
        funcs += [_mocker_for(s) for s in ("function", "class", "module", "package", "session")]
    out = []
    for f in funcs:
        name, scope = f.__ok_compat_builtin__
        params = _anyio_backends() if name == "anyio_backend" else None
        out.append(Fix(name, f, scope, params=params, origin="ok"))
    return out


def _importable(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _anyio_backends() -> list[str]:
    backends = ["asyncio"]
    if _importable("trio"):
        backends.append("trio")
    return backends


# --- request ------------------------------------------------------------------


class Node:
    """The parts of a pytest ``Function`` item that fixtures look at."""

    def __init__(self, nodeid: str, fn: _Function, marks: list, config: Config, case: Case):
        path = fn.item.path
        cls, module = fn.cls, fn.module
        name = nodeid.split("::")[-1]
        self.nodeid = nodeid
        self.name = name
        self.originalname = fn.name
        self.function = self.obj = fn.func
        self.cls = cls
        self.module = module
        self.path = Path(path)
        self.fspath = self.path
        self.config = config
        self.own_markers = list(marks)
        self.keywords = {m.name: m for m in marks} | {name: True}
        self.callspec = SimpleNamespace(params=dict(case.params_value()), id=case.id, indices=case.indices)
        self.session = SimpleNamespace(config=config)
        self.stash = _Stash()
        self.user_properties: list = []
        self.parent = SimpleNamespace(name=os.path.basename(path), obj=cls or module)

    def iter_markers(self, name: str | None = None):
        return (m for m in self.own_markers if name is None or m.name == name)

    def get_closest_marker(self, name: str, default=None):
        return next(self.iter_markers(name), default)

    def add_marker(self, marker, append: bool = True):
        if isinstance(marker, str):
            import pytest

            marker = getattr(pytest.mark, marker)
        (m,) = _norm_marks(marker)
        if append:
            self.own_markers.append(m)
        else:
            self.own_markers.insert(0, m)
        self.keywords[m.name] = m

    def listextrakeywords(self):
        return set(self.keywords)

    def __repr__(self) -> str:
        return f"<Function {self.name}>"


class Request:
    """``request`` for a test, or (with ``fixturedef``) for one fixture."""

    def __init__(self, run: _CaseRun, fixturedef: Fix | None = None, param: Any = _NOTSET, param_index: int = 0):
        self._run = run
        self._fixturedef = fixturedef
        self.node = run.node
        self.config = run.config
        self.function = run.node.function
        self.cls = run.node.cls
        self.instance = run.instance
        self.module = run.node.module
        self.path = run.node.path
        self.keywords = run.node.keywords
        self.fixturenames = run.closure
        self.fixturename = fixturedef.name if fixturedef else None
        self.scope = fixturedef.scope if fixturedef else "function"
        self.param_index = param_index
        if param is not _NOTSET:
            self.param = param
        self.session = self.node.session

    def addfinalizer(self, finalizer) -> None:
        self._run.manager.add_finalizer(self.scope, finalizer, self._run)

    def getfixturevalue(self, name: str) -> Any:
        return self._run.get(name, self._fixturedef)

    def applymarker(self, marker) -> None:
        self.node.add_marker(marker)

    def raiseerror(self, msg: str):
        raise FixtureLookupError(msg)

    @property
    def fixturedef(self):
        return self._fixturedef


class FixtureLookupError(LookupError):
    pass


# --- fixture caching and teardown, per worker -----------------------------------


class _Active:
    __slots__ = ("value", "finalizers", "key")

    def __init__(self, key):
        self.key = key
        self.value = None
        self.finalizers: list = []


class CompatFixtureManager:
    def __init__(self) -> None:
        self.cache: dict[tuple, _Active] = {}
        self.stacks: dict[str, list[_Active]] = {s: [] for s in SCOPES}

    def scope_key(self, scope: str, run: _CaseRun) -> tuple:
        if scope == "session":
            return ()
        if scope == "package":
            return (os.path.dirname(run.path),)
        if scope == "module":
            return (run.path,)
        if scope == "class":
            return (run.path, run.node.cls.__qualname__ if run.node.cls else None)
        return ("function", id(run))

    def add_finalizer(self, scope: str, finalizer, run: _CaseRun) -> None:
        active = _Active(("finalizer",))
        active.finalizers.append(finalizer)
        self.stacks[scope].append(active)

    def finish(self, scope: str) -> list[BaseException]:
        """Tear down a scope's fixtures, newest first."""
        errors: list[BaseException] = []
        stack = self.stacks[scope]
        for active in reversed(stack):
            for fin in reversed(active.finalizers):
                try:
                    fin()
                except BaseException as e:  # noqa: BLE001
                    errors.append(e)
            self.cache.pop(active.key, None)
        stack.clear()
        return errors

    def finish_all(self) -> list[BaseException]:
        errors = []
        for scope in reversed(SCOPES):
            errors += self.finish(scope)
        return errors


def _run_generator_teardown(gen, name):
    def fin():
        try:
            next(gen)
        except StopIteration:
            return
        raise RuntimeError(f"fixture {name!r} yielded more than once")

    return fin


# --- one test case ----------------------------------------------------------------


class Case:
    __slots__ = ("ids", "values", "params", "marks", "indices")

    def __init__(self):
        self.ids: list[str] = []
        self.values: dict[str, Any] = {}  # direct parametrize values
        self.params: dict[str, tuple[Any, int]] = {}  # indirect / fixture params: (value, index)
        self.marks: list = []
        self.indices: dict[str, int] = {}

    def extend(self, other_id, values, params, marks, index_name, index):
        c = Case()
        c.ids = self.ids + ([other_id] if other_id is not None else [])
        c.values = {**self.values, **values}
        c.params = {**self.params, **params}
        c.marks = self.marks + list(marks)
        c.indices = {**self.indices, index_name: index}
        return c

    @property
    def id(self) -> str:
        return "-".join(self.ids)

    def params_value(self):
        for k, (v, _) in self.params.items():
            yield k, v
        yield from self.values.items()


class _CaseRun:
    """Fixture resolution for one test case."""

    def __init__(self, ex: CompatExecutor, fn: _Function, node: Node, case: Case, instance):
        self.config = ex.config
        self.ex = ex
        self.manager = ex.manager
        self.node = node
        self.case = case
        self.lookup = fn.lookup
        self.closure = fn.closure
        self.instance = instance
        self.path = fn.item.path
        self.values: dict[str, Any] = dict(case.values)
        self._subrequests: dict[int, Request] = {}
        self.request = Request(self)

    def get(self, name: str, requester: Fix | None = None, stack=()) -> Any:
        if name == "request":
            return self.request if requester is None else self._subrequests.get(id(requester), self.request)
        overriding = requester is not None and requester.name == name
        if not overriding and name in self.values:
            return self.values[name]
        fdef = self.lookup.get(name, below=requester if overriding else None)
        if fdef is None and not overriding:
            fdef = self.ex.plugin_fixture(name)
        if fdef is None:
            if name in self.case.params:  # parametrize(indirect=True) without a fixture
                return self.case.params[name][0]
            avail = ", ".join(sorted(self.lookup.defs))
            raise FixtureLookupError(f"fixture {name!r} not found\n  available fixtures: {avail}")
        if fdef in stack:
            raise FixtureLookupError(f"fixture loop: {' -> '.join(f.name for f in stack)} -> {name}")
        if requester is not None and SCOPES.index(fdef.scope) < SCOPES.index(requester.scope):
            raise FixtureLookupError(
                f"ScopeMismatch: You tried to access the {fdef.scope} scoped fixture {name} "
                f"with a {requester.scope} scoped request object"
            )
        param, index = self.case.params.get(name, (_NOTSET, 0)) if not overriding else (_NOTSET, 0)
        key = (id(fdef), self.manager.scope_key(fdef.scope, self), index)
        active = self.manager.cache.get(key)
        value = active.value if active is not None else self._setup(fdef, key, param, index, stack + (fdef,))
        if not overriding:
            self.values[name] = value
        return value

    def _setup(self, fdef: Fix, key, param, index, stack) -> Any:
        sub = Request(self, fdef, param, index)
        self._subrequests[id(fdef)] = sub
        kwargs = {arg: (sub if arg == "request" else self.get(arg, fdef, stack)) for arg in fdef.argnames}
        func = fdef.func
        if isinstance(func, classmethod):
            func = func.__get__(None, self.node.cls)
        elif fdef.in_class and self.instance is not None:
            func = func.__get__(self.instance)
        if fdef.is_async:
            func = self._async_fixture(fdef, func)
        active = _Active(key)
        self.manager.stacks[fdef.scope].append(active)
        result = func(**kwargs)
        if inspect.isgenerator(result):
            try:
                value = next(result)
            except StopIteration:
                raise ValueError(f"{fdef.name} did not yield a value") from None
            active.finalizers.append(_run_generator_teardown(result, fdef.name))
        else:
            value = result
        active.value = value
        self.manager.cache[key] = active
        return value

    def _async_fixture(self, fdef: Fix, func):
        if "anyio_backend" not in self.closure:
            raise FixtureLookupError(
                f"async fixture {fdef.name!r} needs an async plugin; only anyio-marked tests are supported"
            )
        backend = self.get("anyio_backend", fdef)
        from anyio.pytest_plugin import extract_backend_and_options, get_runner

        name, options = extract_backend_and_options(backend)

        def wrapper(**kwargs):
            with get_runner(name, options) as runner:
                if inspect.isasyncgenfunction(func):
                    yield from runner.run_asyncgen_fixture(func, kwargs)
                else:
                    yield runner.run_fixture(func, kwargs)

        return wrapper


# --- importing (pytest's "prepend" mode) ---------------------------------------------


def import_path(path: str) -> ModuleType:
    """Import a file the way pytest's default import mode does."""
    names = [os.path.splitext(os.path.basename(path))[0]]
    d = os.path.dirname(path)
    while os.path.isfile(os.path.join(d, "__init__.py")):
        names.insert(0, os.path.basename(d))
        d = os.path.dirname(d)
    if d not in sys.path:
        sys.path.insert(0, d)
    modname = ".".join(names)
    if names[-1] == "conftest" and len(names) == 1:
        sys.modules.pop("conftest", None)  # several top-level conftests share this name
    mod = sys.modules.get(modname)
    if mod is not None and getattr(mod, "__file__", None) and os.path.samefile(mod.__file__, path):
        return mod
    if mod is not None:
        sys.modules.pop(modname)
    importlib.import_module(modname)
    return sys.modules[modname]


# --- per-file state -----------------------------------------------------------------


class _FileContext:
    def __init__(self, path: str, module: ModuleType | None, lookup: FixtureLookup, marks: list, error=None):
        self.path = path
        self.module = module
        self.lookup = lookup
        self.marks = marks
        self.error = error


class _Function:
    """A test function or method, with what all of its cases share."""

    def __init__(self, item: Item, ctx: _FileContext, func, nodeid: str, lookup: FixtureLookup,
                 cls: type | None = None, class_marks=(), static: bool = False):
        self.item = item
        self.module = ctx.module
        self.func = func
        self.nodeid = nodeid
        self.name = nodeid.rpartition("::")[2]
        self.lookup = lookup
        self.cls = cls
        self.static = static
        self.marks = _func_marks(func) + list(class_marks) + ctx.marks  # closest first, like iter_markers
        # Worked out by CompatExecutor._cases:
        self.argnames: list[str] = []
        self.direct: set[str] = set()  # names parametrize gives straight to the test
        self.closure: list[str] = []  # every fixture it needs, in setup order


class CompatExecutor(Executor):
    """Runs pytest-style tests. Used in the main process (-n 0) or in each worker."""

    def __init__(self, root: str, capture: bool = True, worker: str = "main", rewrite: bool = True):
        super().__init__(root, capture, worker, rewrite=False)
        self.ini_root, inipath, ini = find_ini(root)
        self.rewrite = rewrite
        if rewrite:
            from ok import rewrite as _rewrite

            patterns = _ini_names(ini, "python_files")
            _rewrite.install(root, patterns)
        self.config = Config(self.ini_root, inipath, ini)
        self.manager = CompatFixtureManager()
        self._conftest_fixtures: dict[str, list[Fix]] = {}
        self._contexts: dict[str, _FileContext] = {}
        self._builtins = _builtin_fixtures()
        self.config.load_plugins = self._load_plugins
        self._strict_xfail = self.config.strict_xfail()
        self._current_path: str | None = None
        self._late_errors: list[str] = []
        self._listing = False  # set by list_item: work out cases, call nothing
        for p in _ini_list(ini.get("pythonpath")):
            full = os.path.join(self.ini_root, p)
            if full not in sys.path:
                sys.path.insert(0, full)

    # --- fixtures from installed pytest plugins, loaded only when a test asks for one ---

    _plugins: dict[str, Fix] | None = None
    _SKIP_PLUGINS = {"anyio", "pytest_mock", "benchmark"}  # ok has its own versions

    def plugin_fixture(self, name: str) -> Fix | None:
        self._load_plugins()
        return self._plugins.get(name)

    def _load_plugins(self) -> bool:
        """Import installed pytest plugins once: their fixtures, options and setup hooks.

        Returns True the first time (when something new may be available).
        """
        if self._plugins is not None:
            return False
        self._plugins = {}
        from importlib.metadata import entry_points

        session = SimpleNamespace(config=self.config, items=[])
        for ep in entry_points(group="pytest11"):
            if ep.name in self._SKIP_PLUGINS:
                continue
            try:
                with self._warnings():
                    mod = ep.load()
            except Exception:  # noqa: BLE001 - a broken plugin just has no fixtures here
                continue
            if not isinstance(mod, ModuleType):
                continue
            self.config.run_conftest_addoption(mod)
            for hook, arg in (("pytest_configure", self.config), ("pytest_sessionstart", session)):
                func = getattr(mod, hook, None)
                if callable(func):
                    try:
                        with self._warnings():
                            func(arg)
                    except Exception:  # noqa: BLE001 - plugins expect a real pytest; best effort
                        pass
            for f in fixtures_in(vars(mod), getattr(mod, "__file__", ep.name)):
                self._plugins.setdefault(f.name, f)
        return True

    # --- warnings, like pytest's catch_warnings_for_item ---

    @contextlib.contextmanager
    def _warnings(self, marks=()):
        from _pytest.config import apply_warning_filters, parse_warning_filter

        with warnings.catch_warnings(record=True):
            if not sys.warnoptions:
                warnings.filterwarnings("always", category=DeprecationWarning)
                warnings.filterwarnings("always", category=PendingDeprecationWarning)
            apply_warning_filters(self.config.getini("filterwarnings"), [])
            for m in marks:
                if m.name == "filterwarnings":
                    for arg in m.args:
                        warnings.filterwarnings(*parse_warning_filter(arg, escape=False))
            yield

    # --- conftests and files ---

    def _conftest(self, path: str) -> list[Fix]:
        if path not in self._conftest_fixtures:
            with self._warnings():
                mod = import_path(path)
            self.config.run_conftest_addoption(mod)
            self.config.hook.register(mod)
            fixes = fixtures_in(vars(mod), path)
            fixes = self._plugin_fixtures(mod) + fixes
            self._conftest_fixtures[path] = fixes
        return self._conftest_fixtures[path]

    def _plugin_fixtures(self, mod: ModuleType) -> list[Fix]:
        plugins = getattr(mod, "pytest_plugins", None)
        if not plugins:
            return []
        if isinstance(plugins, str):
            plugins = [plugins]
        found = []
        for name in plugins:
            pmod = importlib.import_module(name)
            found += fixtures_in(vars(pmod), getattr(pmod, "__file__", name))
        return found

    def _conftest_paths(self, path: str) -> list[str]:
        root = self.ini_root if path.startswith(self.ini_root) else self.root
        return conftests_between(root, os.path.dirname(path))

    def _context(self, path: str) -> _FileContext:
        ctx = self._contexts.get(path)
        if ctx is not None:
            return ctx
        lookup = FixtureLookup()
        lookup.add(self._builtins)
        try:
            for c in self._conftest_paths(path):
                lookup.add(self._conftest(c))
            with self._warnings():
                module = import_path(path)
            lookup.add(self._plugin_fixtures(module))
            lookup.add(fixtures_in(vars(module), path))
            ctx = _FileContext(path, module, lookup, _norm_marks(_attr(module, "pytestmark")))
        except BaseException as e:  # noqa: BLE001 - reported for each test of the file
            if isinstance(e, KeyboardInterrupt):
                raise
            ctx = _FileContext(path, None, lookup, [], error=e)
        self._contexts[path] = ctx
        return ctx

    # --- running ---

    def _switch_module(self, path: str) -> None:
        """Tear down module (and package) fixtures when the next test is in another file, like pytest."""
        prev = self._current_path
        if prev == path:
            return
        self._current_path = path
        if prev is None:
            return
        errors = self.manager.finish("class") + self.manager.finish("module")
        if os.path.dirname(prev) != os.path.dirname(path):
            errors += self.manager.finish("package")
        rel = os.path.relpath(prev, self.root)
        self._late_errors += [f"{rel}: " + _format_exc(e, "teardown") for e in errors]

    def run(self, item: Item) -> Iterator[dict]:
        if not self._listing:
            self._switch_module(item.path)
        ctx = self._context(item.path)
        if ctx.error is not None:
            kind = _outcome_kind(ctx.error)
            if kind == SKIPPED:
                yield self._result(item.nodeid, item, SKIPPED, time.perf_counter(), longrepr=str(ctx.error))
            else:
                yield self._result(item.nodeid, item, ERROR, time.perf_counter(), longrepr=_format_exc(ctx.error, "collect"))
            return
        obj = getattr(ctx.module, item.name, None)
        if obj is None:
            return  # e.g. defined under an ``if`` that was false
        if inspect.isclass(obj):
            yield from self._run_class(item, ctx, obj)
        elif callable(obj):
            yield from self._run_function(_Function(item, ctx, obj, item.nodeid, ctx.lookup))

    def _run_class(self, item: Item, ctx: _FileContext, cls: type) -> Iterator[dict]:
        if cls.__init__ is not object.__init__ or cls.__new__ is not object.__new__:
            return  # pytest won't collect a class with __init__ or __new__
        if getattr(cls, "__test__", True) is False:
            return
        classes = cls.__mro__[:-1]
        lookup = ctx.lookup.copy()
        for klass in reversed(classes):
            lookup.add(fixtures_in(dict(vars(klass)), item.path, in_class=True))
        prefixes = tuple(self.config.getini("python_functions"))
        names = dict.fromkeys(name for klass in classes for name in vars(klass) if name.startswith(prefixes))
        class_marks = _class_marks(cls)
        try:
            for name in names:
                attr = inspect.getattr_static(cls, name)
                static = isinstance(attr, staticmethod)
                if static or isinstance(attr, classmethod):
                    attr = attr.__func__
                if not callable(attr) or inspect.isclass(attr) or hasattr(attr, "_fixture_function_marker"):
                    continue
                yield from self._run_function(
                    _Function(item, ctx, attr, f"{item.nodeid}::{name}", lookup, cls, class_marks, static)
                )
        finally:
            for e in self.manager.finish("class"):
                yield self._result(item.nodeid, item, ERROR, time.perf_counter(), longrepr=_format_exc(e, "teardown"))

    def _run_function(self, fn: _Function) -> Iterator[dict]:
        if getattr(fn.func, "__test__", True) is False:
            return
        start = time.perf_counter()
        try:
            cases = self._cases(fn)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            outcome = SKIPPED if _outcome_kind(e) == SKIPPED else ERROR
            yield self._result(fn.nodeid, fn.item, outcome, start, longrepr=_format_exc(e, "collect"))
            return
        for case in cases:
            nodeid = f"{fn.nodeid}[{case.id}]" if case.ids else fn.nodeid
            node = Node(nodeid, fn, [*case.marks, *fn.marks], self.config, case)
            yield self._listed(fn, node) if self._listing else self._call_case(fn, node, case)

    def _cases(self, fn: _Function) -> list[Case]:
        """Work out which fixtures a test needs, and the cases its fixtures and marks give it."""
        if inspect.iscoroutinefunction(fn.func) and any(m.name == "anyio" for m in fn.marks):
            fn.marks.append(SimpleNamespace(name="usefixtures", args=("anyio_backend",), kwargs={}))
        argnames = _argnames(fn.func)
        fn.argnames = argnames if fn.cls is None or fn.static else argnames[1:]
        used = [name for m in fn.marks if m.name == "usefixtures" for name in m.args]
        initial = dict.fromkeys([*self.config.getini("usefixtures"), *used, *fn.argnames])
        autouse = [name for name in fn.lookup.autouse if name not in initial]
        parametrized = [_Parametrize(*m.args, **m.kwargs) for m in fn.marks if m.name == "parametrize"]
        fn.direct = {name for p in parametrized for name in p.names if name not in p.indirect}
        fn.closure = fn.lookup.closure([*autouse, *initial], fn.direct)

        from _pytest.mark.structures import ParameterSet

        cases = [Case()]
        # Fixture params first, as pytest does.
        by_mark = {name for p in parametrized for name in p.names}
        for name in fn.closure:
            fixture = None if name in by_mark else fn.lookup.parametrized(name)
            if fixture is not None:
                sets = [ParameterSet.extract_from(p, force_tuple=True) for p in fixture.params]
                cases = self._multiply(cases, fn, [name], sets, fixture.ids, {name})
        # Then parametrize marks, closest decorator last.
        for p in parametrized:
            names, sets = ParameterSet._for_parametrize(p.argnames, p.argvalues, fn.func, self.config, fn.nodeid)
            cases = self._multiply(cases, fn, list(names), sets, p.ids, p.indirect)
        return cases

    def _multiply(self, cases: list[Case], fn: _Function, argnames, parametersets, ids, indirect) -> list[Case]:
        """Each case once per parameter set. ``ids`` is a function, a list or None, as parametrize takes it."""
        from _pytest.mark.structures import HIDDEN_PARAM
        from _pytest.python import IdMaker

        idfn = ids if callable(ids) else None
        ids = None if ids is None or idfn else list(ids)
        kw = dict(
            argnames=argnames, parametersets=parametersets, idfn=idfn, ids=ids, config=self.config, nodeid=fn.nodeid
        )
        if "func_name" in getattr(IdMaker, "__slots__", ()):  # pragma: no cover - pytest 8.4; we test on the newest
            kw["func_name"] = getattr(fn.func, "__name__", None)
        idlist = IdMaker(**kw).make_unique_parameterset_ids()
        new = []
        for case in cases:
            for i, (pid, ps) in enumerate(zip(idlist, parametersets)):
                values, params = {}, {}
                for name, value in zip(argnames, ps.values):
                    if name in indirect:
                        params[name] = (value, i)
                    else:
                        values[name] = value
                new.append(case.extend(None if pid is HIDDEN_PARAM else pid, values, params, ps.marks, argnames[0], i))
        return new

    # --- listing (ok --pytest-compat --collect-only) ---

    def list_item(self, item: Item) -> Iterator[dict]:
        """What ``run`` would run for ``item``, without setting up a fixture or calling a test.

        Imports the file and its conftest.py files and works out every case,
        as a run does. Yields one dict per case with outcome ``"listed"``
        (plus ``name``, the item's name, and ``xfail``), or the ERROR or
        SKIPPED result a run would give when the file or the test can't be
        collected.
        """
        self._listing = True
        try:
            yield from self.run(item)
        finally:
            self._listing = False

    def _listed(self, fn: _Function, node: Node) -> dict:
        r = self._result(node.nodeid, fn.item, "listed", time.perf_counter())
        if fn.cls is not None:
            r["lineno"] = _def_line(fn.func) or fn.item.lineno  # the method, not its class
        try:
            xfail = self._xfail(node, node.own_markers)
        except Exception:  # noqa: BLE001 - a condition that fails is the run's to report
            xfail = None
        r["name"] = fn.item.name
        r["xfail"] = xfail["reason"] if xfail is not None else None
        return r

    def _call_case(self, fn: _Function, node: Node, case: Case) -> dict:
        start = time.perf_counter()
        marks = list(node.own_markers)
        out = io.StringIO()

        def result(outcome: str, longrepr: str) -> dict:
            return self._result(node.nodeid, fn.item, outcome, start, longrepr=longrepr, output=out.getvalue())

        with _maybe_capture(self.capture, out), self._warnings(marks):
            try:
                skip = self._skip_reason(node, marks)
                xfail = self._xfail(node, marks) if skip is None else None
            except Exception as e:  # noqa: BLE001 - a skipif or xfail condition that fails
                return result(ERROR, _format_exc(e, "setup"))
            if skip is not None:
                return result(SKIPPED, skip)
            if xfail is not None and not xfail["run"]:
                return result(XFAILED, xfail["reason"])
            outcome, longrepr = PASSED, ""
            exc: BaseException | None = None
            when = "setup"
            try:
                run, func, kwargs = self._set_up(fn, node, case)
                when = "call"
                self._invoke(func, kwargs, run)
            except KeyboardInterrupt:
                raise
            except BaseException as e:  # noqa: BLE001
                exc = e
                outcome, longrepr = self._went_wrong(e, when)
            if xfail is None and len(node.own_markers) > len(marks):
                # As in pytest: a fixture or the test may have added an xfail mark while running.
                xfail = self._xfail(node, node.own_markers)
            if xfail is not None and outcome in (PASSED, FAILED, ERROR):
                outcome, longrepr = self._apply_xfail(xfail, outcome, longrepr, exc)
            errors = self.manager.finish("function")
            raise_if_interrupted(errors)
            if errors and outcome in (PASSED, SKIPPED, XFAILED, XPASSED):
                outcome = ERROR
                longrepr = "\n".join(_format_exc(e, "teardown") for e in errors)
        return result(outcome, longrepr)

    def _set_up(self, fn: _Function, node: Node, case: Case) -> tuple[_CaseRun, Any, dict[str, Any]]:
        """Set up a case's fixtures. Returns its run, what to call and the arguments to call it with."""
        instance = fn.cls() if fn.cls is not None else None
        run = _CaseRun(self, fn, node, case, instance)
        for name in fn.closure:
            if name not in fn.direct and (name in fn.lookup.defs or name == "request"):
                run.get(name)
        func = fn.func if fn.cls is None or fn.static else fn.func.__get__(instance)
        return run, func, {name: run.get(name) for name in fn.argnames}

    def _went_wrong(self, e: BaseException, when: str) -> tuple[str, str]:
        """(outcome, text) for what a test's setup or call raised, which may be a skip."""
        kind = _outcome_kind(e)
        if kind == "exit":
            raise KeyboardInterrupt from e
        if kind in (SKIPPED, XFAILED):
            return kind, str(e)
        return ERROR if when == "setup" else FAILED, _format_exc(e, when)

    def _invoke(self, func, kwargs: dict[str, Any], run: _CaseRun) -> None:
        is_async = inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(getattr(func, "__func__", None))
        if is_async and "anyio_backend" in run.closure:
            from anyio.pytest_plugin import extract_backend_and_options, get_runner

            name, options = extract_backend_and_options(run.get("anyio_backend"))
            with get_runner(name, options) as runner:
                runner.run_test(func, kwargs)
            return
        result = func(**kwargs)
        if inspect.iscoroutine(result):
            import asyncio

            asyncio.run(result)

    # --- marks that decide whether a test runs ---

    def _eval(self, cond, node: Node) -> bool:
        if isinstance(cond, str):
            import platform

            namespace = {"os": os, "sys": sys, "platform": platform, "config": self.config, **vars(node.module)}
            return bool(eval(cond, namespace))  # noqa: S307 - pytest does the same
        return bool(cond)

    def _skip_reason(self, node: Node, marks: list) -> str | None:
        for m in marks:
            if m.name == "skip":
                return m.kwargs.get("reason", m.args[0] if m.args else "unconditional skip")
            if m.name == "skipif":
                for cond in _mark_conditions(m) or [True]:
                    if self._eval(cond, node):
                        return m.kwargs.get("reason", f"condition: {cond}" if isinstance(cond, str) else "")
        return None

    def _xfail(self, node: Node, marks: list) -> dict | None:
        for m in marks:
            if m.name != "xfail":
                continue
            conds = _mark_conditions(m)
            if conds and not any(self._eval(c, node) for c in conds):
                continue
            return {
                "reason": m.kwargs.get("reason", ""),
                "raises": m.kwargs.get("raises"),
                "run": m.kwargs.get("run", True),
                "strict": m.kwargs.get("strict", self._strict_xfail),
            }
        spec = _attr(node.function, "__ok_xfail__")  # ok's own @ok.xfail keeps ok's strict rules
        if spec is not None:
            return {"reason": spec.reason, "raises": spec.raises, "run": True, "strict": True, "ok": True}
        return None

    def _apply_xfail(self, xfail, outcome, longrepr, exc):
        if outcome == ERROR and xfail.get("ok"):
            return outcome, longrepr  # @ok.xfail doesn't hide setup errors
        if outcome == PASSED:
            if xfail["strict"]:
                return FAILED, f"[XPASS(strict)] {xfail['reason']}"
            return XPASSED, xfail["reason"]
        raises = xfail["raises"]
        if raises is None or (exc is not None and isinstance(exc, raises)):
            return XFAILED, xfail["reason"]
        return outcome, longrepr

    def close(self) -> list[str]:
        return self._late_errors + [_format_exc(e, "teardown") for e in self.manager.finish_all()]


# --- discovery ----------------------------------------------------------------------


def _def_line(func) -> int | None:
    """The line of a function's ``def``, below its decorators (where co_firstlineno points)."""
    import linecache

    code = getattr(func, "__code__", None)
    if code is None:
        return None
    line = code.co_firstlineno
    for n in range(line, line + 50):
        text = linecache.getline(code.co_filename, n).lstrip()
        if not text:
            break
        if text.startswith(("def ", "async def ")):
            return n
    return line


def compat_paths(paths: list[str], root: str) -> list[str]:
    """``ok --pytest-compat`` with no paths runs the ini file's ``testpaths``, like pytest.

    Empty when there are none of either, which leaves it to ok's own default.
    """
    if paths:
        return paths
    ini_root, _, ini = find_ini(root)
    testpaths = [os.path.join(ini_root, p) for p in _ini_list(ini.get("testpaths"))]
    testpaths = [p for p in testpaths if os.path.exists(p)]
    return [os.path.relpath(p, root) for p in testpaths]


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
# Statements with a body that runs as the module is imported.
_BLOCKS = (ast.If, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)


class _FileScan:
    """What discovery reads from one file, without importing it."""

    def __init__(self, path: str, func_prefixes: tuple[str, ...] = (), class_prefixes: tuple[str, ...] = ()):
        self.func_prefixes = func_prefixes
        self.class_prefixes = class_prefixes
        self.high_scope = False  # whether it may define a module, class or package fixture
        # (test name, expression) for marks that may put a test in an ``xdist_group``;
        # the name is None for the whole module's ``pytestmark``.
        self.marks: list[tuple[str | None, ast.expr]] = []
        self.tree: ast.Module | None = None  # kept only to look those marks up
        self._tests: dict[str, tuple[str, int, bool]] = {}
        try:
            with open(path, "rb") as f:
                tree = ast.parse(f.read(), filename=path)
        except (OSError, SyntaxError) as e:  # reported when the file is imported
            self._add_test("<module>", getattr(e, "lineno", None) or 1)
            return
        self._visit(tree.body)
        if self.marks:
            self.tree = tree

    @property
    def tests(self) -> list[tuple[str, int, bool]]:
        """(name, lineno, is_class) of each test function and class."""
        return list(self._tests.values())

    def _add_test(self, name: str, lineno: int, is_class: bool = False) -> None:
        self._tests.setdefault(name, (name, lineno, is_class))

    def _add_marks(self, name: str | None, exprs) -> None:
        for e in exprs:
            # A call to something else (@pytest.mark.parametrize(...), @patch(...)) isn't a shared mark.
            if not isinstance(e, ast.Call) or _xdist_group(e):
                self.marks.append((name, e))

    def _visit(self, body) -> None:
        for node in body:
            if isinstance(node, _FUNCTIONS):
                self._visit_function(node)
            elif isinstance(node, ast.ClassDef):
                self._visit_class(node)
            elif isinstance(node, _BLOCKS):  # whatever a block defines is still module level
                self._visit(node.body)
                self._visit(getattr(node, "orelse", ()))
                for handler in getattr(node, "handlers", ()):
                    self._visit(handler.body)
                self._visit(getattr(node, "finalbody", ()))
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    self._visit(case.body)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:  # pytest also runs tests imported into a module
                    local = alias.asname or alias.name
                    is_class = local.startswith(self.class_prefixes)
                    if is_class or local.startswith(self.func_prefixes):
                        self._add_test(local, node.lineno, is_class)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                self._add_marks(None, _pytestmark(node))
                if isinstance(node.value, ast.Name):  # test_x = some_other_test
                    for name in _assigned_names(node):
                        if name.startswith(self.func_prefixes):
                            self._add_test(name, node.lineno)

    def _visit_function(self, node) -> None:
        if node.name.startswith(self.func_prefixes) and not _is_fixture(node):
            self._add_test(node.name, node.lineno)
            self._add_marks(node.name, node.decorator_list)
        self._look_for_high_scope(node)

    def _visit_class(self, node: ast.ClassDef) -> None:
        is_test = node.name.startswith(self.class_prefixes)
        if is_test:
            self._add_test(node.name, node.lineno, is_class=True)
            self._add_marks(node.name, node.decorator_list)
        for sub in node.body:
            is_method = isinstance(sub, _FUNCTIONS)
            if is_method:
                self._look_for_high_scope(sub)
            if is_test:  # a class runs on one worker, so one grouped method groups it
                self._add_marks(node.name, sub.decorator_list if is_method else _pytestmark(sub))

    def _look_for_high_scope(self, node) -> None:
        self.high_scope = self.high_scope or any(_high_scope_fixture(d) for d in node.decorator_list)


def _assigned_names(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [t.id for t in targets if isinstance(t, ast.Name)]


def _pytestmark(node) -> list:
    """The marks in ``pytestmark = ...``, in a module or a class; [] for any other statement."""
    if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
        return []
    if "pytestmark" not in _assigned_names(node):
        return []
    return node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]


def _xdist_group(expr: ast.expr) -> tuple[str, ...]:
    """The group in ``pytest.mark.xdist_group("name")``; () for any other expression."""
    func = expr.func if isinstance(expr, ast.Call) else expr
    if not isinstance(func, ast.Attribute) or func.attr != "xdist_group":
        return ()
    value = None
    if isinstance(expr, ast.Call):
        value = expr.args[0] if expr.args else next((k.value for k in expr.keywords if k.arg == "name"), None)
    if value is None:
        return ("default",)  # as pytest-xdist names it
    return (_constant_name(value),)


def _is_fixture(node) -> bool:
    return any(_call_name(d) == "fixture" for d in node.decorator_list)


def _high_scope_fixture(decorator) -> bool:
    scope = _keyword(decorator, "scope") if _call_name(decorator) == "fixture" else None
    if scope is None:
        return False
    # A computed scope may be one of them.
    return scope.value in _HIGH_SCOPES if isinstance(scope, ast.Constant) else True


def _walk(directory: str, file_patterns, norecurse, seen: set | None = None) -> Iterator[str]:
    seen = set() if seen is None else seen
    real = os.path.realpath(directory)
    if real in seen:
        return
    seen.add(real)
    try:
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda e: e.name)
    except PermissionError:
        return
    dirs = []
    for e in entries:
        if e.is_dir():  # follows symlinks, like pytest
            if e.name.startswith(".") or e.name in SKIP_DIRS or e.name.endswith(".egg-info") or e.name.endswith(".egg"):
                continue
            if any(fnmatch.fnmatch(e.name, p) for p in norecurse):
                continue
            dirs.append(e.path)
        elif e.is_file() and any(fnmatch.fnmatch(e.name, p) for p in file_patterns):
            yield e.path
    for d in dirs:
        yield from _walk(d, file_patterns, norecurse, seen)


def compat_test_file(root: str | None = None):
    """A ``name -> bool`` that says whether a file name is a test file under the ini's python_files."""
    _, _, ini = find_ini(os.path.abspath(root or os.getcwd()))
    patterns = _ini_names(ini, "python_files")
    return lambda name: any(fnmatch.fnmatch(name, p) for p in patterns)


class _Suite:
    """The settings discovery needs, and what it has read that several files share."""

    def __init__(self, root: str | None):
        self.root = os.path.abspath(root or os.getcwd())
        self.ini_root, _, ini = find_ini(self.root)
        self.file_patterns = _ini_names(ini, "python_files")
        self.func_prefixes = tuple(_ini_names(ini, "python_functions"))
        self.class_prefixes = tuple(_ini_names(ini, "python_classes"))
        self.norecurse = _ini_list(ini.get("norecursedirs"))
        self.pythonpath = tuple(os.path.join(self.ini_root, p) for p in _ini_list(ini.get("pythonpath")))
        self._high_dirs: dict[str, bool] = {}
        self._marks = None

    def files(self, paths: list[str]) -> Iterator[str]:
        for p in paths:
            p = os.path.abspath(p)
            if os.path.isfile(p):
                yield p
            elif os.path.isdir(p):
                yield from _walk(p, self.file_patterns, self.norecurse)
            else:
                raise FileNotFoundError(p)

    def conftests_have_high_scope(self, directory: str) -> bool:
        if directory not in self._high_dirs:
            conftests = conftests_between(self.ini_root, directory)
            self._high_dirs[directory] = any(_FileScan(c).high_scope for c in conftests)
        return self._high_dirs[directory]

    @property
    def marks(self):
        if self._marks is None:
            from ok.marks import Marks

            self._marks = Marks(self.ini_root, _xdist_group, self.pythonpath)
        return self._marks


class CompatFile:
    """A test file: its ``tests`` are (name, lineno, is_class).

    What only a run needs is in methods, so listing doesn't read any conftest.py for it.
    """

    def __init__(self, suite: _Suite, path: str):
        self.suite = suite
        self.path = path
        self.relpath = os.path.relpath(path, suite.root)
        self._scan = _FileScan(path, suite.func_prefixes, suite.class_prefixes)
        self.tests = self._scan.tests

    def keep_together(self) -> bool:
        """Whether it may use a module, class or package fixture, its own or a conftest.py's."""
        return self._scan.high_scope or self.suite.conftests_have_high_scope(os.path.dirname(self.path))

    def grouped(self) -> set[str]:
        """Names of the tests marked ``pytest.mark.xdist_group``."""
        scan = self._scan
        if not scan.marks:
            return set()
        found = {name for name, expr in scan.marks if self.suite.marks.names(expr, self.path, scan.tree)}
        return {name for name, _, _ in self.tests} if None in found else found


def iter_compat_files(paths: list[str], root: str | None = None) -> Iterator[CompatFile]:
    """Each test file that has tests."""
    suite = _Suite(root)
    for path in suite.files(paths):
        file = CompatFile(suite, path)
        if file.tests:
            yield file


def iter_compat_batches(
    paths: list[str], keyword: str | None = None, root: str | None = None
) -> Iterator[tuple[Item | list[Item], bool]]:
    """Like ``discover.iter_batches`` but finds pytest-style tests, including ``Test*`` classes.

    Tests in any ``xdist_group`` go to the worker that runs resource tests,
    one at a time. pytest-xdist does this only with ``--dist loadgroup``, and
    can run different groups at the same time.
    """
    for file in iter_compat_files(paths, root):
        items = [Item(file.path, name, lineno, file.relpath) for name, lineno, _is_class in file.tests]
        if keyword:
            items = [item for item in items if keyword in item.nodeid]
        if not items:
            continue
        groups = file.grouped()
        if file.keep_together():
            yield items, any(item.name in groups for item in items)
        else:
            for item in items:
                yield item, item.name in groups
