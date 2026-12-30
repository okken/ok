"""Run test items: import modules, set up fixtures, call tests, build results.

An ``Executor`` is used either in the main process (``-n 0``) or inside each
worker process. Results are plain dicts so they pickle cheaply.
"""

from __future__ import annotations

import importlib.util
import io
import itertools
import os
import re
import sys
import time
from types import CoroutineType, ModuleType

TYPE_CHECKING = False  # typing costs ~5ms to import; only type checkers need it

if TYPE_CHECKING:
    from typing import Any, Iterator

from ok import checks
from ok.api import Skipped
from ok.discover import NOT_FOUND, Item
from ok.fixtures import (
    BUILTINS,
    arg_info,
    FixtureDef,
    FixtureError,
    FixtureManager,
    cleanup_tmp,
    fixtures_in,
    param_ref,
    param_ref_problem,
)

PASSED, FAILED, ERROR, SKIPPED = "passed", "failed", "error", "skipped"
XFAILED, XPASSED = "xfailed", "xpassed"  # XPASSED only from --pytest-compat; ok's xfail is strict
DESELECTED = "deselected"  # an @ok.only_if condition was false; not run, not a failure
CONFTEST = "conftest.py"

#: Modules the main process already imported (the conftest.py files with
#: @ok.startup), by path. Forked workers inherit them; an Executor uses them
#: instead of running the file a second time.
PRELOADED: dict[str, ModuleType] = {}


