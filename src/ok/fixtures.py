"""Fixture lookup, setup, caching and teardown, run inside a worker."""

from __future__ import annotations

import inspect
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from ok.api import SCOPES, FixtureSpec, fixture


class FixtureError(Exception):
    """A problem with fixture definitions (unknown name, loop, bad scope)."""


class FixtureDef:
    def __init__(self, func: Callable, spec: FixtureSpec, origin: str):
        self.func = func
        self.name = spec.name
        self.scope = spec.scope
        self.origin = origin
        self.resources = spec.resources
        self.argnames = [
            p.name
            for p in inspect.signature(func).parameters.values()
            if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.default is p.empty
        ]

    def __repr__(self) -> str:
        return f"<fixture {self.name} scope={self.scope} from {self.origin}>"


def fixtures_in(namespace: dict[str, Any], origin: str) -> dict[str, FixtureDef]:
    found = {}
    for obj in namespace.values():
        spec = getattr(obj, "__ok_fixture__", None)
        if isinstance(spec, FixtureSpec) and callable(obj):
            found[spec.name] = FixtureDef(obj, spec, origin)
    return found


# --- built-in fixtures ------------------------------------------------------

_tmp_root: Path | None = None
_tmp_counter = 0


@fixture
def tmp_path():
    """A fresh empty directory for each test, removed after the run."""
    global _tmp_root, _tmp_counter
    if _tmp_root is None:
        _tmp_root = Path(tempfile.mkdtemp(prefix="ok-"))
    _tmp_counter += 1
    p = _tmp_root / str(_tmp_counter)
    p.mkdir()
    yield p


def cleanup_tmp() -> None:
    if _tmp_root is not None:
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

    def resolve(
        self, argnames: list[str], available: dict[str, FixtureDef], module_key: str, given: dict[str, Any]
    ) -> dict[str, Any]:
        """Set up what a test asks for. ``given`` holds parametrized values."""
        function_cache: dict[str, Any] = dict(given)
        return {
            name: self._get(name, available, module_key, function_cache, stack=(), requester_scope="function")
            for name in argnames
        }

    def _get(self, name, available, module_key, function_cache, stack, requester_scope):
        if name in function_cache:
            return function_cache[name]
        if name in stack:
            raise FixtureError(f"fixture loop: {' -> '.join(stack + (name,))}")
        fdef = available.get(name)
        if fdef is None:
            known = ", ".join(sorted(available)) or "none"
            raise FixtureError(f"fixture {name!r} not found (available: {known})")
        if SCOPES.index(fdef.scope) < SCOPES.index(requester_scope):
            raise FixtureError(
                f"{requester_scope}-scoped fixture {stack[-1]!r} cannot use {fdef.scope}-scoped fixture {name!r}"
            )

        key = None
        if fdef.scope == "session":
            key = (id(fdef.func),)
        elif fdef.scope == "module":
            key = (id(fdef.func), module_key)
        if key is not None and key in self._cache:
            return self._cache[key].value

        kwargs = {
            arg: self._get(arg, available, module_key, function_cache, stack + (name,), fdef.scope)
            for arg in fdef.argnames
        }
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


def _start(fdef: FixtureDef, kwargs: dict[str, Any]) -> _Active:
    if inspect.isgeneratorfunction(fdef.func):
        gen = fdef.func(**kwargs)
        try:
            value = next(gen)
        except StopIteration:
            raise FixtureError(f"fixture {fdef.name!r} did not yield a value") from None
        return _Active(value, gen)
    return _Active(fdef.func(**kwargs), None)
