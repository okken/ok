"""A cache of each test file's listing, so ``ok --collect-only`` can skip files that haven't changed.

Listing a suite is mostly Python importing test files and what they import.
An editor lists often, usually with nothing changed, so ok keeps what it
found for each file in ``__pycache__/<name>.ok-list<N>.json`` next to it and
uses that while nothing it depends on has changed. A file read from the
cache is neither parsed nor imported.

An entry is used only while all of these are unchanged (size and mtime):

* the test file itself, and each ``conftest.py`` between it and the root;
* every module under the root that was imported by the time the file was
  listed (helpers, the project's own package when it is installed from the
  checkout), except test files and conftest.py files, which have entries
  or stamps of their own; a parametrize list built in a helper module is
  covered this way;
* ok's own source, the root and Python's version;
* with ``--pytest-compat``, the ini file (pytest.ini, pyproject.toml, ...)
  that sets python_files, filterwarnings and the like. Those listings are
  kept in ``<name>.ok-list<N>-compat.json``, beside ok's own, since the same
  file lists differently in the two modes.

An entry with conditions left unchecked (written with ``--no-startup``) is
used only with ``--no-startup``; any other entry serves both ways, since a
listing without startup functions gives the same cases either way.

Only files listed without errors are kept, so an import that failed is
tried again next time. Nothing is cached when startup functions ran with
values, since ``only_if`` conditions can depend on them. Like ``.pyc``
files, nothing is written when ``PYTHONDONTWRITEBYTECODE`` is set.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys

VERSION = 1
_SUFFIX = f".ok-list{VERSION}"
_OK_DIR = os.path.dirname(os.path.abspath(__file__))


def _stamp(path: str) -> list | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _cache_path(path: str, tag: str = "") -> str:
    directory, name = os.path.split(path)
    return os.path.join(directory, "__pycache__", f"{name[:-3]}{_SUFFIX}{tag}.json")


def _ok_stamp() -> list:
    """Changes whenever ok's own code does, so a new ok never reads an old ok's entries."""
    from ok import __version__

    stamps = [_stamp(os.path.join(_OK_DIR, name)) for name in os.listdir(_OK_DIR) if name.endswith(".py")]
    return [__version__, max(stamp[1] for stamp in stamps if stamp)]


class ListCache:
    def __init__(
        self, root: str, allow_unchecked: bool = False, is_test_file=None, extra: list | None = None, tag: str = ""
    ):
        from ok.discover import is_test_file as default

        self.is_test_file = is_test_file or default
        self.root = os.path.abspath(root)
        self.prefix = self.root + os.sep
        # extra: more that has to match, e.g. ["pytest-compat", the ini file and its stamp]
        self.key = [VERSION, self.root, list(sys.version_info[:2]), _ok_stamp(), *(extra or [])]
        self.tag = tag  # in the file name, so --pytest-compat listings sit beside ok's own
        self.allow_unchecked = allow_unchecked  # take listings with conditions that weren't checked
        self.write = not sys.dont_write_bytecode
        self._stamps: dict[str, list | None] = {}  # each path is looked at once per run
        self._skip = self._library_dirs()
        self._seen_modules = 0
        self._deps: set[str] = set()

    # --- reading --------------------------------------------------------

    def _stamp(self, path: str) -> list | None:
        if path not in self._stamps:
            self._stamps[path] = _stamp(path)
        return self._stamps[path]

    def load(self, path: str, conftests: list[str]) -> dict | None:
        """The cached listing of ``path`` ({"tests", "records", "ignored"}), or None if it may be stale."""
        try:
            with open(_cache_path(path, self.tag), encoding="utf-8") as f:
                entry = json.load(f)
        except (OSError, ValueError):
            return None
        fresh = (
            isinstance(entry, dict)
            and entry.get("key") == self.key
            and entry.get("file") == self._stamp(path)
            and entry.get("conftests") == [[c, self._stamp(c)] for c in conftests]
            and all(self._stamp(p) == s for p, s in entry.get("deps", ()))
            and (self.allow_unchecked or not entry.get("unchecked"))
        )
        return entry if fresh else None

    # --- writing --------------------------------------------------------

    def _library_dirs(self) -> tuple[str, ...]:
        """Where installed packages live: modules there aren't the project's own."""
        import sysconfig

        paths = sysconfig.get_paths()
        dirs = {sys.prefix, sys.base_prefix, sys.exec_prefix}
        dirs |= {paths.get(name) for name in ("purelib", "platlib", "stdlib", "platstdlib")}
        return tuple(os.path.abspath(d) + os.sep for d in dirs if d)

    def _project_modules(self) -> set[str]:
        """Files of modules under the root imported so far, apart from test files, conftest.py and ok."""
        names = list(sys.modules)
        for name in names[self._seen_modules:]:
            filename = getattr(sys.modules.get(name), "__file__", None)
            if not filename:
                continue
            filename = os.path.abspath(filename)
            base = os.path.basename(filename)
            if base == "conftest.py" or self.is_test_file(base):
                continue
            if (
                filename.startswith(self.prefix)
                and not filename.startswith(self._skip)
                and not filename.startswith(_OK_DIR)
                and os.sep + "site-packages" + os.sep not in filename
            ):
                self._deps.add(filename)
        self._seen_modules = len(names)
        return self._deps

    def store(self, path: str, conftests: list[str], tests: list, records: list[dict],
              ignored: list = ()) -> None:
        """Keep the listing of a file that was just imported and listed without errors."""
        deps = self._project_modules()
        if not self.write:
            return
        entry = {
            "key": self.key,
            "file": self._stamp(path),
            "conftests": [[c, self._stamp(c)] for c in conftests],
            "deps": [[p, self._stamp(p)] for p in sorted(deps)],
            "tests": tests,
            "unchecked": any(r.get("unchecked") for r in records),
            "records": records,
            "ignored": ignored,
        }
        target = _cache_path(path, self.tag)
        tmp = f"{target}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(entry, f, separators=(",", ":"))
            os.replace(tmp, target)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
