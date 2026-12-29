# ok compared to pytest

ok is a test runner for Python that keeps the parts of pytest people like
(plain `assert`, fixtures, `conftest.py`, `parametrize`, `-k`, `-x`) and
drops the parts that make pytest slow to start and hard to upgrade. It is an
early prototype; pytest is a mature tool with twenty years of features and a
large plugin ecosystem. This page says where the two differ, so you can
decide which one fits a project today.

## How ok is different

**It doesn't collect first.** pytest imports every test file and builds the
full list of tests before the first one runs. ok walks the tree and parses
each test file with `ast`, without importing it, and puts each test on a
queue as soon as it is found. Workers start running tests while discovery is
still going. On a big suite, the first result shows up in well under a
second.

**Parallel is built in.** pytest runs in one process unless you add
pytest-xdist. ok starts worker processes by default (`-n auto`, one per CPU)
and `-n 0` runs everything in one process. A test that crashes its worker
(a segfault, `os._exit`) is reported as that test's failure, and a new
worker picks up the rest.

**Parametrize happens at run time.** pytest expands `parametrize` during
collection. ok expands it in the worker, when the test runs, so discovery
never has to import anything.

**Less of everything else.** ok has no hook system, no plugins, no config
file, no marks (beyond `@ok.resource`), no test classes, and no unittest or
doctest support. Each pytest feature is a conscious "do we want this?"
decision. ok is small, with no dependencies.

**Some things pytest needs plugins for are built in:**

