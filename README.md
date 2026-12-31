# ok

[![coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/okken/ok/badges/coverage.json)](https://github.com/okken/ok/actions/workflows/tests.yml?query=branch%3Amain)

`ok` is a small, fast test runner for Python.

* **Tests start right away.** ok runs the first tests while it's still
  looking for the rest.
* **Parallel by default.** Worker processes are built in.
* **Small.** No dependencies, and nothing to configure.

If you know pytest, most of it will look familiar: plain `assert`, fixtures,
`conftest.py`, `parametrize`, `-k`, `-x`, `-v`, `-s`. But it is not pytest,
and it does some things [differently](https://github.com/okken/ok/blob/main/docs/ok-vs-pytest.md).

## Pre-Alpha State

I'm still playing with the interface and stuff might change.
However, if you are trying it out and I change something, and it annoys you, please (politely) let me know, and I'll reconsider.

## Install

ok needs Python 3.11 or newer.

```
pip install ok
```

## A quick look

Put this in `tests/test_numbers.py`:

```python
import ok


@ok.fixture
def numbers():
    return [1, 2, 3]


def test_sum(numbers):
    result = sum(numbers)
    assert result == 6, f"sum({numbers}) gave {result}"


@ok.parametrize("n", [1, 2, 3])
def test_positive(n):
    assert n > 0, f"{n=}"
```

and run it:

```
$ ok
ok: running tests in tests (8 workers)
....

4 passed in 0.03s (first result after 12ms)
```

[Getting started](https://github.com/okken/ok/blob/main/docs/getting-started.md) goes
through this step by step, including what a failure looks like.

## Documentation

The documentation is at [okken.github.io/ok](https://okken.github.io/ok/). The same
pages on GitHub:

* [Getting started](https://github.com/okken/ok/blob/main/docs/getting-started.md)
* [Writing tests](https://github.com/okken/ok/blob/main/docs/writing-tests.md),
  [fixtures](https://github.com/okken/ok/blob/main/docs/fixtures.md) and
  [built-in fixtures](https://github.com/okken/ok/blob/main/docs/built-in-fixtures.md)
* [Command line options](https://github.com/okken/ok/blob/main/docs/command-line.md)
* [Using ok with coding agents](https://github.com/okken/ok/blob/main/docs/coding-agents.md):
  lines for your `AGENTS.md`
* [ok compared to pytest](https://github.com/okken/ok/blob/main/docs/ok-vs-pytest.md), and
  [running an existing pytest suite with ok](https://github.com/okken/ok/blob/main/docs/pytest-compat.md)
* [Everything else](https://github.com/okken/ok/blob/main/docs/index.md): soft checks,
  expected failures, shared resources, performance, how ok works

To work on ok itself, see [CONTRIBUTING.md](https://github.com/okken/ok/blob/main/CONTRIBUTING.md).
