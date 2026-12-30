# Running an existing pytest suite

`ok --pytest-compat` runs tests written for pytest, without changing them.
pytest must be installed; ok uses it as a library for `pytest.raises`,
`approx` and the like.

```
$ ok --pytest-compat              # the ini file's testpaths, else tests/, else .
$ ok --pytest-compat tests -n 4
$ ok --pytest-compat --collect-only   # list the tests and cases, with pytest's ids
```

> **Compatibility is best effort.** Many suites run unchanged, but one that
> leans on conftest hooks, plugins or elaborate fixtures may hit errors or
> get different results than under pytest. The same goes for adding
> `--collect-only`: the list may not match pytest's exactly. Compare against
> a pytest run before relying on either.

It is a "good enough" pytest mode, meant for running real projects' suites
unchanged so ok can be checked and timed against pytest.

## What it understands

* `@pytest.fixture`: scopes, params, autouse, overrides, fixtures in classes,
  and `request`
* `Test*` classes
* the parametrize, skip, skipif, xfail, usefixtures, filterwarnings and anyio
  marks
* the common built-in fixtures (`tmp_path`, `monkeypatch`, `capsys`, `caplog`,
  `recwarn`, ...), and fixtures from installed plugins
* `filterwarnings` from the ini file, and pytest's default import mode
* rewritten asserts, as in pytest; `--assert=plain` turns that off (see
  [Failing asserts](asserts.md#failing-asserts))
* `xdist_group`: tests marked with it run on one worker, one at a time (see
  [Shared resources](shared-resources.md)). All groups share that worker.

## What it doesn't

* Hooks, other than `pytest_addoption` and `pytest_make_parametrize_id`
* unittest classes and doctests
* An `xdist_group` mark set by a hook, inside `pytest.param` or on a base class
* Running a test by its id (`file::name`); give files or use `-k`

## How well it works

It's checked on five projects' suites (Flask, httpx, FastAPI, Pydantic and
Cards), at specific commits with their full test dependencies installed. Other
versions or setups may differ. [Performance](performance.md#real-projects-suites)
has the results, and [ok vs pytest on real projects' suites](real-suites.md)
the details.