* soft checks that let a test keep going after a failure, like pytest-check
  ([Soft checks](../README.md#soft-checks))
* keeping tests that share a database, instrument or other stateful resource
  from running at the same time, declared on the fixture
  ([Shared resources](../README.md#shared-resources))
* `async def` tests

**Fixtures are parametrized like tests.** pytest has two APIs: the
`parametrize` mark for tests, and `params=` plus `request.param` for
fixtures. In ok, `@ok.parametrize` goes on either one, and a fixture gets
its value as an argument
([Parametrized fixtures](../README.md#parametrized-fixtures)).

**Asserts are plain by default.** pytest rewrites every `assert` in test
files so a failure explains itself. ok leaves asserts alone and shows the
test's local variables when one fails. `--assert=rewrite` turns on pytest-style
explanations, cached in `__pycache__` so they cost something only after a
file is edited ([Failing asserts](../README.md#failing-asserts)).

**It can run your pytest suite.** `ok --pytest-compat` runs existing pytest
suites unchanged, well enough to check ok's results and timing against
pytest on real projects. It needs pytest installed and uses it as a library
for `pytest.raises`, `approx` and the like
([Running an existing pytest suite](../README.md#running-an-existing-pytest-suite)).

## Feature by feature

| | pytest | ok |
|---|---|---|
| Finding tests | Imports every test file and collects all tests, then runs them | Parses files with `ast` without importing them; tests start while discovery continues |
| Parallel runs | With the pytest-xdist plugin | Built in, on by default (`-n auto`); `-n 0` for one process |
| A test that crashes the process | Ends the run (xdist restarts the worker) | Reported on that test; a new worker carries on |
| Asserts | Plain `assert`, rewritten for detailed failure messages | Plain `assert`; failures show local variables, or pytest-style messages with `--assert=rewrite` |
| Fixtures | `@pytest.fixture`, scopes function, class, module, package, session; `params`, `autouse`, `request` | `@ok.fixture`, scopes function, module, session; `return` or `yield`; no `autouse` or `request` yet |
| Parametrized fixtures | `@pytest.fixture(params=[...])`, read with `request.param`; a different API from test parametrize | `@ok.parametrize` on the fixture, the same as on a test; the value arrives as an argument, and a test can read it as `fixture__param` |
| Session fixtures | Once per run (once per worker with xdist) | Once per worker; once per run if the fixture names a shared resource |
| Module fixtures with workers | Torn down when the module is done | The file runs on one worker; torn down when the worker ends (for now) |
| Parametrize | `@pytest.mark.parametrize`, expanded at collection, `pytest.param`, indirect | `@ok.parametrize(names, values, ids=)` and `ok.param(*values, id=, xfail=)`, expanded when the test runs; no indirect |
| Skipping | `pytest.skip()`, `skip` and `skipif` marks | `ok.skip()` |
| Expected failures | `xfail` mark, not strict by default; `raises`, `run`, string conditions | `@ok.xfail(reason, raises=, condition=)`: strict (a pass fails), reason required, bool condition only; setup errors stay errors; per case with `ok.param(..., xfail=)` |
| Expecting an exception | `pytest.raises` | `ok.raises(exc, match=)` as a context manager (no function-call form); inside `with check:` for a soft check |
| Soft checks | pytest-check plugin | Built in, as a block around plain asserts: `with check:`, `with check("why"):`. No helper functions like `check.equal` |
| Tests sharing a stateful resource | xdist's `--dist loadgroup` with `xdist_group` marks | `@ok.fixture(resource="db")` or `@ok.resource("db")`; those tests run one at a time, the rest in parallel |
| Checking the setup before tests run | A `pytest_sessionstart` or `pytest_configure` hook, then deselecting in `pytest_collection_modifyitems` | `@ok.startup` runs once before discovery and its value is a fixture; `@ok.only_if(condition)` on a test, fixture or case deselects it |
| `async def` tests | With a plugin (pytest-asyncio, anyio) | Built in |
| Test classes | Yes | Not yet (understood by `--pytest-compat`) |
| Marks and `-m` | Custom marks, select with `-m` | No marks besides `@ok.xfail`, `@ok.resource` and `@ok.only_if` |
| Selecting by name | `-k` with `and` / `or` / `not` expressions, node ids, `@file` | `-k` matches text in the test id; test ids (`file::name[case]`) and `@file` |
| Built-in fixtures | `tmp_path`, `monkeypatch`, `capsys`, `caplog`, `recwarn` and more | `tmp_path`, `check` |
| Output capture | File-descriptor level by default; `-s` turns it off | Python-level `stdout`/`stderr`; `-s` turns it off |
| Configuration | `pytest.ini`, `pyproject.toml`, `tox.ini`, `setup.cfg` | None; options on the command line |
| Plugins and hooks | Hundreds of hooks, large plugin ecosystem | None yet; a few chosen hooks are planned |
| unittest and doctest | Runs both | No |
| Command line options | Many (`--lf`, `--pdb`, `--tb`, `-m`, `--durations`, ...) | `-n`, `-k`, `-x`, `-s`, `-v`, `--collect-only`, `--json`, `--assert`, `--pytest-compat` |
| Dependencies | pluggy, iniconfig, packaging, pygments | None (`--pytest-compat` needs pytest) |
| Platforms | Linux, macOS, Windows | Workers are plain forks talking over pipes on Linux and macOS (`OK_WORKERS=multiprocessing` switches back to multiprocessing), and multiprocessing spawn on Windows; only timed on Linux so far |
| Maturity | Stable, widely used | Early prototype |

## Speed

All timings are wall time, December 2026. The made-up suites were timed on a
4-core Linux container with Python 3.13, pytest 9.2 and pytest-xdist; the
real projects' suites further down on an 8-core M2 Mac. Nothing has been
timed on Windows yet.

3,000 trivial tests (`def test_n(): pass`) in 300 files, median of 3,
December 24 2026 (the README's table, made by `bench/bench.py table`):

| | wall time |
|---|---|
| `ok -n 0` | 0.16s |
| `ok -n 4` | 0.13s |
| `pytest` | 1.40s |
| `pytest -n 4` | 1.82s |

With tests this small, starting workers costs pytest more than it saves. ok
sends fast tests to its workers in small groups and reads their results in
bulk, so `-n 4` is the faster of its two here; with 30,000 trivial tests it
takes 0.57s against 0.69s for `-n 0`. A run of a single test still pays about
10ms to start the workers.

Real projects' suites, run unchanged with `ok --pytest-compat`:

<!-- real-suites:table:start -->
8-core Darwin, Python 3.15.3, December 29 2026; median of 3 to 9 runs. Details and how to rerun: [ok vs pytest on real projects' suites](real-suites.md).

| suite | tests | same outcome | pytest | pytest -n 4 | ok -n 0 | ok -n 4 |
|---|---|---|---|---|---|---|
| Flask | 494 | 494 | 0.93s | 1.1s | 0.63s | 0.35s |
| httpx | 1,418 | 1,418 | 3.7s | can't (fixed port) | 2.4s | can't (fixed port) |
| FastAPI | 5,255 | 5,255 | 63s | 30s | 55s | 18s |
| Pydantic | 17,888 | 17,888 | 55s | can't (ids differ per worker) | 39s | 15s |
| Cards | 478 | 478 | 4.4s | 2.5s | 3.8s | 1.6s |
<!-- real-suites:table:end -->

On these suites most of the time is the tests themselves, so the gap is
smaller than on trivial tests. ok's first result comes well before
`pytest --collect-only` alone finishes.

### Listing tests (`--collect-only`)

An editor such as VS Code lists the tests again whenever it reloads them, so
you wait for this often, not only when you run tests. These are the same
suites on the same machine: `pytest --collect-only` against
`ok --pytest-compat --collect-only`. ok keeps each file's listing, so when
nothing has changed it doesn't import the files again. "First time" is with
that cache empty (`.pyc` files are kept, as they are for pytest).

<!-- real-suites:listing:start -->
| suite | tests | pytest | ok, first time | ok, nothing changed |
|---|---|---|---|---|
| Flask | 494 | 0.29s | 0.22s | 0.09s |
| httpx | 1,418 | 0.49s | 0.31s | 0.08s |
| FastAPI | 5,255 | 3.1s | 2.0s | 0.39s |
| Pydantic | 17,888 | 3.3s | 1.2s | 0.51s |
| Cards | 478 | 0.29s | 0.20s | 0.08s |
<!-- real-suites:listing:end -->

See [ok vs pytest on real projects' suites](real-suites.md) for the versions
behind each number, and how to rerun them.

## When to use which

Use pytest when you rely on its plugins, hooks, marks, test classes,
unittest or doctest support, or need a tool that is stable today.

Try ok when start-up time and parallel runs matter, your tests are plain
functions with fixtures, and you'd like soft checks and shared-resource
handling without plugins. `ok --pytest-compat` is an easy way to see how an
existing suite does under ok without changing it.
