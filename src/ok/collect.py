"""``ok --collect-only``: list the tests a run would run, without running them.

ok has no collection phase of its own: a run finds test functions by reading
files and works out parametrized cases as it goes. Listing every case means
doing that up front, so this imports each test file (and its conftest.py
files), works out its cases the same way the executor does, and checks
``@ok.only_if`` conditions. ``@ok.startup`` functions run first, as they do
before a run, because conditions need their values. No fixture is set up and
no test is called.

``--no-startup`` skips the startup functions, for editors that list tests
often and shouldn't reach a server or an instrument each time. Conditions
that take only parametrize values are still checked; those that need a
startup value are listed as unchecked, and a run decides them.

What each file lists is cached (see ``listcache.py``) when no startup values
are in play, so a file that hasn't changed is neither parsed nor imported.

With ``--pytest-compat`` the files, tests and cases are found the way a
compat run finds them (``compat.py``): ``Test*`` classes, fixture params and
``pytest.mark.parametrize``, with pytest's ids. There are no startup
functions in that mode. A file that skips itself at module level (as with
``pytest.importorskip``) lists nothing and is counted as skipped, as pytest
counts it.

Each test case is passed to ``reporter.collected`` as a dict; problems that
keep a test (or a whole file) from being listed go to ``reporter.collect_error``.
"""

from __future__ import annotations

import io
import os
import sys
import time

from ok.discover import NOT_FOUND, Ignored, Item, _Conftests, _scan, conftests_between, iter_test_files, split_nodeid
from ok.execute import (
    ERROR,
    SKIPPED,
    TWO_XFAILS,
    _cases,
    _check_conditions,
    _conditions,
    _fixture_layers,
    _format_exc,
    _maybe_capture,
    _no_such_case,
    _required_args,
    no_such_test,
)
from ok.fixtures import FixtureError
from ok.report import no_match_hint, warning_count, warning_lines


class Collection:
    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.skipped = 0  # files skipped at module level (--pytest-compat)
        self.session_errors: list[str] = []
        self.ignored = Ignored()  # shown as warnings, as in a run
        self.duration = 0.0

    @property
    def exit_code(self) -> int:
        if self.errors or self.session_errors:
            return 1
        return 0 if self.count else 5


def collect(opts, reporter, startup: bool = True) -> Collection:
    result = Collection()
    t0 = time.perf_counter()
    reporter.collect_start(opts)
    if opts.compat:
        _collect_compat(opts, reporter, result)
    else:
        _collect_ok(opts, reporter, result, startup)
    result.duration = time.perf_counter() - t0
    reporter.collect_finish(result)
    return result


def _report(found: list, reporter, result: Collection) -> None:
    """Pass on what one file lists: (kind, record) pairs, kind being "test", "error" or "skipped"."""
    for kind, record in found:
        if kind == "test":
            result.count += 1
            reporter.collected(record)
        elif kind == "error":
            result.errors += 1
            reporter.collect_error(record)
    if any(kind == "skipped" for kind, _ in found):
        result.skipped += 1


def _collect_ok(opts, reporter, result: Collection, startup: bool) -> None:
    from ok._startup import StartupFailed, begin
    from ok.listcache import ListCache
    from ok.runner import _executor

    started = None
    try:
        if startup:
            started = begin(opts.root, opts.paths, opts.rewrite)
        opts.startup = started.values if started is not None else {}
        ex = _executor(opts)
        # Only cache when no startup value can change what a condition says.
        cache = ListCache(opts.root, allow_unchecked=not startup) if not opts.startup else None
        for path in iter_test_files(opts.paths):
            _report(_list_file(ex, cache, path, opts, startup, result.ignored), reporter, result)
        result.session_errors += ex.close()
    except StartupFailed as e:
        result.session_errors.append(str(e))
    finally:
        if started is not None:
            result.session_errors += started.finish()


