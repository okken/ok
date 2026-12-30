# Built-in fixtures

These are always available. Use the name as an argument, with no import and
nothing to define.

| fixture | what it gives you |
|---|---|
| [`tmp_path`](#tmp_path) | an empty directory for this test |
| [`check`](#check) | soft checks, which record a failure and let the test go on |

If you define a fixture with the same name, yours is used instead.

## tmp_path

A new, empty directory for each test, as a
[`pathlib.Path`](https://docs.python.org/3/library/pathlib.html). Use it for
any test that writes files:

```python
def test_save(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("hello")
    text = path.read_text()
    assert text == "hello", f"{text=}"
```

* Every test gets its own directory, so tests running in parallel can't get
  in each other's way.
* A test and the fixtures it uses share one directory.
* ok deletes the directories at the end of the run, including those of failed
  tests. To look at a file from a failing test, print what you need from it.
* `tmp_path` has `function` scope, so `module` and `session` fixtures can't
  use it. In those, use Python's `tempfile`:

```python
import tempfile
from pathlib import Path

import ok


@ok.fixture(scope="session")
def data_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)
```

## check

A failed `assert` stops the test. Inside `with check:`, the failure is
recorded and the test keeps going, so one run shows everything that's wrong:

```python
def test_user(check):
    user = {"name": "Ada", "role": "admin"}
    with check:
        assert user["name"] == "Ada", f"{user['name']=}"
    with check:
        assert user["role"] == "admin", f"{user['role']=}"
```

It's the same object as `from ok import check`, so use whichever you like.
[Soft checks](asserts.md#soft-checks) has the details.

## Coming from pytest?

pytest has more built-in fixtures, such as `monkeypatch`, `capsys` and
`caplog`. ok doesn't have its own versions of those. They do work in an
existing pytest suite run with [`ok --pytest-compat`](pytest-compat.md).

Python's `unittest.mock.patch` works in ok tests, and covers many uses of
`monkeypatch`. For printed output, `contextlib.redirect_stdout` does much of
what `capsys` does.
