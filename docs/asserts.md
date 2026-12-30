# Asserts, exceptions and soft checks

## Failing asserts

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

### Rewritten asserts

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

## Expected exceptions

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

## Soft checks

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
