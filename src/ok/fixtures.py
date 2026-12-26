"""Fixture lookup, setup, caching and teardown, run inside a worker."""

from __future__ import annotations

from types import FunctionType

from ok.api import SCOPES, FixtureSpec, fixture

TYPE_CHECKING = False  # typing costs ~5ms to import; only type checkers need it
if TYPE_CHECKING:
    from typing import Any, Callable

# Kept out of the import of ok, which every run pays for: inspect (~8ms),
# pathlib, tempfile and shutil (~6ms) are imported where they're first needed.

_CO_GENERATOR = 0x20
_CO_VARKEYWORDS = 0x08


def _plain(func) -> bool:
    """A function whose code object tells the whole story of its signature."""
    return type(func) is FunctionType and "__wrapped__" not in func.__dict__ and "__signature__" not in func.__dict__


def arg_info(func) -> tuple[list[str], set[str], bool]:
    """(required argument names, every name it accepts by keyword, whether it takes **kwargs).

    "Required" means no default and not positional-only. Plain functions are
    read from their code object, several times faster than
    ``inspect.signature`` and with the same answer; anything else (wrapped
    functions, methods, objects with ``__signature__``) goes through inspect.
    """
    if _plain(func):
        code = func.__code__
        npos, nkw = code.co_argcount, code.co_kwonlyargcount
        names = code.co_varnames
        defaults = func.__defaults__ or ()
        kwdefaults = func.__kwdefaults__ or {}
        positional = names[code.co_posonlyargcount : npos]
        kwonly = names[npos : npos + nkw]
        required = list(names[code.co_posonlyargcount : npos - len(defaults)])
        required += [n for n in kwonly if n not in kwdefaults]
        return required, set(positional) | set(kwonly), bool(code.co_flags & _CO_VARKEYWORDS)
    import inspect

    params = inspect.signature(func).parameters.values()
    by_keyword = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    required = [p.name for p in params if p.kind in by_keyword and p.default is p.empty]
    accepted = {p.name for p in params if p.kind in by_keyword}
    return required, accepted, any(p.kind == p.VAR_KEYWORD for p in params)


def _is_generator_function(func) -> bool:
    if _plain(func):
        return bool(func.__code__.co_flags & _CO_GENERATOR)
    import inspect

    return inspect.isgeneratorfunction(func)


class FixtureError(Exception):
    """A problem with fixture definitions (unknown name, loop, bad scope)."""


class FixtureDef:
    def __init__(self, func: Callable, spec: FixtureSpec, origin: str):
        self.func = func
        self.name = spec.name
        self.scope = spec.scope
        self.origin = origin
        self.resources = spec.resources
        self.startup = spec.startup
        self.only_if = getattr(func, "__ok_only_if__", ())
        required, accepted, takes_kwargs = arg_info(func)
        # @ok.parametrize on the fixture: layers like a test's, values given by name.
        self.params = list(getattr(func, "__ok_params__", None) or ())
        self.param_names = {n for layer in self.params for n in layer[0]}
        self.argnames = required
        # Arguments that come from other fixtures (not this fixture's own params).
        self.fixture_args = [a for a in self.argnames if a not in self.param_names]
        self.bad_params = sorted(self.param_names - accepted) if not takes_kwargs else []

    def __repr__(self) -> str:
        return f"<fixture {self.name} scope={self.scope} from {self.origin}>"


def fixtures_in(namespace: dict[str, Any], origin: str) -> dict[str, FixtureDef]:
    found = {}
    for obj in namespace.values():
        spec = getattr(obj, "__ok_fixture__", None)
        if isinstance(spec, FixtureSpec) and callable(obj):
            found[spec.name] = FixtureDef(obj, spec, origin)
    return found


def param_ref(name: str, available: dict[str, FixtureDef]) -> tuple[FixtureDef, str] | None:
    """(fixture, param) for a ``fixture__param`` name like ``db__dialect``, else None.

    A real fixture with that name wins. The split is tried at each ``__``.
    """
    if name in available:
        return None
    i = name.find("__", 1)
    while i != -1:
        fdef = available.get(name[:i])
        if fdef is not None and name[i + 2 :] in fdef.param_names:
            return fdef, name[i + 2 :]
        i = name.find("__", i + 1)
    return None