def _list_file(ex, cache, path: str, opts, check_all: bool, ignored: Ignored) -> list:
    """("test" or "error", record) for one test file: from the cache, or by importing it."""
    root = os.path.abspath(opts.root)
    rel = os.path.relpath(path, root)
    conftests = conftests_between(root, os.path.dirname(path))
    entry = cache.load(path, conftests) if cache is not None else None
    if entry is not None:
        tests = entry["tests"]
        found = [("test", r) for r in entry["records"]]
        unused = entry["ignored"]
    else:
        info = _scan(path)
        tests = [(t.name, t.lineno) for t in info.tests]
        defined = _Conftests(root, os.path.dirname(path))
        unused = [(rel, info.ignored), *defined.ignored, *ignored.imported(root, path, info, info.tests, defined)]
        found = []
        for name, lineno in tests:
            found += _expand(ex, Item(path, name, lineno, rel), check_all)
        if cache is not None and all(kind == "test" for kind, _ in found):
            cache.store(path, conftests, tests, [r for _, r in found], unused)
    kept = _filter(path, rel, tests, found, opts)
    names = {r["name"] for _, r in kept}
    whole_file = not opts.select or path not in opts.select
    for source, entries in unused:
        ignored.add(source, entries, names, opts.keyword, whole_file and source == rel)
    return kept


def _collect_compat(opts, reporter, result: Collection) -> None:
    from ok.compat import compat_test_file, find_ini, iter_compat_files
    from ok.listcache import ListCache, _stamp
    from ok.runner import _executor

    root = os.path.abspath(opts.root)
    ini_root, inipath, _ = find_ini(root)
    ex = None
    cache = ListCache(root, is_test_file=compat_test_file(root),
                      extra=["pytest-compat", inipath, _stamp(inipath) if inipath else None], tag="-compat")
    for file in iter_compat_files(opts.paths, root):
        path, rel, tests = file.path, file.relpath, file.tests
        conftests = conftests_between(ini_root, os.path.dirname(path))
        entry = cache.load(path, conftests)
        if entry is not None:
            found = [("skipped" if r.get("skipped") else "test", r) for r in entry["records"]]
        else:
            if ex is None:  # nothing to import when every file comes from the cache
                ex = _executor(opts)
            found = _list_compat_file(ex, path, rel, tests)
            if not any(kind == "error" for kind, _ in found):
                # A file that skips itself is kept too, like any listing, until it or what it
                # depends on changes (an installed package isn't tracked; see listcache.py).
                cache.store(path, conftests, [list(t) for t in tests],
                            [{**r, "skipped": True} if kind == "skipped" else r for kind, r in found])
        _report(_filter(path, rel, [], found, opts), reporter, result)
    if ex is not None:
        result.session_errors += ex.close()


def _list_compat_file(ex, path: str, rel: str, tests: list) -> list:
    """("test", record), ("error", record) or ("skipped", record) for one pytest-style test file."""
    found = []
    with _maybe_capture(True, io.StringIO()):  # pytest captures what test modules print while collecting; so does this
        for name, lineno, _is_class in tests:
            item = Item(path, name, lineno, rel)
            for r in ex.list_item(item):
                record = _record(item, r["nodeid"], split_nodeid(r["nodeid"])[2])
                record["lineno"] = r["lineno"]
                if r["outcome"] == "listed":
                    found.append(("test", {**record, "xfail": r["xfail"], "deselected": None, "unchecked": []}))
                else:
                    kind = "skipped" if r["outcome"] == SKIPPED else "error"
                    found.append((kind, {**record, "longrepr": r["longrepr"]}))
    return found


def _filter(path: str, rel: str, tests: list, found: list, opts) -> list:
    """Keep what -k and test ids ask for; an id that matches nothing becomes an error."""
    keyword = opts.keyword
    if keyword:
        found = [(k, r) for k, r in found if keyword in f"{rel}::{r['name']}"]
    wanted = opts.select.get(path) if opts.select else None
    if wanted is None:
        return found
    kept = [
        (k, r) for k, r in found
        if r["name"] in wanted and (wanted[r["name"]] is None or k == "error" or (r["case"] or "") in wanted[r["name"]])
    ]
    lines = dict(tests)
    for name, cases in wanted.items():
        item = Item(path, name, lines.get(name, NOT_FOUND), rel)
        if keyword and keyword not in item.nodeid:
            continue
        if name not in lines:
            kept.append(("error", _record(item, item.nodeid, None, longrepr=no_such_test(item))))
            continue
        own = [(k, r) for k, r in found if r["name"] == name]
        if cases is None or any(k == "error" and r["case"] is None for k, r in own):
            continue  # every case, or the whole test already failed to list
        seen = [r["case"] or "" for k, r in own if k == "test"]
        for case_id in sorted(set(cases).difference(seen)):
            kept.append(("error", _record(item, f"{item.nodeid}[{case_id}]", case_id,
                                          longrepr=_no_such_case(item, case_id, seen))))
    return kept


