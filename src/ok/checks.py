"""Soft checks: record a failure and keep the test running.

    from ok import check

    def test_user():
        user = load_user()
        with check:
            assert user.name == "Ada"
        with check("needs admin"):
            assert "admin" in user.roles

Every failed check is kept on the test's result, and the test fails at the
end with all of them listed. A plain ``assert`` still stops the test.

How it fits ok: the executor opens a record before a test's setup and closes
it after the test's teardown. A worker process runs one test at a time, so
"the current test" is one module level variable. Threads that a test starts
log into the same record (guarded by a lock), and the failures travel back
from workers inside the normal result dict, as plain data.
"""

from __future__ import annotations

import os
import sys
from _thread import allocate_lock

TYPE_CHECKING = False  # typing costs ~5ms to import; only type checkers need it

if TYPE_CHECKING:
    from re import Pattern
    from types import FrameType, TracebackType
    from typing import Any

from ok.api import Skipped, is_exception_types

_OK_DIR = os.path.dirname(os.path.abspath(__file__))

#: How many failed checks are written out in full for one test. The rest are
#: counted. All of them stay on the result.
MAX_SHOWN = 20


class _Record:
    __slots__ = ("root", "failures", "lock")

    def __init__(self, root: str):
        self.root = root
        self.failures: list[dict] = []
        self.lock = allocate_lock()


_current: _Record | None = None


# --- used by the executor ---------------------------------------------------


def begin(root: str) -> None:
    """Start collecting failed checks for the test about to run."""
    global _current
    _current = _Record(root)


def end() -> list[dict]:
    """Stop collecting and return the failed checks, oldest first."""
    global _current
    record, _current = _current, None
    if record is None:
        return []
    with record.lock:
        return list(record.failures)


def format_failures(failures: list[dict]) -> str:
    """Text for a test's report: each failed check, then the count."""
    lines = []
    for f in failures[:MAX_SHOWN]:
        lines.append(f"check failed: {f['message']}")
        if f["path"]:
            where = f"  {f['path']}:{f['lineno']} in {f['function']}"
            if f["source"]:
                where += f" -> {f['source']}"
            lines.append(where)
        for name, text in f["locals"]:
            lines.append(f"      {name} = {text}")
    hidden = len(failures) - MAX_SHOWN
    if hidden > 0:
        lines.append(f"... and {hidden} more")
    lines.append(f"{len(failures)} failed check{'s' if len(failures) != 1 else ''}")
    return "\n".join(lines)


# --- recording ----------------------------------------------------------------


def in_ok(frame: FrameType) -> bool:
    """Whether the frame is ok's own code, which tracebacks leave out."""
    return frame.f_code.co_filename.startswith(_OK_DIR)


def _shown(frame: FrameType) -> bool:
    """User code that does not ask to be hidden."""
    return not in_ok(frame) and not frame.f_locals.get("__tracebackhide__")


def _user_frame(frame: FrameType | None) -> FrameType | None:
    """The first frame that is shown, going out from ``frame``."""
    while frame is not None and not _shown(frame):
        frame = frame.f_back
    return frame


def _log(message: str, frame: FrameType | None, with_locals: bool = False, lineno: int = 0) -> None:
    __tracebackhide__ = True
    record = _current
    if record is None:
        # Not inside a test (module import, or session teardown): there is no
        # test to attach this to, so fail the ordinary way.
        raise AssertionError(f"check failed outside a test: {message}")
    if not lineno:
        frame = _user_frame(frame)
    entry = {"message": message, "path": "", "lineno": 0, "function": "", "source": "", "locals": []}
    if frame is not None:
        import linecache  # only on failure: keeps ``import ok`` cheap

        filename = frame.f_code.co_filename
        try:
            path = os.path.relpath(filename, record.root)
        except ValueError:  # another drive on Windows
            path = filename
        entry["path"] = path
        lineno = lineno or frame.f_lineno
        entry["lineno"] = lineno
        entry["function"] = frame.f_code.co_name
        entry["source"] = linecache.getline(filename, lineno).strip()
        if with_locals:
            entry["locals"] = shown_locals(frame)
    with record.lock:
        record.failures.append(entry)


def shown_locals(frame: FrameType) -> list[tuple[str, str]]:
    """(name, repr) of a frame's locals, without the hidden ones assert rewriting adds."""
    return [(name, _safe_repr(value)) for name, value in frame.f_locals.items() if not name.startswith("@")]


