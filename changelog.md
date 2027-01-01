# Changelog

All notable changes to this project will be documented in this file.

<!--

TEMPLATE EXAMPLE ONLY.
DO NOT EDIT ANYTHING BETWEEN TEMPLATE_START AND TEMPLATE_END.

TEMPLATE_START

## [UNRELEASED_TEMPLATE_EXAMPLE] - yyyy-month-dd

### Highlights

- nothing so far

### Migration Notes

- nothing so far

### Added

- nothing so far

### Changed

- nothing so far

### Deprecated

- nothing so far

### Removed

- nothing so far

### Fixed

- nothing so far

### Developer Experience

- nothing so far

TEMPLATE_END

-->

## [Unreleased]

### Highlights

- ok warns about test classes and pytest decorators it ignores, so tests that
  never ran don't look like tests that passed
- A docs page for using ok with coding agents, with lines for your `AGENTS.md`

### Migration Notes

- An unknown or invalid option exits with 4 instead of 2

### Added

- Warnings for test classes, which ok doesn't run, and for pytest's decorators
  and `pytestmark`, which do nothing in ok. They come before the summary line, or as `warning`
  events with `--json`, and don't change the exit code
- [Using ok with coding agents](https://okken.github.io/ok/coding-agents/), and
  an `llms.txt` listing the docs as Markdown

### Fixed

- An unknown or invalid option exits with 4, as documented for usage errors. It
  exited with 2, which means interrupted

## [0.3.3] - 30-Dec-2026

### Highlights

- Documentation has a website: https://okken.github.io/ok/
- Tests are no longer lost when one of them exits or interrupts a worker
- Ctrl-C stops the run even while a fixture is being set up or torn down

### Migration Notes

- Some runs that passed may now fail, because ok reports problems it used to
  miss: a test that calls `sys.exit()` on a worker, and a test that uses an
  `async def` fixture
- To replace an `async def` fixture, make it a plain function, or do the async
  part in the test

### Changed

- The README is shorter, and the documentation is now in `docs/`, with new pages
  for getting started, writing tests, built-in fixtures and the command line.
  It is also a website: https://okken.github.io/ok/
- The PyPI page links to the documentation, source, issues, discussions and
  changelog
- When `-k` matches nothing, ok says what it looks at: file paths and function
  names, with case, and not parametrized case ids. `ok --help` says so too

### Fixed

- A test that uses an `async def` fixture is an error that says ok doesn't
  support those yet. The test got a coroutine instead of the value
- A test that called `sys.exit()` on a worker was lost, along with the tests
  that worker still had to run, and the run could exit 0. It is now an ordinary
  failure, as in pytest, with `-n0`, with `--pytest-compat` and when listing too
- A `KeyboardInterrupt` or, with `--pytest-compat`, `pytest.exit()` in a test
  on a worker stops the run and exits 2, as it already did with `-n0`
- Ctrl-C while a fixture is being set up or torn down, or a test file imported,
  stops the run. It was reported as that test's error and the run went on
- With `--pytest-compat`, a `skipif` or `xfail` condition that raises is an
  error for that test, as in pytest. It crashed ok, or on workers lost tests
- An error in ok's own worker code is reported and exits 1, instead of leaving
  tests out of an otherwise clean run
- An interrupted run gives its workers up to a second to tear down their
  fixtures before it stops them
- `-x` stops the run when a worker crashes, as for any other error
- A worker that dies before its first test is reported and not replaced. When
  every worker did, ok replaced them forever
- A test file that can't be read is an error for that file, like a syntax
  error, and the other files run. It stopped the whole run with a traceback
- Runs with workers no longer hang when ok is started with stdin closed
- A `conftest.py` that can't be read (bad permissions, say) stops the run with a
  clear message instead of a traceback
- `--pytest-compat` silently skipped tests defined inside a `finally`, `with`,
  `for`, `while`, `match` or `except*` block. pytest runs them, and now ok does

### Developer Experience

- ok's tests cover all of its code, on Linux and Windows combined, and CI fails
  if that drops below 100%
- Much of ok's code is simpler, with no change to how it's used
- How to work on ok is in `CONTRIBUTING.md`

## [0.3.2] 29-Dec-2026

### Added

- `ok --pytest-compat --collect-only` (with or without `--json`) lists a
  pytest suite's tests and cases with pytest's ids, without running them,
  and caches each file's listing like ok's own `--collect-only`
- `bench/real_suites.py` checks that pytest and ok list the same tests, and
  times `ok --pytest-compat --collect-only` with and without its cache
- The `finish` event of `--collect-only --json` has `skipped`: files skipped
  at module level (`--pytest-compat` only)
- An `ok.resource(...)` decorator can be named once
  (`workdir = ok.resource("workdir")`) and imported by the test files that use it
- `--pytest-compat` runs tests marked `pytest.mark.xdist_group` on one worker,
  one at a time, so suites like FastAPI's pass in parallel

### Changed

- With no path, `ok` runs the `tests` directory if there is one, instead of
  everything under the current directory. `ok .` still runs everything
- `ok --pytest-compat` with no path still uses the ini file's `testpaths`
  first. An explicit `ok --pytest-compat .` now runs everything; it used to
  run `testpaths`

### Fixed

- On macOS, a parallel run could hang forever once in a while: the system
  sometimes doesn't wake a worker that is waiting its turn for the next test

## [0.3.1] - 29-Dec-2026


### Removed

- All of the methods on `check`: the comparison helpers (`check.equal`,
  `check.is_in` and the rest), `check.raises`, `check.fail`,
  `check.any_failures` and `check.func`. `with check:` and
  `with check("why"):` stay

### Migration Notes

- Replace `check.equal(a, b)` and the other `check` methods with an `assert`
  in a `with check:` block, `check.raises(X)` with
  `with check, ok.raises(X):`, and `check.fail(msg)` with
  `with check: assert False, msg`

### Added

- `ok.raises(exc, match=...)`: fails the test unless the block raises `exc`

### Changed

- Rewritten asserts (`--assert=rewrite` and `--pytest-compat`) explain
  failures more like pytest does: string, list and dict diffs, `not in`, and
  shortened values

### Fixed

- `--pytest-compat`: an `xfail` mark added while a test runs, by the test or a
  fixture, now counts

## [0.3.0] - 28-Dec-2026

### Highlights

- Complete rewrite
- ok is NOT a fork of pytest
- ok IS inspired by pytest

See:

- [README.md](README.md)
- [ok compared to pytest](docs/ok-vs-pytest.md) 
- [ok vs pytest on real projects' suites](docs/real-suites.md)
