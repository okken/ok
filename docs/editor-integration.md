# Driving ok from an editor

This is for people writing an editor or IDE integration for ok, such as a
VS Code extension built on its Testing API. It covers three things:

1. Listing tests: `ok --collect-only --json`.
2. Running chosen tests by id: `ok --json ID ...` or `ok --json @FILE`.
3. Reading results as they happen: the `--json` event stream.

The format is version 1 (the `format` field of the `start` event). New keys
may be added without changing it; a change that could break a reader raises it.

## Test ids

Every test case has an id:

```
tests/test_users.py::test_login
tests/test_users.py::test_save[sqlite-100]
```

The part before `::` is the file, relative to the directory ok runs in (the
`root` of the `start` event). Then the function name, then the case id in
brackets when the test is parametrized (by `@ok.parametrize` on the test or
on a fixture it uses). Case ids can hold almost anything, including `::`
and brackets, so to split an id take the file up to the first `::`, the
name up to the next `[`, and the case as everything between that `[` and
the final `]`. Each event gives `test` (the id without the case), `name` and
`case` already split. On Windows the file part of an id uses `\`, as ok
prints it there; pass ids back to ok unchanged.

Any id from `--collect-only` can be passed back to ok to run exactly that:

```
$ ok "tests/test_users.py::test_save[sqlite-100]" tests/test_users.py::test_login
```

* An id without a case (`file::name`) runs every case of that test.
* A plain file or directory runs everything in it, whatever ids name it too.
* Tests run in file order, not the order the ids were given.
* `-k`, `-x` and `-n` still apply.
* An id that matches nothing is not dropped: it gets a result with outcome
  `error` and a message that says what is missing (for a case, it lists the
  cases the test does have). A test renamed since the last listing shows
  up this way.
* For long lists, write one argument per line to a file and pass `@FILE`
  (command lines on Windows top out around 32,000 characters):

  ```
  $ ok --json @/tmp/ok-ids.txt
  ```

Ids don't work with `--pytest-compat` yet; ok stops with exit code 4.
`--collect-only` and `--json` do work there (see [Listing a pytest
suite](#listing-a-pytest-suite-ok---pytest-compat---collect-only---json)),
so an editor can list a pytest suite and run it by file and `-k`, but not
yet one case by id.

## The event stream

With `--json`, ok writes one JSON object per line to stdout instead of its
usual output, and flushes each line as it is written, so it can be read as
the run goes. Every object has an `event` key. Read stdout line by line and
ignore events and keys you don't know.

Only ok writes to that stream. ok points file descriptor 1 at stderr for the
rest of the run (workers included), so a test that prints with `-s`, starts
a subprocess or writes from C code can't break a line. That output shows up
on stderr. Show stderr to the user if the run fails without a `finish`.

Paths in events are relative to `root`, with `/` as the separator on every
platform, unless they are outside `root` (then they are absolute). Lines
are 1-based; `null` means unknown. The `line` of a test is the line of its
`def`, below any decorators.

### Listing tests: `ok --collect-only --json` (or `--co --json`)

```
{"event":"start","format":1,"mode":"collect","root":"/home/me/proj","workers":0,"pid":4242}
{"event":"collected","id":"tests/test_db.py::test_save[sqlite-1]","test":"tests/test_db.py::test_save","case":"sqlite-1","name":"test_save","path":"tests/test_db.py","line":14,"xfail":null,"deselected":null}
{"event":"collected","id":"tests/test_db.py::test_count[3]","test":"tests/test_db.py::test_count","case":"3","name":"test_count","path":"tests/test_db.py","line":22,"xfail":"rounding bug, issue 12","deselected":null}
{"event":"collected","id":"tests/test_db.py::test_vector","test":"tests/test_db.py::test_vector","case":null,"name":"test_vector","path":"tests/test_db.py","line":30,"xfail":null,"deselected":"needs pgvector"}
{"event":"error","id":"tests/test_bad.py::test_x","test":"tests/test_bad.py::test_x","case":null,"name":"test_x","path":"tests/test_bad.py","line":3,"message":"ModuleNotFoundError: No module named 'nope'","details":"[import]\n  File ..."}
{"event":"finish","mode":"collect","collected":3,"skipped":0,"errors":1,"duration":0.084,"exit_code":1}
```

`collected`, one per test case, in file order:

| key | |
|---|---|
| `id` | the full id, to pass back to ok |
| `test` | the id without the case: the parent node for a parametrized test |
| `case` | the case id, or `null` when the test isn't parametrized |
| `name` | the function name |
| `path`, `line` | where the test's `def` is |
| `xfail` | the reason when the case is marked with `@ok.xfail` or `ok.param(..., xfail=)`, else `null` |
| `deselected` | the reason when an `@ok.only_if` condition is false, so a run would skip it, else `null` |
| `unchecked` | with `--no-startup`: the reasons of `only_if` conditions that weren't checked because they need a startup value. Empty otherwise |

To list cases, ok has to import each test file and its `conftest.py`
files, so module-level code runs, as with `pytest --collect-only`. No fixture
is set up and no test runs. `@ok.startup` functions do run first, as they do
before a run, because `only_if` conditions need their values. A suite whose
startup code talks to hardware or a server will do that on every listing.

To list without that, add `--no-startup`:

```
$ ok --collect-only --no-startup --json
```

Startup functions don't run. Conditions that take only parametrize values
are still checked and fill in `deselected`. A condition that needs a startup
value can't be checked, so the case is listed with `deselected: null` and
the condition's reason in `unchecked`. An editor can show every case and
let a run decide; see [Running tests that turn out to be
deselected](#running-tests-that-turn-out-to-be-deselected). `--no-startup`
is only for listing: a run always runs startup, and `ok --no-startup`
without `--collect-only` stops with exit code 4.

#### How fast listing is, and the cache

Listing is mostly Python importing test files and what they import, so ok
keeps what it found for each test file in `__pycache__`, next to the file's
`.pyc`, and reuses it while the file hasn't changed. A file read from the
cache is neither parsed nor imported. An entry is used again only while
these are unchanged (size and modification time):

* the test file, and every `conftest.py` between it and the root;
* the project's own modules (anything under the root that isn't installed in
  a virtual environment, such as helper modules or the package under test
  when it's installed from the checkout) that were imported by then. A
  parametrize list built in a helper module is covered this way;
* ok itself, the root, and the Python version.

Files that failed to list aren't cached, so they are tried again next time.
Nothing is cached when `@ok.startup` functions ran with values, since
`only_if` conditions may depend on them: use `--no-startup` (or have no
startup functions) to get the cache. Nothing is written when
`PYTHONDONTWRITEBYTECODE` is set. To clear it, delete the `*.ok-list*.json`
files in `__pycache__` (or the `__pycache__` directories).

A change to an installed package doesn't clear the cache. If a listing
looks out of date after upgrading a dependency, clear it.

After listing, ok exits without Python's usual cleanup of every imported
module, once all output is written; for a big suite that cleanup took about
a third of a second. Runs exit normally.

Rough numbers, from a 4-core Linux machine with Python 3.13:

| suite | first listing | nothing changed | one test file changed |
|---|---|---|---|
| made-up ok suite, 300 files, 9,000 cases | 0.68 s | 0.09 s | 0.09 s |
| Pydantic's tests, 261 files, 17,844 cases | 1.5 s (4.4 s with no `.pyc` files) | 0.23 s | 0.28 s |

Pydantic's suite is pytest style. Its row was measured on December 25,
before `--collect-only` took `--pytest-compat`, with a script that lists it
the same way through this cache; pytest took 7.0 s to list it on the same
machine. `bench/real_suites.py` now times `ok --pytest-compat
--collect-only` itself, with and without the cache, on four projects' suites
(see [ok vs pytest on real projects' suites](real-suites.md)). Changing a
`conftest.py` or a module of the package under test relists everything
below it.

#### Listing a pytest suite: `ok --pytest-compat --collect-only --json`

With `--pytest-compat`, ok lists what `ok --pytest-compat` would run, found
the way that mode finds it: the ini file's `testpaths` (when no path is
given) and `python_files`,
`Test*` classes, fixture params and `pytest.mark.parametrize`, with the
same ids pytest gives (ok builds them with pytest's own code). The events
are the same, with these differences:

* A test in a class has the class in its id and `name`:
  `tests/test_a.py::TestUser::test_save[1]`, `"name":"TestUser::test_save"`.
  `line` is the method's `def`.
* `xfail` is the mark's `reason` (an empty string when it has none) when a
  `pytest.mark.xfail` applies, `null` otherwise. A string condition is
  evaluated, as a run would; skip marks aren't shown.
* `deselected` is always `null` and `unchecked` always empty: there are no
  `@ok.startup` functions in this mode.
* A file that skips itself at module level, such as with
  `pytest.importorskip`, lists nothing and adds one to `skipped` in
  `finish`, as pytest counts it.
* `-k` leaves out files before they are imported, as a run does, so a file
  that `-k` doesn't match isn't reported even if it fails to import. pytest
  imports every file first.
* Only what a run understands is used. There are no collection hooks such
  as `pytest_collection_modifyitems`, so tests a suite deselects in a hook
  are listed (and run).

These listings are cached as ok's own are, in
`__pycache__/<name>.ok-list<N>-compat.json`, keyed also on the ini file
(pytest.ini, pyproject.toml, tox.ini or setup.cfg). A file that skipped
itself is cached too, so installing the package an `importorskip` was
waiting for needs the cache cleared, as any upgraded dependency does.

#### Errors

`error` is something that kept a test from being listed: a file that fails
to import (one event per test in the file, so each can be marked), a fixture
problem, an `only_if` condition that raised, or an id that matches nothing.
`message` is short; `details` is the full text with the traceback. An `error`
with `"id": null` is about the whole run, such as a failing `@ok.startup`
function; nothing is listed after it.

The exit code is 0, 1 when there were errors, or 5 when nothing was found.

### Running tests: `ok --json [IDS or PATHS]`

```
{"event":"start","format":1,"mode":"run","root":"/home/me/proj","workers":8,"pid":4243}
{"event":"started","id":"tests/test_db.py::test_save[sqlite-1]"}
{"event":"result","id":"tests/test_db.py::test_save[sqlite-1]","test":"tests/test_db.py::test_save","case":"sqlite-1","name":"test_save","path":"tests/test_db.py","line":14,"outcome":"failed","duration":0.0031,"message":"AssertionError\nlocals:\n    rows = 1","details":"[call]\n  File \"/home/me/proj/tests/test_db.py\", line 16, in test_save\n    assert rows == 2\nAssertionError\nlocals:\n    rows = 1","failures":[{"message":"AssertionError\nlocals:\n    rows = 1","path":"tests/test_db.py","line":16}],"output":"connecting\n","worker":"w3"}
{"event":"finish","mode":"run","counts":{"failed":1,"passed":41,"deselected":2},"duration":0.52,"interrupted":false,"exit_code":1}
```

`started` comes just before a case runs, from whichever worker runs it. With
workers, the events of different tests interleave; match them by `id`. A
case that is deselected, or that hits an error before it can run (its file
didn't import, say), gets a `result` with no `started` before it.

`result`, one per case that ran or was reported:

| key | |
|---|---|
| `id`, `test`, `case`, `name`, `path`, `line` | as in `collected` |
| `outcome` | `passed`, `failed`, `error`, `skipped`, `xfailed`, `xpassed` or `deselected` |
| `duration` | seconds, for the call and its function fixtures |
| `message` | failed or error: what went wrong, without the traceback (with the test's locals when ok shows them). Skipped, xfailed, deselected: the reason. Otherwise `""` |
| `details` | the full text ok would print, traceback included |
| `failures` | for failed and error: where it went wrong, as `{"message", "path", "line"}`. One per failed soft check (`with check:`), then one for the exception that stopped the test, at the deepest traceback line in the test's own file (or the deepest line at all). Empty otherwise |
| `output` | captured print output (stdout and stderr) of the test; `""` with `-s` |
| `worker` | `main` with `-n 0`, else `w0`, `w1`, ... |

`failed` is an assert or exception in the test, or a failed check; `error` is
a problem in fixture setup or teardown, an import error, or an id that
matches nothing. ok's own `@ok.xfail` is strict, so a case that passes
anyway is `failed`; `xpassed` only comes from `--pytest-compat`.

A result can have an id that was not listed: when a file fails to import,
or a test's fixtures are wrong, there is one `error` result for the whole
test, with no `case`. Mark every case under `test` with it. When a worker
process crashes, the test it was running gets an `error` result whose
`line` is `null`.

`error` with `"id": null` reports a problem with the run as a whole: a
failing `@ok.startup` function (then no test runs), a session fixture whose
teardown failed, or a worker that died between tests.

### Running tests that turn out to be deselected

An editor may run an id that an `only_if` condition drops once startup has
run: a test listed with `--no-startup`, or one listed before the hardware
or server changed. That is not an error. The case gets a `result` with
outcome `deselected` and the condition's reason as `message`, the same as in
any run, with no `started` before it. In the terminal, a run by id lists each
deselected test with its reason, even without `-v`:

```
$ ok "tests/test_scope.py::test_channel_offset[3]"
ok: running tests in tests/test_scope.py (8 workers)

tests/test_scope.py::test_channel_offset[3] DESELECTED (channel not on this model)

1 deselected in 0.04s
```

A run by id where everything was deselected exits with 0, since every id was
found and answered. (A run of paths where nothing is left to run still exits
with 5, "no tests".) When the listing and the run disagree on the reason, the
run's is the one to show: it was checked with the startup values.

`finish` is always last: `counts` by outcome, `duration` in seconds,
`interrupted` (Ctrl-C), and `exit_code`. The process exit code is the same:
0 all passed, 1 failures or errors, 2 interrupted, 4 usage error, 5 no tests
(see above for runs by id where everything was deselected).

### What isn't there yet

* `started` events don't come in `--pytest-compat` mode.
* There's no way to ask ok to watch for changes; run it again on save.
* Debugging: run ok under debugpy with `-n 0`, so breakpoints are hit in
  the process the debugger is attached to:
  `python -m debugpy --listen 5678 --wait-for-client -m ok -n 0 --json ID`.