def _safe_repr(value: Any, limit: int = 200) -> str:
    try:
        text = repr(value)
    except Exception as e:  # noqa: BLE001
        text = f"<repr failed: {e!r}>"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _exc_text(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _innermost(tb: TracebackType | None) -> tuple[FrameType | None, int]:
    """The deepest traceback entry in user code: its frame and line."""
    found: tuple[FrameType | None, int] = (None, 0)
    while tb is not None:
        if _shown(tb.tb_frame):
            found = (tb.tb_frame, tb.tb_lineno)
        tb = tb.tb_next
    return found


def _log_exception(exc: BaseException, tb: TracebackType | None, msg: str = "") -> None:
    frame, lineno = _innermost(tb)
    text = _exc_text(exc)
    if msg:
        text = f"{text}: {msg}"
    if frame is None:
        _log(text, sys._getframe(2))
        return
    # ok does not rewrite asserts, so a bare ``assert`` gets the failing
    # line's locals, just as an ordinary failing test does.
    _log(text, frame, with_locals=isinstance(exc, AssertionError), lineno=lineno)


def _soft(exc_type: type[BaseException] | None) -> bool:
    """Only ordinary exceptions become failed checks.

    ``ok.skip()``, KeyboardInterrupt, SystemExit and GeneratorExit keep their
    usual meaning inside a check block.
    """
    return exc_type is not None and issubclass(exc_type, Exception) and not issubclass(exc_type, Skipped)


# --- the public object --------------------------------------------------------


class _Block:
    """``with check("why"):`` - a check block with a message."""

    __slots__ = ("msg",)

    def __init__(self, msg: str):
        self.msg = msg

    def __enter__(self) -> _Block:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if not _soft(exc_type):
            return False
        _log_exception(exc, tb, self.msg)
        return True


class Raised:
    """What ``ok.raises`` gives back: the exception, once the block ends."""

    __slots__ = ("value",)

    def __init__(self) -> None:
        self.value: BaseException | None = None


class _Raises:
    __slots__ = ("expected", "match", "info")

    def __init__(self, expected, match):
        self.expected = expected
        self.match = match
        self.info = Raised()

    def __enter__(self) -> Raised:
        return self.info

    def __exit__(self, exc_type, exc, tb) -> bool:
        __tracebackhide__ = True
        names = _names(self.expected)
        if exc_type is None:
            raise AssertionError(f"did not raise {names}")
        if not issubclass(exc_type, self.expected):
            return False  # not what was expected: let it through as it is
        if self.match is not None:
            import re  # only when asked for

            if not re.search(self.match, str(exc)):
                pattern = getattr(self.match, "pattern", self.match)
                raise AssertionError(f"{exc_type.__name__}: {str(exc)!r} does not match {pattern!r}") from exc
        self.info.value = exc
        return True


def raises(
    expected: type[BaseException] | tuple[type[BaseException], ...],
    *,
    match: str | Pattern[str] | None = None,
) -> _Raises:
    """``with ok.raises(ValueError):`` fails the test, right there, unless the
    block raises ``expected`` (a class or a tuple of them).

    A different exception passes through unchanged. ``match`` is a regular
    expression that must be found in ``str(exception)``. The object it gives
    back holds the exception in ``.value``. For a failure that lets the test
    go on, put it inside a ``with check:`` block.
    """
    if not is_exception_types(expected):
        raise TypeError(f"ok.raises() needs exception classes, got {expected!r}")
    if match is not None and not isinstance(match, str) and not hasattr(match, "search"):
        raise TypeError(f"ok.raises(match=...) takes a string or a compiled pattern, got {match!r}")
    return _Raises(expected, match)


def _names(expected) -> str:
    if isinstance(expected, tuple):
        return " or ".join(e.__name__ for e in expected)
    return expected.__name__


class Check:
    """Soft checks: ``with check:`` records an exception raised in the block
    and lets the test go on. Import it as ``from ok import check``, or ask for
    the ``check`` fixture.
    """

    def __enter__(self) -> Check:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if not _soft(exc_type):
            return False
        _log_exception(exc, tb)
        return True

    def __call__(self, msg: str = "") -> _Block:
        """``with check("what this is about"):`` adds a message to a failure."""
        return _Block(msg)


check = Check()
