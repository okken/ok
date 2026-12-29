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

import os
import time

from ok.discover import NOT_FOUND, Item, _conftests_between, _scan, iter_test_files
from ok.execute import (
    ERROR,
    _cases,
    _check_conditions,
    _conditions,
    _fixture_layers,
    _format_exc,
    _no_such_case,
    _required_args,
)
from ok.fixtures import FixtureError


class Collection:
    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.skipped = 0  # files skipped at module level (--pytest-compat)
        self.session_errors: list[str] = []
        self.duration = 0.0

    @property
    def exit_code(self) -> int:
        if self.errors or self.session_errors:
            return 1
        return 0 if self.count else 5


def collect(opts, reporter, startup: bool = True) -> Collection:
    from ok._startup import StartupFailed, begin
    from ok.listcache import ListCache
    from ok.runner import _executor

    result = Collection()
    t0 = time.perf_counter()
    reporter.collect_start(opts)
    if opts.compat:
        _collect_compat(opts, reporter, result)
        result.duration = time.perf_counter() - t0
        reporter.collect_finish(result)
        return result
    started = None
    try:
        try:
            started = begin(opts.root, opts.paths, opts.rewrite) if startup else None
        except StartupFailed as e:
            result.session_errors.append(str(e))
        else:
            values = started.values if started is not None else None if not startup else {}
            ex = _executor(opts.root, capture=True, compat=False, rewrite=opts.rewrite, startup=values)
            # Only cache when no startup value can change what a condition says.
            cache = ListCache(opts.root, "skipped" if values is None else "none") if not values else None
            root = os.path.abspath(opts.root)
            for path in iter_test_files(opts.paths):
                for kind, record in _list_file(ex, cache, root, path, values, opts):
                    if kind == "test":
                        result.count += 1
                        reporter.collected(record)
                    else:
                        result.errors += 1
                        reporter.collect_error(record)
            result.session_errors += ex.close()
    finally:
        if started is not None:
            result.session_errors += started.finish()
    result.duration = time.perf_counter() - t0
    reporter.collect_finish(result)
    return result


def _list_file(ex, cache, root: str, path: str, startup, opts):
    """("test" or "error", record) for one test file: from the cache, or by importing it."""
    rel = os.path.relpath(path, root)
    conftests = _conftests_between(root, os.path.dirname(path)) if cache is not None else []
    entry = cache.load(path, conftests) if cache is not None else None
    if entry is not None:
        tests = [tuple(t) for t in entry["tests"]]
        found = [("test", r) for r in entry["records"]]
    else:
        tests = [(t.name, t.lineno) for t in _scan(path).tests]
        found = []
        for name, lineno in tests:
            found += _expand(ex, Item(path, name, lineno, rel), startup)
        if cache is not None and all(kind == "test" for kind, _ in found):
            cache.store(path, conftests, tests, [r for _, r in found])
    return _filter(path, rel, tests, found, opts)


def _collect_compat(opts, reporter, result: Collection) -> None:
    from ok.compat import compat_test_file, find_ini, iter_compat_files
    from ok.listcache import ListCache, _stamp
    from ok.runner import _executor

    root = os.path.abspath(opts.root)
    ini_root, inipath, _ = find_ini(root)
    ex = None
    cache = ListCache(root, "none", is_test_file=compat_test_file(root),
                      extra=["pytest-compat", inipath, _stamp(inipath) if inipath else None], tag="-compat")
    for path, rel, tests, _high, _grouped in iter_compat_files(opts.paths, root):
        conftests = _conftests_between(ini_root, os.path.dirname(path))
        entry = cache.load(path, conftests)
        if entry is not None:
            found = [("skipped" if r.get("skipped") else "test", r) for r in entry["records"]]
        else:
            if ex is None:  # nothing to import when every file comes from the cache
                ex = _executor(opts.root, capture=True, compat=True, rewrite=opts.rewrite)
            found = _list_compat_file(ex, path, rel, tests)
            if not any(kind == "error" for kind, _ in found):
                # A file that skips itself is kept too, like any listing, until it or what it
                # depends on changes (an installed package isn't tracked; see listcache.py).
                cache.store(path, conftests, [list(t) for t in tests],
                            [{**r, "skipped": True} if kind == "skipped" else r for kind, r in found])
        kept = _filter(path, rel, [], found, opts)
        if any(kind == "skipped" for kind, _ in kept):
            result.skipped += 1
        for kind, record in kept:
            if kind == "test":
                result.count += 1
                reporter.collected(record)
            elif kind == "error":
                result.errors += 1
                reporter.collect_error(record)
    if ex is not None:
        result.session_errors += ex.close()


