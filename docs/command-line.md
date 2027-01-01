# Command line

```
ok [options] [paths or test ids]
```

```
$ ok                    # everything under tests/, CPU-count workers
$ ok .                  # everything under the current directory
$ ok tests -n 0         # in this process, in file order
$ ok -k login -x -v     # filter by name, stop at first failure, one line per test
$ ok "tests/test_db.py::test_save[sqlite-1]"   # run one test case by its id
$ ok --collect-only     # list every test and case, without running them
$ ok --co --no-startup  # list them without running @ok.startup functions
```

ok has no config file; everything is on the command line.

## Choosing what to run

With no path, ok runs the `tests` directory if the current directory has one,
and everything under the current directory if not. Tests kept elsewhere, say
next to the code, need `ok .` when there is also a `tests` directory.

You can give any mix of:

* a directory: `ok tests/api`
* a file: `ok tests/test_db.py`
* a test: `ok tests/test_db.py::test_save`, which runs all its cases
* one case: `ok "tests/test_db.py::test_save[sqlite-1]"`. Quote it, as many
  shells treat `[` specially.

`ok -v` and `ok --collect-only` show the ids. `@FILE` reads arguments from a
file, one per line, for a long list of ids.

`-k TEXT` runs the tests with that text in their file path or function name,
like `tests/test_db.py::test_save`. It's plain text and case matters; there's
no `and`, `or` or `not`. It doesn't look at case ids, the part in brackets.
If nothing matches, ok says so and exits with 5.

## Options

| option | what it does |
|---|---|
| `-n N`, `--workers N` | Number of worker processes. The default, `auto`, is one per CPU. `0` runs the tests in ok's own process, in file order. |
| `-k TEXT` | Only run tests whose path or name contains `TEXT`. |
| `-x`, `--exitfirst` | Stop after the first failure. |
| `-s` | Don't capture printed output; show it as it happens. |
| `-v`, `--verbose` | One line per test, with the reason for skips, expected failures and deselected tests. |
| `--collect-only`, `--co` | List the tests and cases a run would run, without running them. |
| `--no-startup` | With `--collect-only`: don't run [`@ok.startup`](startup-checks.md) functions. |
| `--assert=rewrite`, `--assert=plain` | Whether a failed assert explains itself; see [Rewritten asserts](asserts.md#rewritten-asserts). The default is `plain`, or `rewrite` with `--pytest-compat`. |
| `--pytest-compat` | Run an existing pytest suite; see [Running an existing pytest suite](pytest-compat.md). |
| `--json` | Write JSON lines, for editors and other tools; see [Driving ok from an editor](editor-integration.md). |
| `--version` | Show ok's version. |
| `-h`, `--help` | Show the options. |

## Reading the output

Without `-v`, each test is one character:

| | |
|---|---|
| `.` | passed |
| `F` | failed |
| `E` | error: something other than the test itself went wrong, such as a fixture |
| `s` | skipped |
| `x` | failed, as [expected](expected-failures.md) |

Details of each failure and error come at the end, then a summary line. Tests
dropped by [`@ok.only_if`](startup-checks.md) are counted there as
deselected.

Set the `NO_COLOR` environment variable to turn off color.

## Warnings

ok warns, before the summary line, about things in your test files that
pytest would use and ok ignores:

* test classes, whose tests don't run
* pytest's decorators, such as `@pytest.fixture` and `@pytest.mark.skip`,
  which do nothing in ok. So does `pytestmark`
* fixtures made with `@pytest.fixture` in a helper module, when a test uses
  them

```
warnings:
  tests/test_users.py:8: test class TestLogin was not run: ok runs only top-level test functions
  tests/test_users.py:15: @pytest.fixture on user does nothing in ok; use @ok.fixture
To run a pytest suite as it is, use ok --pytest-compat.
```

Up to 10 are shown and the summary line counts them all. They don't change
the exit code, and `--pytest-compat` doesn't give them.

## Exit codes

| code | meaning |
|---|---|
| 0 | all tests passed |
| 1 | there were failures or errors |
| 2 | interrupted |
| 4 | usage error, such as an unknown option or a path that doesn't exist |
| 5 | no tests found, or all of them were deselected |

Tests run by id that an `@ok.only_if` condition drops are listed with the
reason, and don't make the run fail.
