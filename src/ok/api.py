"""The small public API that test code uses: fixtures, parametrize, skip."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any, Callable, Iterable

SCOPES = ("function", "module", "session")


class FixtureSpec:
    __slots__ = ("name", "scope")

    def __init__(self, name: str, scope: str):
        self.name = name
        self.scope = scope


def fixture(func: Callable | None = None, *, scope: str = "function", name: str | None = None):
    """Mark a function as a fixture.

    A fixture may ``return`` a value, or ``yield`` one and run teardown code
    after the yield. Scopes: ``function`` (default), ``module``, ``session``.

    A file using a ``module`` fixture runs on one worker, so the fixture runs
    once per module. ``session`` scope is per worker.
    """
    if scope not in SCOPES:
        raise ValueError(f"unknown fixture scope {scope!r}; use one of {SCOPES}")

    def mark(f: Callable) -> Callable:
        f.__ok_fixture__ = FixtureSpec(name or f.__name__, scope)
        return f

    return mark(func) if func is not None else mark


def parametrize(argnames: str, values: Iterable[Any], *, ids: Iterable[str] | None = None):
    """Run a test once per value.

    ``argnames`` is a comma separated string. With one name, each value is
    used as-is; with several, each value is a tuple. Stacking decorators gives
    the cross product. Expansion happens when the test *runs*, in the worker,
    not during discovery.
    """
    names = [n.strip() for n in argnames.split(",") if n.strip()]
    values = list(values)
    rows = [(v,) if len(names) == 1 else tuple(v) for v in values]
    for row in rows:
        if len(row) != len(names):
            raise ValueError(f"parametrize({argnames!r}): {row!r} does not have {len(names)} values")
    id_list = list(ids) if ids is not None else None

    def mark(f: Callable) -> Callable:
        layers = list(getattr(f, "__ok_params__", []))
        # Decorators apply bottom-up; insert at the front so the top decorator varies slowest.
        layers.insert(0, (names, rows, id_list))
        f.__ok_params__ = layers
        return f

    return mark


class Skipped(Exception):
    """Raised by :func:`skip` to stop a test and mark it skipped."""


def skip(reason: str = "") -> None:
    """Skip the current test (or fixture setup) right now."""
    raise Skipped(reason)
