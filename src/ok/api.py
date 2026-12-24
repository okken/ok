"""The small public API that test code uses: fixtures, parametrize, skip, xfail, resource."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any, Callable, Iterable

SCOPES = ("function", "module", "session")


class FixtureSpec:
    __slots__ = ("name", "scope", "resources")

    def __init__(self, name: str, scope: str, resources: tuple[str, ...] = ()):
        self.name = name
        self.scope = scope
        self.resources = resources


def _resource_names(value: str | Iterable[str] | None, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    try:
        names = (value,) if isinstance(value, str) else tuple(value)
    except TypeError:
        raise ValueError(f"{where}: resource must be a name or several names, got {value!r}") from None
    for n in names:
        if not isinstance(n, str) or not n:
            raise ValueError(f"{where}: resource names must be non-empty strings, got {n!r}")
    return names


def fixture(
    func: Callable | None = None,
    *,
    scope: str = "function",
    name: str | None = None,
    resource: str | Iterable[str] | None = None,
):
    """Mark a function as a fixture.

    A fixture may ``return`` a value, or ``yield`` one and run teardown code
    after the yield. Scopes: ``function`` (default), ``module``, ``session``.

    A file using a ``module`` fixture runs on one worker, so the fixture runs
    once per module. ``session`` scope is per worker.

    ``resource`` names something with state that tests must not use at the
    same time, like ``"db"`` or ``"instrument"`` (a string or several). Every
    test that uses the fixture, directly or through another fixture, runs on
    one worker, one at a time, while other tests stay parallel. A ``session``
    fixture with a resource is set up once for the whole run.
    """
    if scope not in SCOPES:
        raise ValueError(f"unknown fixture scope {scope!r}; use one of {SCOPES}")
    resources = _resource_names(resource, "fixture")

    def mark(f: Callable) -> Callable:
        f.__ok_fixture__ = FixtureSpec(name or f.__name__, scope, resources)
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


def resource(*names: str):
    """Mark a test as using a shared resource that has no fixture.

    ``@ok.resource("db")`` keeps the test off other workers' ``"db"`` tests,
    the same as using a fixture declared with ``resource="db"``.
    """
    resources = _resource_names(names, "resource")
    if not resources:
        raise ValueError("resource() needs at least one name")

    def mark(f: Callable) -> Callable:
        f.__ok_resources__ = tuple(getattr(f, "__ok_resources__", ())) + resources
        return f

    return mark


class Skipped(Exception):
    """Raised by :func:`skip` to stop a test and mark it skipped."""


def skip(reason: str = "") -> None:
    """Skip the current test (or fixture setup) right now."""
    raise Skipped(reason)


class XfailSpec:
    __slots__ = ("reason", "raises")

    def __init__(self, reason: str, raises: type[BaseException] | tuple[type[BaseException], ...] | None):
        self.reason = reason
        self.raises = raises


def _is_exception_type(value: Any) -> bool:
    return isinstance(value, type) and issubclass(value, BaseException)


def xfail(
    reason: str,
    *,
    raises: type[BaseException] | tuple[type[BaseException], ...] | None = None,
    condition: bool = True,
):
    """Mark a test as expected to fail, for the given reason.

    The test still runs. If it fails, it is reported as ``xfailed`` and
    doesn't fail the run. If it passes, that is a failure: the bug may be
    fixed, so the mark should come off.

    ``raises`` (an exception class or a tuple of them) narrows what counts as
    the expected failure; any other exception, or failed checks with no
    exception, fail the test as usual. ``condition`` is a plain bool, like
    ``sys.platform == "win32"``; when it is false the mark does nothing.

    Errors in fixture setup or teardown are reported as errors, not hidden.
    """
    if callable(reason) and not isinstance(reason, str):
        raise TypeError('xfail needs a reason: use @ok.xfail("why it fails")')
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"xfail needs a reason, a non-empty string; got {reason!r}")
    if raises is not None:
        types = raises if isinstance(raises, tuple) else (raises,)
        if not types or not all(_is_exception_type(t) for t in types):
            raise TypeError(f"xfail(raises=...) takes an exception class or a tuple of them; got {raises!r}")
    if isinstance(condition, str):
        raise TypeError(
            "xfail(condition=...) takes a bool, not a string; write the expression itself, "
            "like condition=sys.platform == 'win32'"
        )
    active = bool(condition)

    def mark(f: Callable) -> Callable:
        if hasattr(f, "__ok_xfail__"):
            raise ValueError(f"{getattr(f, '__name__', f)!r} already has @ok.xfail; use one mark per test")
        f.__ok_xfail__ = XfailSpec(reason, raises) if active else None
        return f

    return mark
