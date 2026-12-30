"""pytest compatibility mode: ``ok --pytest-compat``.

Good enough to run many existing pytest suites unchanged, so ok can be checked
(and timed) against pytest on real projects. It is not a full pytest: there
are no hooks or plugins beyond a few fixtures, no assertion rewriting, and
only the common marks.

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
from ok.discover import SKIP_DIRS, Item, _conftests_between, _constant_names
from ok.execute import ERROR, FAILED, PASSED, SKIPPED, Executor, _format_exc, _maybe_capture

XFAILED, XPASSED = "xfailed", "xpassed"
SCOPES = ("function", "class", "module", "package", "session")
_HIGH_SCOPES = ("module", "class", "package")  # keep a file on one worker when it uses these
CONFTEST = "conftest.py"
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
    mod = sys.modules.get("_pytest.outcomes")
    if mod is not None:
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
        marker = _attr(obj, "_fixture_function_marker")  # pytest >= 8.4
        if marker is not None and _attr(obj, "_get_wrapped_function") is not None:
            func = obj._get_wrapped_function()
            name = marker.name or _attr(obj, "name") or attr
        else:
            marker = _attr(obj, "_pytestfixturefunction")  # older pytest
            if marker is not None:
                func = obj
                name = marker.name or getattr(obj, "__name__", attr)
            else:
                spec = _attr(obj, "__ok_fixture__")  # ok's own @ok.fixture
                if spec is None or not callable(obj):
                    continue
                found.append(Fix(spec.name, obj, spec.scope, origin=origin, in_class=in_class))
                continue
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
            try:
                i = chain.index(below)
            except ValueError:
                return chain[-1]
            return chain[i - 1] if i > 0 else None
        return chain[-1]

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

    def __init__(self, nodeid, name, originalname, func, cls, module, path, marks, config, case):
        self.nodeid = nodeid
        self.name = name
        self.originalname = originalname
        self.function = self.obj = func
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

    def finish(self, scope: str, keep=None) -> list[BaseException]:
        """Tear down a scope's fixtures, newest first. ``keep(active)`` spares some."""
        errors: list[BaseException] = []
        stack = self.stacks[scope]
        remaining = []
        for active in reversed(stack):
            if keep is not None and active.key[0] != "finalizer" and keep(active):
                remaining.append(active)
                continue
            for fin in reversed(active.finalizers):
                try:
                    fin()
                except BaseException as e:  # noqa: BLE001
                    errors.append(e)
            self.cache.pop(active.key, None)
        stack[:] = list(reversed(remaining))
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

    def __init__(self, ex: CompatExecutor, ctx: _FileContext, node: Node, case: Case, lookup: FixtureLookup, closure, instance):
        self.ex = ex
        self.ctx = ctx
        self.config = ex.config
        self.manager = ex.manager
        self.node = node
        self.case = case
        self.lookup = lookup
        self.closure = closure
        self.instance = instance
        self.path = ctx.path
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


