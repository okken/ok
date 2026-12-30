# ok

[![coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/okken/ok/badges/coverage.json)](https://github.com/okken/ok/actions/workflows/tests.yml?query=branch%3Amain)

`ok` is a small, fast test runner for Python. 

It is an early prototype. 

It is not pytest, and does not try to be compatible with it, but if you know
pytest most of it will look familiar: plain `assert`, fixtures, `conftest.py`,
`parametrize`, `-k`, `-x`, `-v`, `-s`.

What's different:

* **No collection phase.** Discovery walks the tree lazily and feeds a queue.
  The first test starts as soon as the first test file is parsed, while the
  rest of the tree is still being walked.
* **Parallel by default.** Worker processes are built in (`-n auto` is the
  default; `-n 0` runs in one process).
* **Small.** ok is a small, with no dependencies.

See [ok compared to pytest](docs/ok-vs-pytest.md) for a feature-by-feature
table and timings.

## Pre-Alpha State 

I'm still playing with the interface and stuff might change.  
However, if you are trying it out and I change something, and it annoys you, please (politely) let me know, and I'll reconsider.

## Install (from a checkout)

```
$ uv pip install -e .
$ ok --help
```

## Writing tests

```python
import ok


@ok.fixture
def numbers():
    return [1, 2, 3]


def test_sum(numbers):
    assert sum(numbers) == 6


@ok.parametrize("n", [1, 2, 3])
def test_positive(n):
    assert n > 0


def test_later():
    ok.skip("not ready")


@ok.xfail("rounding bug, issue 12")
def test_rounding():
    assert round(2.675, 2) == 2.68
```

* Test files are `test_*.py` or `*_test.py`. Tests are top-level `test*`
  functions (plain or `async def`). Test classes aren't supported yet.
* Fixtures come from the test module and any `conftest.py` files between the
  current directory and the test file (closer ones win). A fixture can
  `return` a value or `yield` one and clean up after the yield.
* Scopes: `function` (default), `module`, `session`. A test file that uses a
  `module` fixture (defined in the file or a `conftest.py` above it) runs on
  one worker, so the fixture runs once per module. Files without one are
  still split across workers. `session` fixtures run once per worker process.
* Wrap a value in `ok.param(..., id="name")` to name that case, or mark it
  with `xfail=`; see [Expected failures](#expected-failures).
* Fixtures can use parametrized values by name (see `examples/demo/sub`),
  and can be parametrized themselves; see
  [Parametrized fixtures](#parametrized-fixtures).
* Tests that share something with state can be kept from running at the same
  time; see [Shared resources](#shared-resources).
* Built-in fixtures: `tmp_path`, `check`.
* A test that is known to fail can say so; see [Expected failures](#expected-failures).
* Failing asserts show your message and the test's local variables, or explain
  themselves with `--assert=rewrite`; see [Failing asserts](#failing-asserts).

### Parametrized fixtures

`@ok.parametrize` works on a fixture the same way it works on a test. The
fixture gets the value as an argument, and every test that uses the fixture,
directly or through another fixture, runs once per value:

```python
@ok.fixture(scope="module")
@ok.parametrize("dialect", ["sqlite", "postgres"])
def db(dialect):
    conn = connect(dialect)
    yield conn
    conn.close()


@ok.parametrize("rows", [1, 100])
def test_save(db, rows):
    ...
```

That runs `test_save[sqlite-1]`, `test_save[sqlite-100]`,
`test_save[postgres-1]` and `test_save[postgres-100]`. There is no
`params=` or `request.param`.

* The decorators can go in either order. `ids=`, `ok.param(..., id=)` and
  `ok.param(..., xfail=)` work as they do on tests.
* Params from the test and from its fixtures combine as a cross product.
  Fixture values come first in the case id and change slowest, so the cases
  for one value run together.
* A `module` or `session` fixture is set up once per value, not once per
  test, and so is a scoped fixture that depends on it. As with other module
  fixtures, each instance is torn down when the worker ends.
* A fixture's params belong to that fixture. Two fixtures can use the same
  name with different values; the test gets every combination. To make
  them agree, see below.
* A test that parametrizes the same name itself picks the values:
  `@ok.parametrize("dialect", ["sqlite"])` on a test runs it with only the
  sqlite `db`. A test param named like the fixture itself (`"db"`) replaces
  the fixture, as before.

A test (or another fixture) can read the value a fixture got by asking for
`<fixture>__<param>`. When `foo` and `bar` are both parametrized on `x`:

```python
def test_both(foo, bar, foo__x, bar__x):
    ...
```

* `foo__x` is read-only. To choose the values, parametrize `x` on the test;
  `@ok.parametrize("foo__x", ...)` is an error that says so.
* The test has to use `foo`, as an argument or through another fixture.
  Asking for `foo__x` without `foo` is an error.
* A misspelled `foo__y` stops with an error that lists `foo`'s params. A
  real fixture named `foo__x` wins over the lookup.

To have several fixtures share one value, parametrize a small fixture that
holds just the value, and have the others take it as an argument. A test
gets one instance of each fixture, so they always match:

```python
@ok.fixture
@ok.parametrize("name", ["sqlite", "postgres"])
def dialect(name):
    return name


@ok.fixture
def db(dialect):
    return connect_db(dialect)


@ok.fixture
def cache(dialect):
    return connect_cache(dialect)


def test_pair(db, cache):
    ...
```

That runs `test_pair[sqlite]` and `test_pair[postgres]`, never a sqlite
`db` with a postgres `cache`. If `db` and `cache` each parametrized
`dialect` themselves, the test would get all four pairs.

### Failing asserts

By default, ok runs your `assert` statements as you wrote them. A failure
shows the line, your message and the test's local variables:

```python
def test_double():
    result = double(2)
    assert result == 5, f"double(2) gave {result}, expected 5"
```

```
_____ FAILED test_math.py::test_double
[call]
  File "test_math.py", line 6, in test_double
    assert result == 5, f"double(2) gave {result}, expected 5"
AssertionError: double(2) gave 4, expected 5
locals:
    result = 4
```

Without a message, that would say only `AssertionError`, so write one that
tells the reader what went wrong:

* Put the actual value in it. `f"Bad {user.name=}"` gives
  `Bad user.name='Bob'`, name and value both.
* It matters most for attributes and function calls, like `user.name` or
  `len(items)`, because the list of local variables doesn't show their values.
* The message is only built when the assert fails, so it costs nothing when
  the test passes.

#### Rewritten asserts

With `ok --assert=rewrite`, ok rewrites the `assert` statements in test
files and `conftest.py` as it imports them, so a failure shows the values
involved without a message, in pytest's format:

```
_____ FAILED test_math.py::test_double
[call]
  File "test_math.py", line 5, in test_double
    assert double(2) == 5
AssertionError: assert 4 == 5
 +  where 4 = double(2)
```

Each part of the expression is evaluated once, as written; nothing is run
again to explain a failure. The rewritten code is cached in `__pycache__`
(as `test_math.cpython-313-ok-rw1.pyc`), so it costs something only the
first time a file is run after an edit: about 0.13 ms per assert, roughly
2.4 times less than pytest's own rewriting. With the cache in place, runs
take as long as without rewriting.

It is off by default, and on by default with `--pytest-compat`, since pytest
suites expect it. `--assert=plain` turns it off in either mode, and
`OK_DONT_REWRITE` (or `PYTEST_DONT_REWRITE`) in a module's docstring leaves
that module alone. Helper modules that aren't test files are left alone.

### Expected exceptions

`ok.raises` fails the test unless its block raises the given exception:

```python
import ok

def test_bad_age():
    with ok.raises(ValueError, match="must be positive") as raised:
        User(age=-1)
    assert "age" in str(raised.value)
```

* It takes an exception class or a tuple of them; subclasses count.
* A block that raises nothing fails the test at the `with` line: `AssertionError: did not raise ValueError`.
* A different exception passes through unchanged, as if `ok.raises` weren't there.
* `match` (a string or a compiled pattern) is searched for in `str(exception)`.
* `.value` is the exception, once the block ends.

To record the failure and let the test go on, put it inside a
[`with check:`](#soft-checks) block.

### Soft checks

An `assert` stops the test. A check records the failure and lets the test
keep going, so one run shows everything that's wrong:

```python
import ok
from ok import check


def test_user(user):
    assert user is not None          # stop here if there's no user
    with check:
        assert user.name == "Ada", f"Bad {user.name=}"
    with check("needs admin"):       # a label for whatever goes wrong in the block
        assert "admin" in user.roles
    with check, ok.raises(PermissionError):
        user.delete_account()
```

```
_____ FAILED test_users.py::test_user
check failed: AssertionError: Bad user.name='Bob'
  test_users.py:8 in test_user -> assert user.name == "Ada", f"Bad {user.name=}"
      user = <User Bob>
check failed: AssertionError: did not raise PermissionError
  test_users.py:11 in test_user -> with check, ok.raises(PermissionError):
      user = <User Bob>
2 failed checks
```

* Any exception in the block is recorded, not just a failed `assert`. The
  first one ends the block, so give each thing you want checked its own.
* Put values in the assert's message, as above; see
  [Failing asserts](#failing-asserts). `with check("why"):` labels the whole
  block, whatever exception it raises.
* Checks count from fixture setup through teardown, and from threads the test
  starts. `ok.skip()`, `KeyboardInterrupt` and `SystemExit` pass straight
  through a check block. A test with a failed check fails even if it later
  calls `ok.skip()`.
* The first 20 failed checks of a test are shown in full; the rest are counted.
  All of them are on the result, including results from worker processes.

### Expected failures

`@ok.xfail(reason)` marks a test that is known to fail. It still runs; a
failure is reported as `xfailed` and doesn't fail the run.

```python
import sys

import ok


@ok.xfail("parser bug, issue 12", raises=KeyError)
def test_parse_empty():
    parse("")["name"]


@ok.xfail("timezone bug", condition=sys.platform == "win32")
def test_local_time():
    ...


@ok.parametrize("text, words", [
    ("a b", 2),
    ok.param("a  b", 2, xfail="double spaces, issue 14"),
    ok.param("", 0, id="empty", xfail=ok.xfail("issue 15", raises=IndexError)),
])
def test_count_words(text, words):
    assert count_words(text) == words
```

* It is strict: a test that passes is a failure (`[XPASS(strict)]`), so a
  fixed bug can't hide behind an old mark. Take the mark off.
* A reason is required. `raises=` (an exception class or a tuple) narrows the
  expected failure; any other exception fails the test as usual.
* `condition=` is a plain bool; when it's false the mark does nothing.
* Failed soft checks count as the test failing, so they are the expected
  failure too (but not when `raises=` is given and nothing was raised).
* Errors in fixture setup or teardown stay errors, and `ok.skip()` still
  skips. One `@ok.xfail` per test; on a parametrized test it covers every case.
* `ok.param(*values, id=, xfail=)` gives one parametrized case its own id or
  mark. `xfail=` takes a reason, or `ok.xfail(...)` for `raises=` and
  `condition=`. A case's own mark replaces the test's mark for that case.
* There's no `run=False` (use `ok.skip()`), no string conditions and no
  `strict=False`. `pytest.mark.xfail` under `--pytest-compat` keeps pytest's
  own rules, non-strict unless the suite sets `xfail_strict`.

### Shared resources

Some tests use something that only one test can use at a time: a database,
a lab instrument, an outside API with rate limits, a directory outside
`tmp_path`. Name it on the fixture that provides it:

```python
import ok


@ok.fixture(scope="session", resource="db")
def db():
    conn = connect()
    yield conn
    conn.close()


@ok.fixture
def user(db):              # uses the database through db
    return db.make_user()


def test_login(user):      # runs one at a time with every other "db" test
    ...


@ok.resource("filesystem")  # no fixture? mark the test
def test_writes_config():
    ...
```

To use the same `@ok.resource` in many files, give it a name in one place and
import it:

```python
# tests/resources.py
import ok

workdir = ok.resource("workdir")
```

```python
# tests/test_config.py
from resources import workdir


@workdir
def test_writes_config():
    ...
```

Coming from pytest-xdist? `@ok.resource("name")` does the job of
`@pytest.mark.xdist_group("name")`, with nothing like `--dist loadgroup` to
remember on the command line.

* Every test that reaches the fixture, directly or through other fixtures,
  runs on one worker, one at a time. The rest of the suite stays parallel on
  the other workers.
* A `session` fixture with a resource is set up once for the whole run, not
  once per worker, since only that worker uses it.
* `resource=` takes a name or several (`resource=("db", "cache")`).
  `@ok.resource(...)` adds names to a single test.
* All resource tests share that one worker, so tests for different resources
  (say `"db"` and `"instrument"`) also run one at a time. That keeps a test
  that uses two resources safe.
* If that worker crashes, the test it was running is reported and a new
  worker carries on with the rest of the resource tests. A `session` resource
  fixture is set up again in the new worker.
* ok finds resource tests while it reads test files, before importing them.
  It can't see a fixture that `conftest.py` imports from another module; a
  test that turns out to use one is reported as an error instead of running
  alongside other resource tests. Define the fixture with `@ok.fixture` in the
  test file or a `conftest.py`, or put `@ok.resource` on the test. A named one
  like `workdir` above is found through imports of your own files, as long as
  it is a plain `name = ok.resource(...)` at the top level of one.
* With `-n 0` everything runs one at a time anyway.

### Checking the setup before tests run

Some suites need to ask something before they know which tests make sense:
which version a database server runs and which extensions it has, how many
GPUs a machine has, which options a lab instrument was bought with. Put that
code in a function marked `@ok.startup`, and give tests a condition with
`@ok.only_if`:

```python
# conftest.py
import os
from types import SimpleNamespace
import ok

DATABASE_URL = os.environ["DATABASE_URL"]


@ok.startup
def db_server():
    """Runs once, in the main process, before ok looks for tests or starts workers."""
    with connect(DATABASE_URL) as conn:      # your driver
        return SimpleNamespace(
            version=conn.server_version,     # like (16, 4)
            extensions=conn.installed_extensions(),
            index_types=conn.index_types(),  # from pg_am
        )


@ok.fixture(scope="session", resource="db")
def db():
    conn = connect(DATABASE_URL)
    yield conn
    conn.close()


def has_pgvector(db_server):                 # a named function works as a condition
    return "vector" in db_server.extensions


@ok.fixture
@ok.only_if(has_pgvector, reason="pgvector not installed")
def vectors(db):
    ...
```

```python
# test_db.py
import ok


def test_connects(db_server):                # the startup value is a fixture
    assert db_server.version >= (14,)


@ok.only_if(lambda db_server: db_server.version >= (17,), reason="needs Postgres 17+")
def test_merge_returning(db):
    ...


@ok.parametrize("index", ["btree", "gin", "hnsw"])
@ok.only_if(lambda db_server, index: index in db_server.index_types, reason="index type not available")
def test_build_index(db, index):
    ...


def test_similarity_search(vectors):         # dropped by the fixture's condition
    ...
```

Against Postgres 16 without pgvector:

```
$ ok -v
test_db.py::test_connects PASSED
test_db.py::test_merge_returning DESELECTED (needs Postgres 17+)
test_db.py::test_build_index[btree] PASSED
test_db.py::test_build_index[gin] PASSED
test_db.py::test_build_index[hnsw] DESELECTED (index type not available)
test_db.py::test_similarity_search DESELECTED (fixture vectors: pgvector not installed)

3 passed, 3 deselected in 0.05s
```

The same pattern fits hardware: count the GPUs at startup and drop the cases
that need more, or read an instrument's options and drop the tests for
options it doesn't have.

* A startup function runs once per run, not once per worker. Its return
  value, or the value it yields, becomes a fixture with the function's name
  for every test, fixture and condition. Code after `yield` runs when the
  whole run is over.
* Each worker gets a copy of the value, so it has to be plain data that
  pickles: numbers, strings, sets, dicts, a `SimpleNamespace`. Open the
  connection tests use in a fixture, like `db` above.
* Startup functions take no arguments, and live in a `conftest.py` that
  covers the whole run: the one at the root, or one above the paths you give
  ok (`ok tests` also reads `tests/conftest.py`). If one fails, no tests run.
* A condition is a function, a lambda or a named one. ok fills its arguments
  by name from startup values and from the case's own parametrize values,
  and calls it once per case before setting up any fixture. If it returns
  something false, that case is deselected.
* On a fixture, a condition covers every test that uses the fixture,
  directly or through another fixture, and it can also take the fixture's
  own parametrize values.
* Deselected tests are counted in the summary and listed with `-v`, with the
  `reason=` or the condition itself. They don't fail the run. If every test
  is deselected, ok exits with 5, as when there are no tests.
* A condition that raises, or that asks for a name that is neither a startup
  value nor a parametrize value, makes the test an error.
* Not with `--pytest-compat`, which keeps pytest's own ways of doing this.

## Running

```
$ ok                    # everything under tests/, CPU-count workers
$ ok .                  # everything under the current directory
$ ok tests -n 0         # in this process, in file order
$ ok -k login -x -v     # filter by id, stop at first failure, one line per test
$ ok "tests/test_db.py::test_save[sqlite-1]"   # run one test case by its id
$ ok --collect-only     # list every test and case, without running them
$ ok --co --no-startup  # list them without running @ok.startup functions
```

With no path, ok runs the `tests` directory if the current directory has one,
and everything under the current directory if not. Tests kept elsewhere, say
next to the code, need `ok .` when there is also a `tests` directory.

`ok --json` (with or without `--collect-only`) writes a stream of JSON lines
for editors and other tools instead; see
[Driving ok from an editor](docs/editor-integration.md).

Exit codes: 0 all passed, 1 failures or errors, 2 interrupted, 4 usage error,
5 no tests found. Tests run by id that an `@ok.only_if` condition drops are
listed with the reason, and don't make the run fail.

## Running an existing pytest suite

```
$ ok --pytest-compat              # the ini file's testpaths, else tests/, else .
$ ok --pytest-compat tests -n 4
$ ok --pytest-compat --collect-only   # list the tests and cases, with pytest's ids
```

`--pytest-compat` is a "good enough" pytest mode, meant for running real
projects' suites unchanged so ok can be checked and timed against pytest. It
understands `@pytest.fixture` (scopes, params, autouse, overrides, fixtures
in classes), `request`, `Test*` classes, the parametrize, skip, skipif,
xfail, usefixtures, filterwarnings and anyio marks, the common built-in
fixtures (tmp_path, monkeypatch, capsys, caplog, recwarn, ...), fixtures from
installed plugins, `filterwarnings` from the ini file, and pytest's default
import mode. Tests marked `xdist_group` run on one worker, one at a time (see
[Shared resources](#shared-resources)); all groups share that worker, and a
mark set by a hook, inside `pytest.param` or on a base class isn't seen. pytest must be installed; ok uses it as a library for
`pytest.raises`, `approx` and the like. Asserts are rewritten as in pytest
(see [Failing asserts](#failing-asserts); `--assert=plain` turns that off). There is no hook system beyond
`pytest_addoption` and `pytest_make_parametrize_id`.

> **Compatibility is best effort.** Many suites run unchanged, but one that
> leans on conftest hooks, plugins or elaborate fixtures may hit errors or
> get different results than under pytest. The same goes for adding
> `--collect-only`: the list may not match pytest's exactly. Compare against
> a pytest run before relying on either.

Checked on five projects' suites, at specific commits with their full test
dependencies installed; each test gets the same outcome as under pytest
unless the table says otherwise. Other versions or setups may differ. `python bench/real_suites.py run --write`
reruns them and rewrites this table:

<!-- real-suites:table:start -->
8-core Darwin, Python 3.15.3, December 29 2026; median of 3 to 9 runs. Details and how to rerun: [ok vs pytest on real projects' suites](docs/real-suites.md).

| suite | tests | same outcome | pytest | pytest -n 4 | ok -n 0 | ok -n 4 |
|---|---|---|---|---|---|---|
| Flask | 494 | 494 | 0.93s | 1.1s | 0.63s | 0.35s |
| httpx | 1,418 | 1,418 | 3.7s | can't (fixed port) | 2.4s | can't (fixed port) |
| FastAPI | 5,255 | 5,255 | 63s | 30s | 55s | 18s |
| Pydantic | 17,888 | 17,888 | 55s | can't (ids differ per worker) | 39s | 15s |
| Cards | 478 | 478 | 4.4s | 2.5s | 3.8s | 1.6s |
<!-- real-suites:table:end -->

## How it works

```
main process (one thread)                  worker processes (N)
walk + ast-parse files, a few at a time --> task queue --> import, fixtures, run
print results, between discovery steps  <-- one pipe per worker <--
```

* `discover.py` walks directories with `os.scandir` and parses each test file
  with `ast` to find test functions *without importing it*. Each test is
  queued as soon as it is found.
* `execute.py` imports modules on demand inside each worker (cached), sets up
  fixtures, runs the test, and expands `parametrize` there, at run time.
* Tests that use a shared resource go on a second queue, the resource lane.
  Only worker 0 reads it, and it takes lane work before shared work.
* `runner.py` starts workers before discovery (fork on Linux: ~10ms to first
  result), then runs discovery a few tests at a time between reading results,
  in the one main thread. Once results show tests are fast, it queues
  consecutive tests from a file in groups of up to 16. Workers write each
  result to their pipe as soon as it exists, and the main process reads whole
  pipe-fulls at once. Before each test a worker writes the test's id to shared
  memory, so a crash (segfault, `os._exit`) is pinned on the test that caused
  it, and a replacement worker runs whatever was left of its group.

## Where Rust would help

Measured on 3,001 trivial tests in 300 files, most of ok's own time is
Python startup and importing test modules, which Rust can't remove. The parts
that would benefit, in order:

1. **Discovery** (`discover.py`): parallel directory walking (the `ignore`
   crate, which also understands `.gitignore`) and parsing test files with
   `ruff_python_parser` instead of `ast`. This matters for big trees and is
   self-contained: one function in, a stream of items out.
2. **Result handling and reporting**: pickling results and printing is cheap
   now, but becomes noticeable at tens of thousands of tests per second.
3. **Scheduling**: a Rust core could own the queue, worker pool and crash
   handling, leaving Python to import modules and call tests.

Running tests, fixtures and imports stay in Python.

## Rough numbers

<!-- bench:table:start -->
3,000 tests in 300 files (30 directories with the same ten file names), on a
4-core Linux, Python 3.13.18, pytest 9.2.0, pytest-xdist 3.9.0, pytest run with
`--import-mode=importlib` (needed for duplicate file names), December 24 2026.
Median of 3 runs; "first test starts" is from launch until the first
test's body runs. Made by `python bench/bench.py table --write`.

| | wall, trivial tests | first test starts | wall, 2ms tests |
|---|---|---|---|
| `ok -n 0` | 162ms | 46ms | 6.68s |
| `ok -n 4` | 132ms | 54ms | 1.77s |
| `pytest` | 1.40s | 459ms | 8.43s |
| `pytest -n 4` | 1.82s | 758ms | 3.15s |
<!-- bench:table:end -->

With trivial tests, starting workers costs pytest more than it saves; ok
sends fast tests to workers in small groups and reads results in bulk, so its
workers come out ahead. pytest does a lot more (plugins, hooks, assertion rewriting by
default), so this is not a fair fight, but it shows the effect of not
collecting first. See [ok compared to pytest](docs/ok-vs-pytest.md) for
timings on real projects' suites.

## Not done yet

* Run-time parametrization driven by fixtures (a fixture deciding how many
  cases a test has).
* Test classes, custom marks.
* Starting tests in the main process while workers spin up.
* Tearing down a module fixture when its module is done, not when the worker
  ends.
* An extension mechanism, with hooks in a few chosen places only.

## Development

ok tests itself:

```
$ ok tests
```

To run the tests on every supported Python (3.11 through 3.15, plus the
free-threaded 3.14t and 3.15t), use
[tox](https://tox.wiki). With [uv](https://docs.astral.sh/uv/) you don't
need to install anything first; tox-uv makes the environments fast to build:

```
$ uvx --with tox-uv tox -p auto      # all versions, in parallel
$ uvx --with tox-uv tox -e py312     # one version
$ uvx --with tox-uv tox -e py315t    # free-threaded 3.15
$ uvx --with tox-uv tox -e coverage  # coverage report, plus htmlcov/index.html
```

Some code only runs on one OS or Python version. To combine them, run
`tox -e coverage-run` on each, put all the `.coverage.*` files in one checkout
and run `tox -e coverage-report`. The `tests` workflow does this for Linux and
Windows and puts the combined report in the run's summary and in a comment on
the pull request. It fails if the combined total is below 100%, so cover new
lines with a test, or mark one that can't be tested with `# pragma: no cover`
and the reason. A run on one machine shows less than 100%, as it can't reach
the other OS's lines. Runs on `main` update the coverage badge above.

Versions that aren't installed are skipped. The `tests` GitHub workflow runs
the same tox environments: all of them on Linux, and 3.11, 3.15 and 3.15t on
Windows. macOS is off there for now, so run tox on a Mac.

### Speed checks

`bench/bench.py` builds sample suites in a temporary directory and times ok
from this checkout against pytest, and against ok at any git ref. It needs
only Python; install `pytest` and `pytest-xdist` to get the pytest columns.

```
$ python bench/bench.py check                       # fail if ok is slower than pytest
$ python bench/bench.py check --against HEAD~3       # ...or more than 10% slower than 3 commits ago
$ python bench/bench.py check --against v0.2.0 --max-slowdown 5
$ python bench/bench.py table --write               # refresh the "Rough numbers" table above
```

`check` runs five suites (one test, 3,000 trivial tests, 1,200 fixture
tests, 400 tests that each wait 10ms, 3,000 tests that each do 20µs of work)
and takes about 2 minutes with `--against`. It also checks target 4 from the
speed targets: with 4 workers, the suites whose tests do no work may take at
most 40ms longer than with none (the cost of starting workers), the 20µs
suite must be faster with workers, and the waiting suite must finish in 1.15s. Both copies of ok run on the same machine in the same run, with
runs interleaved, so the comparison holds up on a busy laptop. Differences
under 10ms are ignored. `--suites startup,trivial --runs 3` makes it quicker.
`table` takes a few minutes, mostly pytest on the 2ms tests.

Every pull request runs the same check on GitHub Actions
(`.github/workflows/speed.yml`), after ok's own tests: against the branch the
pull request targets, allowing 10%, and against pytest. Shared runners have
slow moments, so a suite that fails is timed again with twice the runs (up to
twice) and the job fails only if it still fails. The job doesn't check the
absolute budgets from the speed targets, because a runner's speed differs
from the machine they were set on.

`--against` takes any branch, tag or commit whose `src/ok` is this restarted
ok (not the older pytest fork on `main` today). `--json FILE` saves the
medians, for keeping a record.

### Crash stress

`bench/crash_stress.py` checks target 6, that crashes never stall a run. It
runs `ok -n 4` on a suite with a test that segfaults and one that calls
`os._exit`, 100 times by default, and fails a run that takes more than 0.5s
longer than the same suite without crashes, misses either crash by name, or
loses any other test. `--runs 25` makes it quicker, and the pull request job
runs it that way after the speed check.

```
$ python bench/crash_stress.py
Without crashes the suite takes 0.42s; each run may take 0.92s.
100 of 100 runs met target 6. Times: median 0.43s, slowest 0.46s (budget 0.92s).
```