def param_ref_problem(name: str, available: dict[str, FixtureDef]) -> str | None:
    """Why a name that looks like ``fixture__param`` isn't one, or None if it doesn't look like one."""
    if name in available:
        return None
    i = name.find("__", 1)
    while i != -1:
        prefix, param = name[:i], name[i + 2 :]
        fdef = available.get(prefix)
        if fdef is not None and param:
            if fdef.param_names:
                params = ", ".join(map(repr, sorted(fdef.param_names)))
                return f"{name!r}: fixture {prefix!r} has no parametrized argument {param!r} (it has {params})"
            return f"{name!r}: fixture {prefix!r} isn't parametrized, so there is no {param!r} to read"
        i = name.find("__", i + 1)
    return None


# --- built-in fixtures ------------------------------------------------------

_tmp_root: Path | None = None
_tmp_counter = 0


@fixture
def tmp_path():
    """A fresh empty directory for each test, removed after the run."""
    global _tmp_root, _tmp_counter
    if _tmp_root is None:
        import tempfile
        from pathlib import Path

        _tmp_root = Path(tempfile.mkdtemp(prefix="ok-"))
    _tmp_counter += 1
    p = _tmp_root / str(_tmp_counter)
    p.mkdir()
    yield p


def cleanup_tmp() -> None:
    if _tmp_root is not None:
        import shutil

        shutil.rmtree(_tmp_root, ignore_errors=True)


@fixture(name="check")
def _check_fixture():
    """``from ok import check`` without the import."""
    from ok.checks import check

    return check


BUILTINS = fixtures_in({"tmp_path": tmp_path, "check": _check_fixture}, "ok")


# --- runtime ----------------------------------------------------------------


class _Active:
    """A set-up fixture: its value plus the generator to finish for teardown."""

    __slots__ = ("value", "gen")

    def __init__(self, value: Any, gen: Any):
        self.value = value
        self.gen = gen


