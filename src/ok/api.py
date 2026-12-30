"""The small public API that test code uses: fixtures, parametrize, param, skip, xfail, resource,
startup and only_if."""

from __future__ import annotations

TYPE_CHECKING = False  # typing costs ~5ms to import; only type checkers need it

if TYPE_CHECKING:
    from typing import Any, Callable, Iterable

SCOPES = ("function", "module", "session")


class FixtureSpec:
    __slots__ = ("name", "scope", "resources", "startup")

    def __init__(self, name: str, scope: str, resources: tuple[str, ...] = (), startup: bool = False):
        self.name = name
        self.scope = scope
        self.resources = resources
        self.startup = startup  # made by @ok.startup: the value comes from the main process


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

    On a fixture, every test that uses the fixture (directly or through
    another fixture) runs once per value, and the fixture gets the value as
    an argument. A ``module`` or ``session`` fixture is set up once per value.

    ``argnames`` is a comma separated string. With one name, each value is
    used as-is; with several, each value is a tuple. A value can be wrapped
    in :func:`param` to give that case its own id or xfail mark. Stacking
    decorators gives the cross product. Expansion happens when the test *runs*, in the worker,
    not during discovery.
    """
    names = [n.strip() for n in argnames.split(",") if n.strip()]
    rows, extras = [], []
    for v in values:
        if isinstance(v, Param):
            row = v.values
            extras.append((v.id, v.xfail))
        else:
            row = (v,) if len(names) == 1 else tuple(v)
            extras.append((None, None))
        if len(row) != len(names):
            raise ValueError(f"parametrize({argnames!r}): {row!r} does not have {len(names)} values")
        rows.append(row)
    id_list = list(ids) if ids is not None else None

    def mark(f: Callable) -> Callable:
        layers = list(getattr(f, "__ok_params__", []))
        # Decorators apply bottom-up; insert at the front so the top decorator varies slowest.
        # A layer is (names, rows, ids, extras); extras holds (id, XfailSpec | None) per row.
        layers.insert(0, (names, rows, id_list, extras))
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


def startup(func: Callable | None = None, *, name: str | None = None):
    """Run a function once, in the main process, before ok looks for tests or starts workers.

    Put it in a ``conftest.py`` that covers the whole run (the one at the root,
    or one above the paths given to ok). Its return value, or the value it
    yields, becomes a fixture of the same name that every test, fixture and
    :func:`only_if` condition can ask for, in every worker. Code after a
    ``yield`` runs once the whole run is over.

    Workers each get a copy of the value, so it must be plain data that
    pickles (numbers, strings, sets, dicts, a ``SimpleNamespace``), not an
    open connection. A startup function takes no arguments.
    """

    def mark(f: Callable) -> Callable:
        f.__ok_fixture__ = FixtureSpec(name or f.__name__, "session", startup=True)
        return f

    return mark(func) if func is not None else mark


class OnlyIf:
    __slots__ = ("condition", "reason")

    def __init__(self, condition: Callable, reason: str | None):
        self.condition = condition
        self.reason = reason


def only_if(condition: Callable[..., Any], *, reason: str | None = None):
    """Run a test, fixture or parametrized case only when ``condition`` is true.

    ``condition`` is a function (a lambda or a named one). Its arguments are
    filled by name from :func:`startup` values and from the case's
    parametrize values: ``lambda db_server, index: index in db_server.index_types``.
    ok calls it once per case, before setting up any fixture. When it returns
    something false, the case is *deselected*: counted in the summary, not
    run, and not a failure.

    On a fixture, it applies to every test that uses the fixture, directly or
    through another fixture, and it can also take the fixture's own
    parametrize values. A condition that raises makes the test an error.
    """
    if not callable(condition):
        raise TypeError(
            "only_if takes a function that returns true to run, like "
            f"@ok.only_if(lambda db_server: db_server.version >= (17,)); got {condition!r}"
        )
    if reason is not None and (not isinstance(reason, str) or not reason.strip()):
        raise ValueError(f"only_if(reason=...) takes a non-empty string; got {reason!r}")
    spec = OnlyIf(condition, reason)

    def mark(f: Callable) -> Callable:
        f.__ok_only_if__ = tuple(getattr(f, "__ok_only_if__", ())) + (spec,)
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


def is_exception_types(value: Any) -> bool:
    """An exception class, or a tuple of one or more of them."""
    types = value if isinstance(value, tuple) else (value,)
    return bool(types) and all(isinstance(t, type) and issubclass(t, BaseException) for t in types)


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
    if raises is not None and not is_exception_types(raises):
        raise TypeError(f"xfail(raises=...) takes an exception class or a tuple of them; got {raises!r}")
    if isinstance(condition, str):
        raise TypeError(
            "xfail(condition=...) takes a bool, not a string; write the expression itself, "
            "like condition=sys.platform == 'win32'"
        )
    return XfailMark(XfailSpec(reason, raises) if condition else None)


_make_xfail = xfail  # param() has an argument named xfail


class XfailMark:
    """What :func:`xfail` returns: a decorator for a test, or a value for ``param(xfail=...)``."""

    __slots__ = ("spec",)

    def __init__(self, spec: XfailSpec | None):
        self.spec = spec  # None when the condition was false

    def __call__(self, f: Callable) -> Callable:
        if hasattr(f, "__ok_xfail__"):
            raise ValueError(f"{getattr(f, '__name__', f)!r} already has @ok.xfail; use one mark per test")
        f.__ok_xfail__ = self.spec
        return f


class Param:
    __slots__ = ("values", "id", "xfail")

    def __init__(self, values: tuple, id: str | None, xfail: XfailSpec | None):
        self.values = values
        self.id = id
        self.xfail = xfail

    def __repr__(self) -> str:
        return f"param{self.values!r}"


def param(*values: Any, id: str | None = None, xfail: str | XfailMark | None = None) -> Param:
    """One case for :func:`parametrize`, with its own id or xfail mark.

    ``ok.param(1, 2)`` gives one value per name. ``xfail="reason"`` marks just
    this case as expected to fail; ``xfail=ok.xfail("reason", raises=...,
    condition=...)`` takes the full mark. A case's own mark replaces the
    test's ``@ok.xfail`` for that case.
    """
    if id is not None and (not isinstance(id, str) or not id):
        raise ValueError(f"param(id=...) takes a non-empty string; got {id!r}")
    if xfail is None:
        spec = None
    elif isinstance(xfail, XfailMark):
        spec = xfail.spec
    elif isinstance(xfail, str):
        spec = _make_xfail(xfail).spec
    else:
        raise TypeError(f'param(xfail=...) takes a reason or ok.xfail("reason", ...); got {xfail!r}')
    return Param(values, id, spec)