class CompatExecutor(Executor):
    """Runs pytest-style tests. Used in the main process (-n 0) or in each worker."""

    def __init__(self, root: str, capture: bool = True, worker: str = "main", rewrite: bool = True):
        super().__init__(root, capture, worker, rewrite=False)
        self.ini_root, inipath, ini = find_ini(root)
        self.rewrite = rewrite
        if rewrite:
            from ok import rewrite as _rewrite

            patterns = _ini_list(ini.get("python_files")) or INI_DEFAULTS["python_files"]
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
        return list(reversed(_conftests_between(root, os.path.dirname(path))))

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
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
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
            yield from self._run_function(item, ctx, obj, cls=None, nodeid=item.nodeid, lookup=ctx.lookup)

    def _run_class(self, item: Item, ctx: _FileContext, cls: type) -> Iterator[dict]:
        if cls.__init__ is not object.__init__ or cls.__new__ is not object.__new__:
            return  # pytest won't collect a class with __init__ or __new__
        if getattr(cls, "__test__", True) is False:
            return
        lookup = ctx.lookup.copy()
        for klass in reversed(cls.__mro__[:-1]):
            lookup.add(fixtures_in(dict(vars(klass)), item.path, in_class=True))
        prefixes = tuple(self.config.getini("python_functions"))
        names: list[str] = []
        for klass in cls.__mro__[:-1]:
            for name in vars(klass):
                if name not in names:
                    names.append(name)
        cmarks = _class_marks(cls)
        try:
            for name in names:
                if not name.startswith(prefixes):
                    continue
                attr = inspect.getattr_static(cls, name)
                static = isinstance(attr, staticmethod)
                if static or isinstance(attr, classmethod):
                    attr = attr.__func__
                if not callable(attr) or inspect.isclass(attr) or hasattr(attr, "_fixture_function_marker"):
                    continue
                yield from self._run_function(
                    item, ctx, attr, cls=cls, nodeid=f"{item.nodeid}::{name}", lookup=lookup,
                    class_marks=cmarks, name=name, static=static,
                )
        finally:
            for e in self.manager.finish("class"):
                yield self._result(item.nodeid, item, ERROR, time.perf_counter(), longrepr=_format_exc(e, "teardown"))

    def _run_function(self, item, ctx, func, cls, nodeid, lookup, class_marks=(), name=None, static=False) -> Iterator[dict]:
        name = name or item.name
        if getattr(func, "__test__", True) is False:
            return
        start = time.perf_counter()
        marks = _func_marks(func) + list(class_marks) + ctx.marks  # closest first, like iter_markers
        if inspect.iscoroutinefunction(func) and any(m.name == "anyio" for m in marks):
            marks.append(SimpleNamespace(name="usefixtures", args=("anyio_backend",), kwargs={}))
        try:
            argnames = _argnames(func)
            if cls is not None and not static:
                argnames = argnames[1:]
            initial: list[str] = []
            for n in [*self.config.getini("usefixtures"), *(u for m in marks if m.name == "usefixtures" for u in m.args), *argnames]:
                if n not in initial:
                    initial.append(n)
            direct = self._direct_argnames(marks)
            autouse = [n for n in lookup.autouse if n not in initial]
            closure = lookup.closure(autouse + initial, direct)
            cases = self._cases(func, nodeid, marks, lookup, closure, direct)
        except BaseException as e:  # noqa: BLE001
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            kind = _outcome_kind(e)
            yield self._result(nodeid, item, SKIPPED if kind == SKIPPED else ERROR, start, longrepr=_format_exc(e, "collect"))
            return
        for case in cases:
            full = f"{nodeid}[{case.id}]" if case.ids else nodeid
            if self._listing:
                yield self._listed(item, ctx, func, cls, full, name, case, marks)
                continue
            yield self._call_case(item, ctx, func, cls, full, name, case, marks, lookup, closure, argnames, direct, static)

    def _direct_argnames(self, marks) -> set[str]:
        from _pytest.mark.structures import ParameterSet

        out: set[str] = set()
        for m in marks:
            if m.name == "parametrize":
                args = m.args if m.args else (m.kwargs.get("argnames"), m.kwargs.get("argvalues"))
                names, _ = ParameterSet._parse_parametrize_args(args[0], args[1] if len(args) > 1 else ())
                indirect = m.kwargs.get("indirect", False)
                for n in names:
                    if indirect is True or (isinstance(indirect, (list, tuple)) and n in indirect):
                        continue
                    out.add(n)
        return out

    def _cases(self, func, nodeid, marks, lookup, closure, direct) -> list[Case]:
        from _pytest.mark.structures import ParameterSet
        from _pytest.python import IdMaker

        cases = [Case()]
        parametrized: set[str] = set()
        mark_names: set[str] = set()
        pmarks = [m for m in marks if m.name == "parametrize"]
        for m in pmarks:
            args = list(m.args)
            kw = dict(m.kwargs)
            if "argnames" in kw:
                args.insert(0, kw.pop("argnames"))
            names, _ = ParameterSet._parse_parametrize_args(args[0], ())
            mark_names.update(names)

        def add(argnames, parametersets, ids, idfn, indirect: set[str]):
            from _pytest.mark.structures import HIDDEN_PARAM

            kw = dict(argnames=argnames, parametersets=parametersets, idfn=idfn, ids=ids, config=self.config, nodeid=nodeid)
            if "func_name" in getattr(IdMaker, "__slots__", ()):  # pytest < 9
                kw["func_name"] = getattr(func, "__name__", None)
            idlist = IdMaker(**kw).make_unique_parameterset_ids()
            new = []
            for c in cases:
                for i, (pid, ps) in enumerate(zip(idlist, parametersets)):
                    values, params = {}, {}
                    for n, v in zip(argnames, ps.values):
                        if n in indirect:
                            params[n] = (v, i)
                        else:
                            values[n] = v
                    new.append(c.extend(None if pid is HIDDEN_PARAM else pid, values, params, ps.marks, argnames[0], i))
            return new

        # fixture params first, as pytest does
        for name in closure:
            if name in mark_names or name in parametrized:
                continue
            chain = lookup.defs.get(name, [])
            for f in reversed(chain):
                if f.params is not None:
                    sets = [ParameterSet.extract_from(p, force_tuple=True) for p in f.params]
                    ids = list(f.ids) if f.ids is not None and not callable(f.ids) else None
                    idfn = f.ids if callable(f.ids) else None
                    cases = add([name], sets, ids, idfn, {name})
                    parametrized.add(name)
                    break
                if name not in f.argnames:
                    break
        # then parametrize marks, closest decorator last
        for m in pmarks:
            args = list(m.args)
            kw = dict(m.kwargs)
            if "argnames" in kw:
                args.insert(0, kw.pop("argnames"))
            if "argvalues" in kw:
                args.insert(1, kw.pop("argvalues"))
            names, sets = ParameterSet._for_parametrize(args[0], args[1], func, self.config, nodeid)
            ids = kw.get("ids")
            idfn = ids if callable(ids) else None
            ids = None if callable(ids) or ids is None else list(ids)
            indirect = kw.get("indirect", False)
            ind = set(names) if indirect is True else set(indirect or ())
            cases = add(list(names), sets, ids, idfn, ind)
        return cases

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

    def _listed(self, item, ctx, func, cls, nodeid, name, case, marks) -> dict:
        r = self._result(nodeid, item, "listed", time.perf_counter())
        if cls is not None:
            r["lineno"] = _def_line(func) or item.lineno  # the method, not its class
        all_marks = list(case.marks) + marks
        xfail = None
        if any(m.name == "xfail" for m in all_marks) or _attr(func, "__ok_xfail__") is not None:
            node = Node(nodeid, nodeid.split("::")[-1], name, func, cls, ctx.module, item.path, all_marks, self.config, case)
            try:
                xfail = self._xfail(node, all_marks, ctx)
            except Exception:  # noqa: BLE001 - a condition that fails is the run's to report
                xfail = None
        r["name"] = item.name
        r["xfail"] = xfail["reason"] if xfail is not None else None
        return r

    def _call_case(self, item, ctx, func, cls, nodeid, name, case, marks, lookup, closure, argnames, direct, static) -> dict:
        start = time.perf_counter()
        all_marks = list(case.marks) + marks
        out = io.StringIO()
        outcome, longrepr = PASSED, ""
        instance = None
        node = Node(nodeid, nodeid.split("::")[-1], name, func, cls, ctx.module, item.path, all_marks, self.config, case)
        with _maybe_capture(self.capture, out), self._warnings(all_marks):
            skip = self._skip_reason(node, all_marks, ctx)
            xfail = self._xfail(node, all_marks, ctx)
            if skip is not None:
                return self._result(nodeid, item, SKIPPED, start, longrepr=skip, output=out.getvalue())
            if xfail is not None and not xfail["run"]:
                return self._result(nodeid, item, XFAILED, start, longrepr=xfail["reason"], output=out.getvalue())
            run = None
            exc_info: BaseException | None = None
            try:
                if cls is not None:
                    instance = cls()
                    bound = func if static else func.__get__(instance)
                else:
                    bound = func
                run = _CaseRun(self, ctx, node, case, lookup, closure, instance)
                for n in closure:
                    if n not in direct and (n in lookup.defs or n == "request"):
                        run.get(n)
                kwargs = {a: run.get(a) for a in argnames}
            except BaseException as e:  # noqa: BLE001
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                outcome, longrepr, exc_info = self._setup_outcome(e)
            if outcome == PASSED:
                try:
                    self._invoke(bound, kwargs, run, closure, node)
                except BaseException as e:  # noqa: BLE001
                    if isinstance(e, (KeyboardInterrupt, SystemExit)):
                        raise
                    exc_info = e
                    kind = _outcome_kind(e)
                    if kind == "exit":
                        raise KeyboardInterrupt from e
                    outcome = kind or FAILED
                    longrepr = str(e) if kind in (SKIPPED, XFAILED) else _format_exc(e, "call")
            if xfail is None and len(node.own_markers) > len(all_marks):
                # As in pytest: a fixture or the test may have added an xfail mark while running.
                xfail = self._xfail(node, node.own_markers, ctx)
            if xfail is not None and outcome in (PASSED, FAILED, ERROR):
                outcome, longrepr = self._apply_xfail(xfail, outcome, longrepr, exc_info)
            errors = self.manager.finish("function")
            if errors and outcome in (PASSED, SKIPPED, XFAILED, XPASSED):
                outcome = ERROR
                longrepr = "\n".join(_format_exc(e, "teardown") for e in errors)
        return self._result(nodeid, item, outcome, start, longrepr=longrepr, output=out.getvalue())

    def _setup_outcome(self, e: BaseException):
        kind = _outcome_kind(e)
        if kind == SKIPPED:
            return SKIPPED, str(e), e
        if kind == XFAILED:
            return XFAILED, str(e), e
        if kind == "exit":
            raise KeyboardInterrupt from e
        return ERROR, _format_exc(e, "setup"), e

    def _invoke(self, func, kwargs, run, closure, node) -> None:
        if inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(getattr(func, "__func__", None)):
            if "anyio_backend" in closure:
                from anyio.pytest_plugin import extract_backend_and_options, get_runner

                backend = run.get("anyio_backend")
                name, options = extract_backend_and_options(backend)
                with get_runner(name, options) as runner:
                    runner.run_test(func, kwargs)
                return
            import asyncio

            asyncio.run(func(**kwargs))
            return
        result = func(**kwargs)
        if inspect.iscoroutine(result):
            import asyncio

            asyncio.run(result)

    # --- marks that decide whether a test runs ---

    def _eval(self, cond, node, ctx) -> bool:
        if isinstance(cond, str):
            import os as _os
            import platform

            namespace = {"os": _os, "sys": sys, "platform": platform, "config": self.config}
            if ctx.module is not None:
                namespace.update(vars(ctx.module))
            return bool(eval(cond, namespace))  # noqa: S307 - pytest does the same
        return bool(cond)

    def _skip_reason(self, node, marks, ctx) -> str | None:
        for m in marks:
            if m.name == "skip":
                return m.kwargs.get("reason", m.args[0] if m.args else "unconditional skip")
            if m.name == "skipif":
                conds = m.args or ([m.kwargs["condition"]] if "condition" in m.kwargs else [True])
                for cond in conds:
                    if self._eval(cond, node, ctx):
                        return m.kwargs.get("reason", f"condition: {cond}" if isinstance(cond, str) else "")
        return None

    def _xfail(self, node, marks, ctx) -> dict | None:
        for m in marks:
            if m.name != "xfail":
                continue
            conds = m.args or ([m.kwargs["condition"]] if "condition" in m.kwargs else [])
            if conds and not any(self._eval(c, node, ctx) for c in conds):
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


