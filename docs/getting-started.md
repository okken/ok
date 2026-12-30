# Getting started

This page takes you from installing ok to running a few tests, including one
that fails. You need Python 3.11 or newer.

## Install

In your project's virtual environment:

```
$ pip install ok
```

or, with uv:

```
$ uv pip install ok
```

Check that it worked:

```
$ ok --version
```

## Write a test

Make a `tests` directory, and put this in `tests/test_cart.py`:

```python
def total(prices):
    return sum(prices)


def test_total():
    result = total([2, 3])
    assert result == 5, f"total([2, 3]) gave {result}, expected 5"
```

A test is a function whose name starts with `test`, in a file named
`test_*.py`. It passes unless something in it raises an exception, and a
false `assert` raises one. (`total` would normally be in your own code, and
the test would import it.)

## Run it

```
$ ok
ok: running tests in tests (8 workers)
.

1 passed in 0.03s (first result after 12ms)
```

Each dot is a test that passed. With no arguments, ok runs everything in the
`tests` directory. It runs tests in parallel, so your worker count depends on
your machine.

## See a failure

Add a second test, with a mistake in it:

```python
def test_total_empty():
    result = total([])
    assert result == 1, f"total([]) gave {result}, expected 1"
```

```
$ ok
ok: running tests in tests (8 workers)
.F

_____ FAILED tests/test_cart.py::test_total_empty
[call]
  File "/home/ada/shop/tests/test_cart.py", line 12, in test_total_empty
    assert result == 1, f"total([]) gave {result}, expected 1"
AssertionError: total([]) gave 0, expected 1
locals:
    result = 0

1 failed, 1 passed in 0.03s (first result after 12ms)
```

From top to bottom, that's which test failed, the line it failed on, your
message, and the test's local variables. The message is the part you control;
[Failing asserts](asserts.md#failing-asserts) has tips for writing good ones.

Change the `1` to `0`, and both tests pass.

## Try several values

To run one test with several inputs, use `@ok.parametrize`:

```python
import ok


@ok.parametrize("prices, expected", [
    ([], 0),
    ([5], 5),
    ([2, 3], 5),
])
def test_totals(prices, expected):
    result = total(prices)
    assert result == expected, f"total({prices}) gave {result}, expected {expected}"
```

That's three tests, and each one passes or fails by itself.

## Share setup with a fixture

A fixture is a function that prepares something for tests. A test asks for it
by using its name as an argument:

```python
@ok.fixture
def prices():
    return [2, 3, 5]


def test_total_of_fixture(prices):
    result = total(prices)
    assert result == 10, f"total({prices}) gave {result}, expected 10"
```

ok also has [built-in fixtures](built-in-fixtures.md), such as `tmp_path`,
which gives a test its own empty directory.

## Run some of the tests

```
$ ok tests/test_cart.py                     # one file
$ ok tests/test_cart.py::test_total         # one test
$ ok -k total                               # tests with "total" in their name
$ ok -v                                     # show each test's name
$ ok -x                                     # stop at the first failure
```

See [Command line](command-line.md) for the rest.

## Where to go next

* [Writing tests](writing-tests.md) and [Fixtures](fixtures.md) cover the
  everyday features.
* If you know pytest, read [ok compared to pytest](ok-vs-pytest.md).
* If you have a pytest suite already, try
  [running it with ok](pytest-compat.md).
