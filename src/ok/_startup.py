"""``@ok.startup``: code that runs once, in the main process, before ok looks for tests.

The runner calls :func:`begin` before discovery and before any worker
starts. It looks for ``conftest.py`` files that cover the whole run: those
from the root down to each path given to ok. Only a file whose text mentions
``startup`` is imported, so a suite without startup code pays a few stats and
reads. Each startup function runs once; its value goes to every worker (a
copy, so it must pickle) and becomes a fixture of the same name. Code after a
``yield`` runs in :meth:`Startup.finish`, once the run is over.
"""

from __future__ import annotations

import os

from ok.discover import _conftests_between
from ok.execute import PRELOADED, _format_exc, import_file
from ok.fixtures import FixtureDef, _start


class StartupFailed(Exception):
    """A startup function failed, so no test runs. The message is ready to print."""


class Startup:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}
        self._active: list = []

    def finish(self) -> list[str]:
        """Run the code after each startup function's ``yield``, newest first. Returns errors."""
        errors = []
        while self._active:
            name, active = self._active.pop()
            if active.gen is None:
                continue
            try:
                next(active.gen)
            except StopIteration:
                pass
            except BaseException as e:  # noqa: BLE001 - reported, not swallowed
                errors.append(f"[startup {name!r} teardown]\n" + _format_exc(e, "teardown"))
            else:
                errors.append(f"[startup {name!r} teardown] it yielded more than once")
        return errors


def startup_conftests(root: str, paths: list[str]) -> list[str]:
    """conftest.py files from the root down to each given path that mention ``startup``, root first.

    Raises StartupFailed for one that can't be read.
    """
    root = os.path.abspath(root)
    found: list[str] = []
    for p in paths:
        p = os.path.abspath(p)
        directory = p if os.path.isdir(p) else os.path.dirname(p)
        for c in reversed(_conftests_between(root, directory)):
            if c in found:
                continue
            try:
                with open(c, "rb") as f:
                    mentions = b"startup" in f.read()
            except OSError as e:
                raise StartupFailed(f"[startup] couldn't read {os.path.relpath(c, root)}: {e}") from None
            if mentions:
                found.append(c)
    return found


def begin(root: str, paths: list[str], rewrite: bool = False) -> Startup | None:
    """Run every startup function; None when there are none. Raises StartupFailed."""
    files = startup_conftests(root, paths)
    if not files:
        return None
    started = Startup()
    try:
        for path in files:
            try:
                module = PRELOADED.get(path) or import_file(root, path, rewrite)
            except BaseException as e:  # noqa: BLE001
                raise StartupFailed(f"[startup] couldn't import {os.path.relpath(path, root)}\n"
                                    + _format_exc(e, "import")) from None
            PRELOADED[path] = module
            for obj in list(vars(module).values()):
                spec = getattr(obj, "__ok_fixture__", None)
                if not getattr(spec, "startup", False) or not callable(obj):
                    continue
                _run_one(started, FixtureDef(obj, spec, path), root)
    except BaseException:
        started.finish()  # tear down the ones that did start
        raise
    return started


def _run_one(started: Startup, fdef: FixtureDef, root: str) -> None:
    where = os.path.relpath(fdef.origin, root)
    if fdef.name in started.values:
        raise StartupFailed(f"[startup] two startup functions are named {fdef.name!r}; the second is in {where}")
    if fdef.argnames:
        raise StartupFailed(
            f"[startup] startup function {fdef.name!r} ({where}) takes "
            f"{', '.join(map(repr, fdef.argnames))}; startup functions take no arguments"
        )
    try:
        active = _start(fdef, {})
    except BaseException as e:  # noqa: BLE001
        raise StartupFailed(f"[startup] startup function {fdef.name!r} ({where}) failed, so no tests ran\n"
                            + _format_exc(e, "startup")) from None
    started._active.append((fdef.name, active))
    import pickle  # only for suites with startup code

    try:
        pickle.dumps(active.value)
    except Exception as e:  # noqa: BLE001
        raise StartupFailed(
            f"[startup] startup function {fdef.name!r} ({where}) gave a value ok can't copy to workers "
            f"({type(e).__name__}: {e}). Give back plain data, like numbers, strings, sets, dicts or a "
            "SimpleNamespace; open a connection in a fixture instead."
        ) from None
    started.values[fdef.name] = active.value