# Statements with a body that runs as the module is imported.
_BLOCKS = (ast.If, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)


def _scan(path: str, func_prefixes, class_prefixes) -> tuple[list[tuple[str, int, bool]], bool, _Marked | None]:
    """Tests (functions and classes) in a file, whether it may use a module/class fixture,
    and the marks that may be an ``xdist_group`` (None if there are none)."""
    with open(path, "rb") as f:
        source = f.read()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as e:
        return [("<module>", e.lineno or 1, False)], False, None
    found: list[tuple[str, int, bool]] = []
    high_scope = False
    marked = _Marked()

    def visit(body):
        nonlocal high_scope
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith(func_prefixes) and not _is_fixture(node):
                    found.append((node.name, node.lineno, False))
                    marked.add(node.name, node.decorator_list)
                high_scope = high_scope or any(_high_scope_fixture(d) for d in node.decorator_list)
            elif isinstance(node, ast.ClassDef):
                if node.name.startswith(class_prefixes):
                    found.append((node.name, node.lineno, True))
                    marked.add(node.name, node.decorator_list)
                    for sub in node.body:  # a class runs on one worker, so one grouped method groups it
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            marked.add(node.name, sub.decorator_list)
                        else:
                            marked.add(node.name, _pytestmark(sub))
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        high_scope = high_scope or any(_high_scope_fixture(d) for d in sub.decorator_list)
            elif isinstance(node, _BLOCKS):  # whatever a block defines is still module level
                visit(node.body)
                visit(getattr(node, "orelse", ()))
                for h in getattr(node, "handlers", ()):
                    visit(h.body)
                visit(getattr(node, "finalbody", ()))
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    visit(case.body)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:  # pytest also runs tests imported into a module
                    local = alias.asname or alias.name
                    if local.startswith(func_prefixes) or local.startswith(class_prefixes):
                        found.append((local, node.lineno, local.startswith(class_prefixes)))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                marked.add(None, _pytestmark(node))
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and t.id.startswith(func_prefixes) and isinstance(node.value, ast.Name):
                        found.append((t.id, node.lineno, False))  # test_x = some_other_test

    visit(tree.body)
    seen: set[str] = set()
    unique = []
    for entry in found:
        if entry[0] not in seen:
            seen.add(entry[0])
            unique.append(entry)
    if not marked.marks:
        return unique, high_scope, None
    marked.tree = tree  # only now: visit() refers to itself, so what it uses isn't freed right away
    return unique, high_scope, marked


