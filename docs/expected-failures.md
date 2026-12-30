# Expected failures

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
