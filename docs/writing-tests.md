# Writing tests

## What ok finds

* **Files** named `test_*.py` or `*_test.py`.
* **Functions** in them whose names start with `test`, at the top level of
  the file. Test classes aren't supported yet, so ok doesn't
  run methods; it [warns](command-line.md#warnings) when it leaves some out.

ok looks through subdirectories too. It skips hidden directories and ones that
don't hold your tests: `venv`, `build`, `dist`, `node_modules`,
`site-packages`, `__pycache__` and `*.egg-info`.

To see what ok finds without running anything, use `ok --collect-only`.

A test file can import helper modules that sit next to it. Give test files
and helpers different names: helpers in two directories with the same name
get mixed up, as Python imports only one of them.

## Passing and failing

A test passes if it finishes, and fails if it raises an exception. Most
tests use `assert`:

```python
def test_upper():
    result = "ok".upper()
    assert result == "OK", f"got {result!r}"
```

See [Asserts, exceptions and soft checks](asserts.md) for writing helpful
messages, testing that code raises an exception, and recording several
failures in one test.

What a test prints is shown only if it fails. `ok -s` shows it as it happens.

## One test, many values

`@ok.parametrize` runs a test once per value:

```python
import ok


@ok.parametrize("n", [1, 2, 3])
def test_positive(n):
    assert n > 0, f"{n=}"


@ok.parametrize("text, words", [
    ("", 0),
    ("one", 1),
    ("one two", 2),
])
def test_count_words(text, words):
    count = len(text.split())
    assert count == words, f"{text!r} has {count} words, expected {words}"
```

With several names, separate them with commas and give each case as a tuple.

Each case has an id made from its values, like `test_positive[2]` or
`test_count_words[one two-2]`. To choose the ids yourself, use `ids=` for all
of them, or `ok.param` for one:

```python
@ok.parametrize("a, b, total", [(1, 2, 3), (2, 2, 4)], ids=["small", "even"])
def test_add(a, b, total):
    assert a + b == total, f"{a} + {b} gave {a + b}, expected {total}"


@ok.parametrize("path", ["/", ok.param("/a/b/c", id="nested")])
def test_absolute(path):
    assert path.startswith("/"), f"{path=}"
```

Use the decorator twice to run every combination. This is four tests:

```python
@ok.parametrize("size", ["small", "large"])
@ok.parametrize("color", ["red", "blue"])
def test_shirt(size, color):
    ...
```

Fixtures can be parametrized the same way; see
[Parametrized fixtures](fixtures.md#parametrized-fixtures). `ok.param` can
also mark one case as an [expected failure](expected-failures.md).

## Skipping a test

Call `ok.skip` with a reason, from a test or a fixture:

```python
import shutil

import ok


def test_needs_git():
    if shutil.which("git") is None:
        ok.skip("git isn't installed")
    ...
```

A skipped test doesn't fail the run. The reason is shown with `ok -v`.

There are two related tools:

* For a test that is known to fail, use [`@ok.xfail`](expected-failures.md).
* To decide from the test environment (a server's version, the hardware),
  use [`@ok.only_if`](startup-checks.md).

## Async tests

Write the test with `async def`. ok runs it with `asyncio.run`, so each test
gets a new event loop:

```python
import asyncio


async def test_sleep():
    result = await asyncio.sleep(0, result="done")
    assert result == "done", f"{result=}"
```

Fixtures can't be `async def` yet; a test that uses one is reported as an
error.

## Tests run in parallel

By default ok runs tests in several processes at once, in no fixed order. So
a test shouldn't depend on another test having run first, and tests shouldn't
write to the same file; use [`tmp_path`](built-in-fixtures.md#tmp_path)
instead.

When tests have to share something only one can use at a time, like a
database, name it as a [shared resource](shared-resources.md). To run
everything in one process, in file order, use `ok -n 0`.