class _Marked:
    """Marks in a file that may put a test in an ``xdist_group``: ``marks`` holds
    (test name, expression) pairs, with None for the whole module's ``pytestmark``."""

    __slots__ = ("tree", "marks")

    def __init__(self):
        self.tree: ast.Module | None = None
        self.marks: list[tuple[str | None, ast.expr]] = []

    def add(self, name: str | None, exprs) -> None:
        for e in exprs:
            # A call to something else (@pytest.mark.parametrize(...), @patch(...)) isn't a shared mark.
            if not isinstance(e, ast.Call) or _xdist_group(e):
                self.marks.append((name, e))


def _pytestmark(node) -> list:
    """The marks in ``pytestmark = ...``, in a module or a class; [] for any other statement."""
    if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
        return []
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if not any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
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
    return (_constant_names(value),)


def _is_fixture(node) -> bool:
    for d in node.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
        if name == "fixture":
            return True
    return False


def _high_scope_fixture(decorator) -> bool:
    if not isinstance(decorator, ast.Call):
        return False
    func = decorator.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name != "fixture":
        return False
    for kw in decorator.keywords:
        if kw.arg == "scope":
            if isinstance(kw.value, ast.Constant):
                return kw.value.value in _HIGH_SCOPES
            return True
    return False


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
    patterns = _ini_list(ini.get("python_files")) or INI_DEFAULTS["python_files"]
    return lambda name: any(fnmatch.fnmatch(name, p) for p in patterns)


