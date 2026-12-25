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

Each test case is passed to ``reporter.collected`` as a dict; problems that
keep a test (or a whole file) from being listed go to ``reporter.collect_error``.
"""

from __future__ import annotations

import time

from ok.discover import NOT_FOUND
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
        self.session_errors: list[str] = []
        self.duration = 0.0

    @property
    def exit_code(self) -> int:
        if self.errors or self.session_errors:
            return 1
        return 0 if self.count else 5


def collect(opts, reporter, startup: bool = True) -> Collection:
    from ok._startup import StartupFailed, begin
    from ok.runner import _executor, _items

    result = Collection()
    t0 = time.perf_counter()
    reporter.collect_start(opts)
    started = None
    try:
        try:
            started = begin(opts.root, opts.paths, opts.rewrite) if startup else None
        except StartupFailed as e:
            result.session_errors.append(str(e))
        else:
            values = started.values if started is not None else None if not startup else {}
            ex = _executor(opts.root, capture=True, compat=False, rewrite=opts.rewrite, startup=values)
            for item in _items(opts):
                for kind, record in _expand(ex, item, values):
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


def _record(item, nodeid: str, case: str | None, **extra) -> dict:
    return {"nodeid": nodeid, "path": item.relpath, "lineno": item.lineno, "name": item.name, "case": case, **extra}


def _expand(ex, item, startup):
    """("test", record) per case of one item, or ("error", record) for what can't be listed.

    ``startup`` is None when startup functions were skipped: conditions that
    need one of their values are then left unchecked and named in the record.
    """
    if item.lineno == NOT_FOUND:
        yield "error", _record(item, item.nodeid, None, longrepr=(
            f"[select] {item.relpath} has no test named {item.name!r}. ok runs top-level functions "
            "whose names start with 'test'."
        ))
        return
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
    wanted = item.cases
    seen = []
    for case_id, given, fparams, case_xfails in _cases(func, layers):
        seen.append(case_id)
        if wanted is not None and case_id not in wanted:
            continue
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
    if wanted is not None:
        for case_id in sorted(wanted.difference(seen)):
            yield "error", _record(item, f"{item.nodeid}[{case_id}]", case_id,
                                   longrepr=_no_such_case(item, case_id, seen))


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
        elif r["xfail"]:
            note = f" (xfail: {r['xfail']})"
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
        if c.errors:
            line += f", {c.errors} error{'s' if c.errors != 1 else ''}"
        self.out.write(f"\n{line} in {c.duration:.2f}s\n")
        self.out.flush()