class FixtureManager:
    """Owns cached fixture values for one worker.

    Function scope lives for one test call. Module scope is cached per test
    module and torn down when the worker ends. Session scope is cached for the
    worker's life, so "session" fixtures run once per worker. Discovery keeps a
    file that may use a "module" fixture on one worker, so those run once.
    """

    def __init__(self) -> None:
        self._cache: dict[tuple, _Active] = {}
        self._teardown: dict[str, list[_Active]] = {s: [] for s in SCOPES}
        self._closures: dict[tuple[int, int], tuple[list[FixtureDef], set[str]]] = {}
        self._fparams: dict[str, dict[str, Any]] = {}
        self._given: dict[str, Any] = {}
        # Values of @ok.startup functions, run once in the main process (see _startup.py).
        self.startup_values: dict[str, Any] = {}

    def resolve(
        self,
        argnames: list[str],
        available: dict[str, FixtureDef],
        module_key: str,
        given: dict[str, Any],
        fparams: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Set up what a test asks for.

        ``given`` holds the test's parametrized values; ``fparams`` maps a
        fixture name to the values of its own ``@ok.parametrize`` for this case.
        """
        function_cache: dict[str, Any] = dict(given)
        self._fparams = fparams or {}
        self._given = given
        return {
            name: self._get(name, available, module_key, function_cache, stack=(), requester_scope="function")
            for name in argnames
        }

    def _param_value(self, fdef: FixtureDef, arg: str, function_cache: dict[str, Any]) -> Any:
        own = self._fparams.get(fdef.name, {})
        if arg in own:
            return own[arg]
        if arg in function_cache:  # the test's own parametrize gives this name, replacing the fixture's list
            return function_cache[arg]
        raise FixtureError(f"fixture {fdef.name!r}: no value for parametrized argument {arg!r}")

    def _param_key(self, fdef: FixtureDef, available, function_cache) -> tuple:
        """Which parametrized values a scoped fixture was set up with, so each value gets its own instance."""
        ckey = (id(fdef), id(available))
        found = self._closures.get(ckey)
        if found is None:
            closure, seen, todo = [], set(), list(fdef.fixture_args)
            reached = set(fdef.fixture_args)
            if fdef.params:
                closure.append(fdef)
            while todo:
                n = todo.pop()
                d = available.get(n)
                if n in seen:
                    continue
                if d is None:
                    ref = param_ref(n, available)
                    if ref is not None and ref[0] not in closure:
                        closure.append(ref[0])  # it reads db__dialect, so one instance per dialect
                    continue
                seen.add(n)
                if d.params:
                    closure.append(d)
                reached.update(d.fixture_args)
                todo.extend(d.fixture_args)
            found = self._closures[ckey] = (closure, reached)
        closure, reached = found
        if not closure and (not self._given or reached.isdisjoint(self._given)):
            return ()  # the usual case: nothing parametrized behind this fixture
        key = tuple(
            (d.name, tuple(_value_key(self._param_value(d, n, function_cache)) for n in sorted(d.param_names)))
            for d in closure
            # Skip fixtures this case doesn't set up: replaced by a test param of the same
            # name, or reached only through one that is.
            if d.name not in self._given and (d.name in self._fparams or d.param_names <= self._given.keys())
        )
        # A test param that replaces a fixture this one depends on, or that it takes by name.
        replaced = sorted(n for n in self._given if n in reached)
        return key + tuple((n, _value_key(self._given[n])) for n in replaced)

    def _get(self, name, available, module_key, function_cache, stack, requester_scope):
        if name in function_cache:
            return function_cache[name]
        if name in stack:
            raise FixtureError(f"fixture loop: {' -> '.join(stack + (name,))}")
        fdef = available.get(name)
        if fdef is None:
            ref = param_ref(name, available)
            if ref is not None:  # db__dialect: the value db was parametrized with, read-only
                owner, param = ref
                if owner.name in self._given:
                    raise FixtureError(
                        f"{name!r} reads a param of fixture {owner.name!r}, but the test replaces "
                        f"{owner.name!r} with its own parametrize"
                    )
                return self._param_value(owner, param, function_cache)
            problem = param_ref_problem(name, available)
            if problem:
                raise FixtureError(problem)
            known = ", ".join(sorted(available)) or "none"
            raise FixtureError(f"fixture {name!r} not found (available: {known})")
        if fdef.startup:
            if fdef.name in self.startup_values:
                return self.startup_values[fdef.name]
            raise FixtureError(_startup_missing(fdef))
        if SCOPES.index(fdef.scope) < SCOPES.index(requester_scope):
            raise FixtureError(
                f"{requester_scope}-scoped fixture {stack[-1]!r} cannot use {fdef.scope}-scoped fixture {name!r}"
            )

        key = None
        if fdef.scope != "function":
            pkey = self._param_key(fdef, available, function_cache)
            key = (id(fdef.func), pkey) if fdef.scope == "session" else (id(fdef.func), module_key, pkey)
            if key in self._cache:
                return self._cache[key].value

        kwargs = {
            arg: self._get(arg, available, module_key, function_cache, stack + (name,), fdef.scope)
            for arg in fdef.fixture_args
        }
        if fdef.param_names:
            for arg in fdef.param_names:
                kwargs[arg] = self._param_value(fdef, arg, function_cache)
        active = _start(fdef, kwargs)
        self._teardown[fdef.scope].append(active)
        if key is not None:
            self._cache[key] = active
        else:
            function_cache[name] = active.value
        return active.value

    def finish(self, scope: str) -> list[BaseException]:
        """Tear down every fixture of a scope, newest first. Returns errors."""
        errors = []
        stack = self._teardown[scope]
        while stack:
            active = stack.pop()
            if active.gen is None:
                continue
            try:
                next(active.gen)
            except StopIteration:
                pass
            except BaseException as e:  # noqa: BLE001 - reported, not swallowed
                errors.append(e)
            else:
                errors.append(FixtureError(f"fixture {active.gen.__name__!r} yielded more than once"))
        if scope != "function":
            self._cache = {k: v for k, v in self._cache.items() if v in self._teardown[scope]}
        return errors

    def finish_all(self) -> list[BaseException]:
        errors = []
        for scope in reversed(SCOPES):
            errors += self.finish(scope)
        return errors


def _startup_missing(fdef: FixtureDef) -> str:
    return (
        f"startup function {fdef.name!r} ({fdef.origin}) didn't run: @ok.startup works in a conftest.py "
        "that covers the whole run, at the root or above the paths given to ok, and not with --pytest-compat"
    )


def _value_key(value: Any) -> Any:
    """A cache key for a parametrized value: the value if hashable, else its identity."""
    try:
        hash(value)
    except TypeError:
        return ("id", id(value))
    return (type(value), value)


def _start(fdef: FixtureDef, kwargs: dict[str, Any]) -> _Active:
    if _is_generator_function(fdef.func):
        gen = fdef.func(**kwargs)
        try:
            value = next(gen)
        except StopIteration:
            raise FixtureError(f"fixture {fdef.name!r} did not yield a value") from None
        return _Active(value, gen)
    return _Active(fdef.func(**kwargs), None)