def iter_compat_files(paths: list[str], root: str | None = None) -> Iterator[tuple[str, str, list, Any, Any]]:
    """(path, relpath, tests, high, grouped) for each test file: tests are (name, lineno, is_class).

    ``high()`` says whether the file may use a module, class or package fixture
    (its own or from a conftest.py), so a run keeps it on one worker. It's a
    function so the conftest.py files are only read when a run asks. So is
    ``grouped()``, the names of the tests marked ``pytest.mark.xdist_group``.
    """
    root = os.path.abspath(root or os.getcwd())
    ini_root, _, ini = find_ini(root)
    file_patterns = _ini_list(ini.get("python_files")) or INI_DEFAULTS["python_files"]
    func_prefixes = tuple(_ini_list(ini.get("python_functions")) or INI_DEFAULTS["python_functions"])
    class_prefixes = tuple(_ini_list(ini.get("python_classes")) or INI_DEFAULTS["python_classes"])
    norecurse = _ini_list(ini.get("norecursedirs"))
    by_dir: dict[str, bool] = {}

    def conftest_high(directory: str) -> bool:
        if directory not in by_dir:
            by_dir[directory] = any(_scan(c, (), ())[1] for c in _conftests_between(ini_root, directory))
        return by_dir[directory]

    marks = None

    def groups(path: str, tests: list, marked: _Marked | None) -> set[str]:
        nonlocal marks
        if marked is None:
            return set()
        if marks is None:
            from ok.marks import Marks

            pythonpath = tuple(os.path.join(ini_root, p) for p in _ini_list(ini.get("pythonpath")))
            marks = Marks(ini_root, _xdist_group, pythonpath)
        found = {name for name, expr in marked.marks if marks.names(expr, path, marked.tree)}
        return {name for name, _, _ in tests} if None in found else found

    def files():
        for p in paths:
            p = os.path.abspath(p)
            if os.path.isfile(p):
                yield p
            elif os.path.isdir(p):
                yield from _walk(p, file_patterns, norecurse)
            else:
                raise FileNotFoundError(p)

    for path in files():
        tests, high, marked = _scan(path, func_prefixes, class_prefixes)
        if tests:
            yield path, os.path.relpath(path, root), tests, (
                lambda high=high, d=os.path.dirname(path): high or conftest_high(d)
            ), lambda path=path, tests=tests, marked=marked: groups(path, tests, marked)


def iter_compat_batches(paths: list[str], keyword: str | None = None, root: str | None = None) -> Iterator[tuple[Item | list[Item], bool]]:
    """Like ``discover.iter_batches`` but finds pytest-style tests, including ``Test*`` classes.

    Tests in any ``xdist_group`` go to the worker that runs resource tests,
    one at a time. pytest-xdist does this only with ``--dist loadgroup``, and
    can run different groups at the same time.
    """
    for path, rel, tests, high, grouped in iter_compat_files(paths, root):
        items = []
        for name, lineno, is_class in tests:
            it = Item(path, name, lineno, rel)
            if keyword and keyword not in it.nodeid:
                continue
            items.append(it)
        if not items:
            continue
        groups = grouped()
        if high():
            yield items, any(i.name in groups for i in items)
        else:
            for item in items:
                yield item, item.name in groups