def _list_compat_file(ex, path: str, rel: str, tests: list) -> list:
    """("test", record), ("error", record) or ("skipped", record) for one pytest-style test file."""
    import io

    from ok.execute import SKIPPED, _maybe_capture

    found = []
    out = io.StringIO()  # pytest captures what test modules print while collecting; so does this
    with _maybe_capture(True, out):
        for name, lineno, _is_class in tests:
            item = Item(path, name, lineno, rel)
            for r in ex.list_item(item):
                record = _record(item, r["nodeid"], _case_of(r["nodeid"]))
                record["lineno"] = r["lineno"]
                if r["outcome"] == "listed":
                    found.append(("test", {**record, "xfail": r["xfail"], "deselected": None, "unchecked": []}))
                elif r["outcome"] == SKIPPED:
                    found.append(("skipped", {**record, "longrepr": r["longrepr"]}))
                else:
                    found.append(("error", {**record, "longrepr": r["longrepr"]}))
    return found


def _case_of(nodeid: str) -> str | None:
    from ok.discover import split_nodeid

    return split_nodeid(nodeid)[2]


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
            kept.append(("error", _record(item, item.nodeid, None, longrepr=(
                f"[select] {rel} has no test named {name!r}. ok runs top-level functions "
                "whose names start with 'test'."
            ))))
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


def _expand(ex, item, startup):
    """("test", record) per case of one item, or ("error", record) for what can't be listed.

    ``startup`` is None when startup functions were skipped: conditions that
    need one of their values are then left unchecked and named in the record.
    """
    try:
        module = ex._import(item.path)
        available = ex._fixtures_for(item.path, module)
        func = getattr(module, item.name)
        if not callable(func):
            raise TypeError(f"{item.name} is not a function")
    except BaseException as e:  # noqa: BLE001 - reported, like a run reports it
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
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
        case = case_id if case_id else None
        deselected = None
        unchecked = []
        if conditions:
            checkable = conditions
            if startup is None:
                checkable, unchecked = _split_unchecked(conditions, given, fparams)
            dropped = _check_conditions(checkable, given, fparams, startup or {})
            if dropped is not None:
                if dropped[0] == ERROR:
                    yield "error", _record(item, nodeid, case, longrepr=dropped[1])
                    continue
                deselected = dropped[1]
        if len(case_xfails) > 1:
            yield "error", _record(item, nodeid, case, longrepr=(
                "[setup] this case gets an xfail mark from more than one ok.param (stacked parametrize); keep one"
            ))
            continue
        xf = case_xfails[0] if case_xfails else test_xfail
        yield "test", _record(
            item, nodeid, case, xfail=xf.reason if xf is not None else None, deselected=deselected,
            unchecked=[] if deselected else [_reason(c) for c in unchecked],
        )


def _split_unchecked(conditions, given, fparams) -> tuple[list, list]:
    """(conditions that take only parametrize values, conditions that need a startup value)."""
    checkable, unchecked = [], []
    for cond in conditions:
        owner = cond.owner
        own = fparams.get(owner.name, {}) if owner is not None else {}
        local = set(own) | (set(given) if owner is None else set(given) & set(owner.param_names))
        (checkable if all(n in local for n in cond.argnames) else unchecked).append(cond)
    return checkable, unchecked


def _reason(cond) -> str:
    """What a run would say if this condition dropped the test."""
    from ok.execute import _describe_condition

    reason = cond.spec.reason or _describe_condition(cond.spec.condition)
    return f"fixture {cond.owner.name}: {reason}" if cond.owner is not None else reason


class TextCollectReporter:
    """Plain output for ``ok --collect-only``: one id per line, then a count."""

    def __init__(self, stream=None):
        import sys

        self.out = stream or sys.stdout
        self.errors: list[dict] = []

    def collect_start(self, opts) -> None:
        pass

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
        line = f"{c.count} test{'s' if c.count != 1 else ''} collected"
        if c.skipped:
            line += f", {c.skipped} skipped"
        if c.errors:
            line += f", {c.errors} error{'s' if c.errors != 1 else ''}"
        self.out.write(f"\n{line} in {c.duration:.2f}s\n")
        self.out.flush()