def _record(item, nodeid: str, case: str | None, **extra) -> dict:
    return {"nodeid": nodeid, "path": item.relpath, "lineno": item.lineno, "name": item.name, "case": case, **extra}


def _expand(ex, item, check_all: bool):
    """("test", record) per case of one item, or ("error", record) for what can't be listed.

    ``check_all`` is False when startup functions were skipped: conditions that
    need one of their values are then left unchecked and named in the record.
    """
    try:
        func, available = ex.find_test(item)
    except KeyboardInterrupt:
        raise
    except BaseException as e:  # noqa: BLE001 - reported, like a run reports it
        yield "error", _record(item, item.nodeid, None, longrepr=_format_exc(e, "import"))
        return
    argnames = _required_args(func)
    try:
        layers = _fixture_layers(func, argnames, available)
        conditions = _conditions(func, argnames, available)
    except FixtureError as e:
        yield "error", _record(item, item.nodeid, None, longrepr=f"[setup] {e}")
        return
    test_xfail = getattr(func, "__ok_xfail__", None)
    for case_id, given, fparams, case_xfails in _cases(func, layers):
        nodeid = item.nodeid + (f"[{case_id}]" if case_id else "")
        case = case_id or None
        unchecked = []
        if not check_all:
            unchecked = [c for c in conditions if not c.param_values(given, fparams).keys() >= set(c.argnames)]
        checkable = [c for c in conditions if c not in unchecked]
        outcome, reason = _check_conditions(checkable, given, fparams, ex.fixtures.startup_values) or (None, None)
        if outcome == ERROR or len(case_xfails) > 1:
            yield "error", _record(item, nodeid, case, longrepr=reason if outcome == ERROR else TWO_XFAILS)
            continue
        xf = case_xfails[0] if case_xfails else test_xfail
        yield "test", _record(
            item, nodeid, case, xfail=xf.reason if xf is not None else None, deselected=reason,
            unchecked=[] if outcome else [c.reason() for c in unchecked],
        )


class TextCollectReporter:
    """Plain output for ``ok --collect-only``: one id per line, then a count."""

    def __init__(self, stream=None):
        self.out = stream or sys.stdout
        self.errors: list[dict] = []
        self.keyword: str | None = None

    def collect_start(self, opts) -> None:
        self.keyword = opts.keyword

    def collected(self, r: dict) -> None:
        note = ""
        if r["deselected"]:
            note = f" (deselected: {r['deselected']})"
        elif r["xfail"] is not None:
            note = f" (xfail: {r['xfail']})" if r["xfail"] else " (xfail)"
        if r["unchecked"]:
            note += f" (only_if not checked: {'; '.join(r['unchecked'])})"
        self.out.write(f"{r['nodeid']}{note}\n")

    def collect_error(self, r: dict) -> None:
        self.errors.append(r)

    def collect_finish(self, c: Collection) -> None:
        for r in self.errors:
            self.out.write(f"\n_____ ERROR collecting {r['nodeid']}\n{r['longrepr']}\n")
        for err in c.session_errors:
            self.out.write(f"\nERROR\n{err}\n")
        warnings = warning_lines(c.ignored)
        if warnings:
            self.out.write("\n" + warnings)
        line = f"{c.count} test{'s' if c.count != 1 else ''} collected"
        if c.skipped:
            line += f", {c.skipped} skipped"
        if c.errors:
            line += f", {c.errors} error{'s' if c.errors != 1 else ''}"
        if warnings:
            line += f", {warning_count(c.ignored)}"
        self.out.write(f"\n{line} in {c.duration:.2f}s\n")
        if self.keyword and c.exit_code == 5:
            self.out.write(no_match_hint(self.keyword) + "\n")
        self.out.flush()