def import_file(root: str, path: str, rewrite: bool) -> ModuleType:
    """Import a test file or conftest.py under a name made from its path below ``root``."""
    rel = os.path.relpath(path, root)
    modname = "ok_tests." + re.sub(r"\W", "_", rel[:-3])
    directory = os.path.dirname(path)
    if directory not in sys.path:
        sys.path.insert(0, directory)  # so tests can import helpers next to them
    loader = None
    if rewrite:
        from ok.rewrite import RewritingLoader, should_rewrite

        if should_rewrite(path):
            loader = RewritingLoader(modname, path)
    spec = importlib.util.spec_from_file_location(modname, path, loader=loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[modname] = module
    spec.loader.exec_module(module)
    return module


class Executor:
    def __init__(
        self, root: str, capture: bool = True, worker: str = "main", resource_check: bool = False, rewrite: bool = False
    ):
        self.root = root
        self.rewrite = rewrite
        self.capture = capture
        self.worker = worker
        # True in workers that don't run resource tests: a test that turns out to
        # use a resource there is reported, not run alongside the others.
        self.resource_check = resource_check
        # Called with each case's id just before it runs, when something wants
        # to know (``ok --json``). None otherwise, so a normal run pays one check.
        self.on_start = None
        self.fixtures = FixtureManager()
        self._modules: dict[str, ModuleType | BaseException] = {}
        self._available: dict[str, dict[str, FixtureDef]] = {}
        if rewrite:
            from ok import rewrite as _rewrite

            _rewrite.install(root)  # also covers test modules imported by other tests

    # --- importing ------------------------------------------------------

    def _import(self, path: str) -> ModuleType:
        cached = self._modules.get(path)
        if isinstance(cached, BaseException):
            raise cached
        if cached is not None:
            return cached
        try:
            module = PRELOADED.get(path) or import_file(self.root, path, self.rewrite)
        except BaseException as e:  # noqa: BLE001 - reported as an error for each test
            self._modules[path] = e
            raise
        self._modules[path] = module
        return module

    def _conftests_for(self, path: str) -> list[str]:
        """conftest.py files from the root (or the file's top dir) down to the file's dir."""
        directory = os.path.dirname(path)
        found = []
        d = directory
        while True:
            candidate = os.path.join(d, CONFTEST)
            if os.path.isfile(candidate):
                found.append(candidate)
            if d == self.root or os.path.dirname(d) == d or not d.startswith(self.root):
                break
            d = os.path.dirname(d)
        return list(reversed(found))

    def _fixtures_for(self, path: str, module: ModuleType) -> dict[str, FixtureDef]:
        if path not in self._available:
            available = dict(BUILTINS)
            for conftest in self._conftests_for(path):
                available.update(fixtures_in(vars(self._import(conftest)), conftest))
            available.update(fixtures_in(vars(module), path))
            self._available[path] = available
        return self._available[path]

    # --- running --------------------------------------------------------

    def run(self, item: Item) -> Iterator[dict]:
        """Run one item, yielding one result per parametrized case."""
        start = time.perf_counter()
        if item.lineno == NOT_FOUND:
            yield self._result(item.nodeid, item, ERROR, start, longrepr=(
                f"[select] {item.relpath} has no test named {item.name!r}. ok runs top-level functions "
                "whose names start with 'test'."
            ))
            return
        try:
            module = self._import(item.path)
            available = self._fixtures_for(item.path, module)
            func = getattr(module, item.name)
            if not callable(func):
                raise TypeError(f"{item.name} is not a function")
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            yield self._result(item.nodeid, item, ERROR, start, longrepr=_format_exc(e, "import"))
            return

        argnames = _required_args(func)
        if self.resource_check:
            missed = _resources_used(func, argnames, available)
            if missed:
                yield self._result(item.nodeid, item, ERROR, start, longrepr=_missed_resource(missed))
                return
        test_xfail = getattr(func, "__ok_xfail__", None)
        try:
            fixture_layers = _fixture_layers(func, argnames, available)
            conditions = _conditions(func, argnames, available)
        except FixtureError as e:
            yield self._result(item.nodeid, item, ERROR, start, longrepr=f"[setup] {e}")
            return
        wanted = item.cases
        seen = []
        for case_id, given, fparams, case_xfails in _cases(func, fixture_layers):
            if wanted is not None:
                seen.append(case_id)
                if case_id not in wanted:
                    continue
            nodeid = item.nodeid + (f"[{case_id}]" if case_id else "")
            if conditions:
                case_start = time.perf_counter()
                dropped = _check_conditions(conditions, given, fparams, self.fixtures.startup_values)
                if dropped is not None:
                    yield self._result(nodeid, item, dropped[0], case_start, longrepr=dropped[1])
                    continue
            if len(case_xfails) > 1:
                yield self._result(nodeid, item, ERROR, time.perf_counter(), longrepr=(
                    "[setup] this case gets an xfail mark from more than one ok.param "
                    "(stacked parametrize); keep one"
                ))
                continue
            xf = case_xfails[0] if case_xfails else test_xfail
            if self.on_start is not None:
                self.on_start(nodeid)
            yield self._call(item, nodeid, func, argnames, available, given, xf, fparams)
        if wanted is not None:
            for case_id in sorted(wanted.difference(seen)):
                yield self._result(f"{item.nodeid}[{case_id}]", item, ERROR, time.perf_counter(),
                                   longrepr=_no_such_case(item, case_id, seen))

    def _call(self, item, nodeid, func, argnames, available, given, xf=None, fparams=None) -> dict:
        start = time.perf_counter()
        out = io.StringIO()
        outcome, longrepr = PASSED, ""
        call_exc: BaseException | None = None
        checks.begin(self.root)
        with _maybe_capture(self.capture, out):
            # setup
            try:
                kwargs = self.fixtures.resolve(argnames, available, item.path, given, fparams)
            except Skipped as e:
                outcome, longrepr = SKIPPED, str(e)
            except KeyboardInterrupt:
                raise
            except BaseException as e:  # noqa: BLE001
                outcome, longrepr = ERROR, _format_exc(e, "setup")
            # call
            if outcome == PASSED:
                try:
                    result = func(**kwargs)
                    if isinstance(result, CoroutineType):
                        import asyncio  # imported lazily: it costs ~20ms at startup

                        asyncio.run(result)
                except Skipped as e:
                    outcome, longrepr = SKIPPED, str(e)
                except KeyboardInterrupt:
                    raise
                except BaseException as e:  # noqa: BLE001
                    outcome, longrepr, call_exc = FAILED, _format_exc(e, "call"), e
            # teardown
            errors = self.fixtures.finish("function")
            raise_if_interrupted(errors)
            if errors and outcome in (PASSED, SKIPPED):
                outcome = ERROR
                longrepr = "\n".join(_format_exc(e, "teardown") for e in errors)
        # Failed checks (setup, call and teardown) fail the test, and are
        # listed ahead of any exception that stopped it.
        failed_checks = checks.end()
        if failed_checks:
            if outcome == SKIPPED:
                longrepr = f"[skipped after failed checks] {longrepr}"
            if outcome in (PASSED, SKIPPED):
                outcome = FAILED
            text = checks.format_failures(failed_checks)
            longrepr = f"{text}\n{longrepr}" if longrepr else text
        if xf is not None:
            outcome, longrepr = _apply_xfail(xf, outcome, longrepr, call_exc)
        return self._result(
            nodeid, item, outcome, start, longrepr=longrepr, output=out.getvalue(), checks=failed_checks
        )

    def _result(self, nodeid, item, outcome, start, longrepr="", output="", checks=()) -> dict:
        return {
            "nodeid": nodeid,
            "path": item.relpath,
            "lineno": item.lineno,
            "outcome": outcome,
            "duration": time.perf_counter() - start,
            "longrepr": longrepr,
            "output": output,
            "worker": self.worker,
            "checks": list(checks),
        }

    def close(self) -> list[str]:
        """Tear down module and session fixtures. Returns formatted errors."""
        errors = [_format_exc(e, "teardown") for e in self.fixtures.finish_all()]
        cleanup_tmp()
        return errors


def raise_if_interrupted(errors: list[BaseException]) -> None:
    """Ctrl-C during a teardown stops the run, once the other fixtures of that scope are torn down."""
    for e in errors:
        if isinstance(e, KeyboardInterrupt):
            raise e


def _no_such_case(item: Item, case_id: str, seen: list[str]) -> str:
    if seen == [""]:
        return f"[select] {item.nodeid} isn't parametrized, so it has no case [{case_id}]"
    shown = ", ".join(seen[:20]) + (f", ... ({len(seen)} in all)" if len(seen) > 20 else "")
    return f"[select] {item.nodeid} has no case [{case_id}]; its cases are: {shown or 'none'}"


def _apply_xfail(xf, outcome: str, longrepr: str, call_exc: BaseException | None) -> tuple[str, str]:
    """ok's xfail is strict: a pass is a failure, and setup/teardown errors stay errors.

    A failed test (an exception, or failed checks) is the expected failure,
    unless ``raises`` is given and the test didn't raise one of those.
    """
    if outcome == PASSED:
        return FAILED, f"[XPASS(strict)] expected to fail, but passed: {xf.reason}"
    if outcome != FAILED:
        return outcome, longrepr
    if xf.raises is None or isinstance(call_exc, xf.raises):
        return XFAILED, xf.reason
    expected = _exc_names(xf.raises)
    got = type(call_exc).__name__ if call_exc is not None else "failed checks and no exception"
    return FAILED, f"[xfail] expected {expected} ({xf.reason}), got {got}\n{longrepr}"


def _exc_names(raises) -> str:
    types = raises if isinstance(raises, tuple) else (raises,)
    return " or ".join(t.__name__ for t in types)


def _resources_used(func, argnames: list[str], available: dict[str, FixtureDef]) -> dict[str, str]:
    """Resource name -> where it comes from, for a test and the fixtures it reaches."""
    found = {r: "@ok.resource on the test" for r in getattr(func, "__ok_resources__", ())}
    params = {n for layer in getattr(func, "__ok_params__", ()) for n in layer[0]}
    seen: set[str] = set()
    todo = [n for n in argnames if n not in params]
    while todo:
        name = todo.pop()
        fdef = available.get(name)
        if name in seen or fdef is None:
            continue
        seen.add(name)
        for r in fdef.resources:
            found.setdefault(r, f"fixture {name!r} from {fdef.origin}")
        todo.extend(fdef.fixture_args)
    return found


def _missed_resource(found: dict[str, str]) -> str:
    lines = ["[setup] this test uses a shared resource, but ok couldn't see that before running it,"]
    lines.append("so it was not sent to the worker that runs resource tests one at a time. It did not run.")
    for r, where in found.items():
        lines.append(f"    resource {r!r}: {where}")
    lines.append(
        "Define the fixture with @ok.fixture in the test file or a conftest.py instead of importing it,"
    )
    lines.append("or add @ok.resource(...) to the test. With -n 0 every test runs one at a time.")
    return "\n".join(lines)


class _Condition:
    """An @ok.only_if condition a test reaches, with the names its function takes."""

    __slots__ = ("spec", "owner", "argnames")

    def __init__(self, spec, owner: FixtureDef | None):
        self.spec = spec
        self.owner = owner  # the fixture it is on, or None for the test's own
        self.argnames = arg_info(spec.condition)[0]


def _conditions(func, argnames: list[str], available: dict[str, FixtureDef]) -> list[_Condition]:
    """The test's own only_if conditions, then those of the fixtures it reaches."""
    found = [_Condition(c, None) for c in getattr(func, "__ok_only_if__", ())]
    params = {n for layer in getattr(func, "__ok_params__", ()) for n in layer[0]}
    seen: set[str] = set()
    todo = [n for n in argnames if n not in params]
    while todo:
        name = todo.pop(0)
        fdef = available.get(name)
        if name in seen or fdef is None:
            continue
        seen.add(name)
        found += [_Condition(c, fdef) for c in fdef.only_if]
        todo.extend(n for n in fdef.fixture_args if n not in params)
    return found


def _check_conditions(conditions, given, fparams, startup) -> tuple[str, str] | None:
    """(DESELECTED, reason) for the first false condition, (ERROR, text) for a bad one, else None."""
    for cond in conditions:
        owner = cond.owner
        own = fparams.get(owner.name, {}) if owner is not None else {}
        values = {}
        for n in cond.argnames:
            if n in own:
                values[n] = own[n]
            elif n in given and (owner is None or n in owner.param_names):
                values[n] = given[n]
            elif n in startup:
                values[n] = startup[n]
            else:
                return ERROR, _bad_condition_arg(cond, n, given, own, startup)
        try:
            keep = cond.spec.condition(**values)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            where = f" on fixture {owner.name!r}" if owner is not None else ""
            return ERROR, _format_exc(e, f"only_if{where}")
        if not keep:
            reason = cond.spec.reason or _describe_condition(cond.spec.condition)
            return DESELECTED, f"fixture {owner.name}: {reason}" if owner is not None else reason
    return None


def _bad_condition_arg(cond: _Condition, name: str, given, own, startup) -> str:
    where = f"on fixture {cond.owner.name!r}" if cond.owner is not None else "on the test"
    names = sorted(set(own) | (set(given) if cond.owner is None else set()) | set(startup))
    known = ", ".join(map(repr, names)) or "none"
    return (
        f"[only_if] the condition {where} takes {name!r}, which is not a startup value or a "
        f"parametrize value here (it can take: {known}). Conditions run before any fixture is set up."
    )


def _describe_condition(condition) -> str:
    name = getattr(condition, "__name__", "")
    if name and name != "<lambda>":
        return f"{name}() is false"
    try:
        import inspect  # only when a case is deselected with no reason given

        lines = inspect.getsourcelines(condition)[0]
    except (OSError, TypeError):
        return "its condition is false"
    text = _lambda_text(lines[0]) if lines else ""
    return f"false: {text}" if text else "its condition is false"


def _lambda_text(line: str) -> str:
    """The ``lambda ...: ...`` in a line of source, up to where its call's argument ends."""
    start = line.find("lambda")
    if start == -1:
        return ""
    depth, body = 0, False
    for i in range(start, len(line)):
        c = line[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                return line[start:i].strip()
        elif depth == 0 and c == ":":
            body = True
        elif depth == 0 and c == "," and body:
            return line[start:i].strip()
    return line[start:].strip()


def _fixture_layers(func, argnames: list[str], available: dict[str, FixtureDef]) -> list[tuple[str, tuple]]:
    """(fixture name, parametrize layer) for the parametrized fixtures a test reaches, in the order reached.

    A name the test parametrizes itself wins: a test param named like a fixture
    replaces that fixture, and one named like a fixture's param replaces that
    fixture's list of values for this test.
    """
    test_names = {n for layer in getattr(func, "__ok_params__", ()) for n in layer[0]}
    for n in test_names:
        ref = param_ref(n, available)
        if ref is not None:
            owner, param = ref
            raise FixtureError(
                f"{n!r} is read-only: it shows the value fixture {owner.name!r} got for {param!r}. "
                f"To choose the values, parametrize {param!r} on the test: @ok.parametrize({param!r}, [...])"
            )
    found: list[tuple[str, tuple]] = []
    seen: set[str] = set()
    layered: set[str] = set()

    def add_layers(fdef: FixtureDef) -> None:
        layered.add(fdef.name)
        if fdef.bad_params:
            raise FixtureError(
                f"fixture {fdef.name!r} ({fdef.origin}) is parametrized on "
                f"{', '.join(map(repr, fdef.bad_params))}, which it doesn't take as an argument"
            )
        for layer in fdef.params:
            names = layer[0]
            replaced = [n for n in names if n in test_names]
            if not replaced:
                found.append((fdef.name, layer))
            elif len(replaced) < len(names):
                raise FixtureError(
                    f"the test parametrizes {', '.join(map(repr, replaced))}, which fixture {fdef.name!r} "
                    f"sets together with {', '.join(repr(n) for n in names if n not in test_names)}; "
                    "give all of those names in the test, or none"
                )

    def visit(name: str) -> None:
        if name in seen or name in test_names:
            return
        seen.add(name)
        fdef = available.get(name)
        if fdef is None:
            ref = param_ref(name, available)
            if ref is not None:  # db__dialect: checked below, once the fixtures the test uses are known
                refs.append((name, ref[0].name))
                return
            problem = param_ref_problem(name, available)
            if problem:
                raise FixtureError(problem)
            return  # reported as "fixture not found" at setup
        for arg in fdef.fixture_args:
            visit(arg)
        add_layers(fdef)

    refs: list[tuple[str, str]] = []
    for n in argnames:
        visit(n)
    for name, owner in refs:
        if owner in test_names:
            raise FixtureError(
                f"{name!r} reads a param of fixture {owner!r}, but the test replaces "
                f"{owner!r} with its own parametrize"
            )
        if owner not in layered:
            raise FixtureError(
                f"{name!r} reads the value fixture {owner!r} got, but this test doesn't use {owner!r}; "
                f"add {owner!r} to the test's arguments or to a fixture it uses"
            )
    return found


def _options(names, rows, ids, extras) -> list[tuple[str, dict[str, Any], Any]]:
    options = []
    for i, (row, (own_id, xf)) in enumerate(zip(rows, extras)):
        if own_id is not None:
            label = own_id
        elif ids and i < len(ids):
            label = ids[i]
        else:
            label = "-".join(_id_for(v, i) for v in row)
        options.append((label, dict(zip(names, row)), xf))
    return options


def _cases(func, fixture_layers=()) -> Iterator[tuple[str, dict[str, Any], dict[str, dict[str, Any]], list]]:
    """(case id, test param values, fixture param values, active xfail specs from ok.param) per case.

    Fixture params come first in the id and vary slowest, so the cases for
    one fixture value run together: ``test_save[sqlite-1]``, ``test_save[sqlite-2]``.
    """
    layers = getattr(func, "__ok_params__", None) or []
    if not layers and not fixture_layers:
        yield "", {}, {}, []
        return
    if not fixture_layers:  # the usual case: only the test's own params
        for combo in itertools.product(*(_options(*layer) for layer in layers)):
            given = {}
            for _, values, _ in combo:
                given.update(values)
            yield "-".join(label for label, _, _ in combo), given, {}, [xf for _, _, xf in combo if xf is not None]
        return
    per_layer = [(fname, _options(*layer)) for fname, layer in fixture_layers]
    per_layer += [(None, _options(*layer)) for layer in layers]
    owners = [fname for fname, _ in per_layer]
    for combo in itertools.product(*(options for _, options in per_layer)):
        given: dict[str, Any] = {}
        fparams: dict[str, dict[str, Any]] = {}
        for owner, (_, values, _) in zip(owners, combo):
            if owner is None:
                given.update(values)
            else:
                fparams.setdefault(owner, {}).update(values)
        label = "-".join(label for label, _, _ in combo)
        yield label, given, fparams, [xf for _, _, xf in combo if xf is not None]


def _id_for(value: Any, index: int) -> str:
    if isinstance(value, (str, int, float, bool)) or value is None:
        text = str(value)
        if len(text) <= 20:
            return text
    return f"{type(value).__name__}{index}"


def _required_args(func) -> list[str]:
    """Names of the arguments a test must be given: no default, not positional-only."""
    return arg_info(func)[0]


class _maybe_capture:
    """Send print output (stdout and stderr) to ``buffer`` while a test runs."""

    __slots__ = ("enabled", "buffer", "saved")

    def __init__(self, enabled: bool, buffer: io.StringIO):
        self.enabled = enabled
        self.buffer = buffer

    def __enter__(self):
        if self.enabled:
            self.saved = (sys.stdout, sys.stderr)
            sys.stdout = sys.stderr = self.buffer

    def __exit__(self, *exc):
        if self.enabled:
            sys.stdout, sys.stderr = self.saved
        return False


_OK_DIR = os.path.dirname(os.path.abspath(__file__))


def _format_exc(exc: BaseException, when: str) -> str:
    """Format an exception, hiding ok's own frames and showing the failing test's locals."""
    if isinstance(exc, FixtureError):
        return f"[{when}] {exc}"
    tb = exc.__traceback__
    frames = []
    while tb is not None:
        if not tb.tb_frame.f_code.co_filename.startswith(_OK_DIR):
            frames.append(tb)
        tb = tb.tb_next
    import traceback  # only when something failed

    lines = [f"[{when}]"]
    if frames:
        summary = traceback.StackSummary.extract((tb.tb_frame, tb.tb_lineno) for tb in frames)
        lines += [s.rstrip("\n") for s in summary.format()]
    lines += [s.rstrip("\n") for s in traceback.format_exception_only(type(exc), exc)]
    if frames and isinstance(exc, AssertionError):
        local_vars = frames[-1].tb_frame.f_locals
        shown = {k: v for k, v in local_vars.items() if not k.startswith("@")}
        if shown:
            lines.append("locals:")
            for k, v in shown.items():
                text = _safe_repr(v)
                lines.append(f"    {k} = {text}")
    return "\n".join(lines)


def _safe_repr(value: Any, limit: int = 200) -> str:
    try:
        text = repr(value)
    except Exception as e:  # noqa: BLE001
        text = f"<repr failed: {e!r}>"
    return text if len(text) <= limit else text[: limit - 3] + "..."
