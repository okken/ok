# Fixtures

A fixture is a function that prepares something a test needs: data, a
connection, a temporary file. Mark it with `@ok.fixture`, and use its name as
an argument in any test that needs it:

```python
import ok


@ok.fixture
def numbers():
    return [1, 2, 3]


def test_sum(numbers):
    result = sum(numbers)
    assert result == 6, f"sum({numbers}) gave {result}"
```

ok calls `numbers()` before the test and passes in what it returned.

ok has a couple of [built-in fixtures](built-in-fixtures.md) too.

## Cleaning up

To clean up after a test, `yield` the value instead of returning it. The code
after the `yield` runs when the test is done, whether it passed or failed:

```python
import sqlite3


@ok.fixture
def db():
    conn = sqlite3.connect(":memory:")
    yield conn
    conn.close()
```

## Fixtures that use fixtures

A fixture asks for another fixture the same way a test does:

```python
@ok.fixture
def users(db):
    db.execute("create table users (name text)")
    db.execute("insert into users values ('Ada')")
    return db


def test_user_count(users):
    count = users.execute("select count(*) from users").fetchone()[0]
    assert count == 1, f"{count=}"
```

Within one test, everything that asks for `db` gets the same `db`.

## Sharing fixtures: conftest.py

A fixture in a test file is only for that file. To share one between files,
put it in a file named `conftest.py`. Tests in that directory, and in the
directories below it, can use it without importing anything:

```
tests/
    conftest.py          # fixtures for every test
    test_cart.py
    api/
        conftest.py      # fixtures for the tests in api/
        test_login.py
```

If two fixtures have the same name, the one closest to the test wins. The
test file itself is closest, then its directory's `conftest.py`, and so on up
to the directory you run ok in. A fixture can't use the one it replaces.

## Scopes

By default, a fixture runs again for every test that uses it. When setup is
slow, `scope=` lets tests share one instance:

```python
@ok.fixture(scope="module")
def big_table():
    return {n: n * n for n in range(100_000)}
```

| scope | set up once per |
|---|---|
| `"function"` (the default) | test |
| `"module"` | test file |
| `"session"` | worker process |

* ok runs tests in several worker processes, and each worker sets up its own
  `session` fixtures. To set one up once for the whole run, name a
  [shared resource](shared-resources.md) on it.
* A test file that uses a `module` fixture (defined in the file or a
  `conftest.py` above it) runs on one worker, so the fixture runs once.
  Files without one are still split across workers.
* `module` fixtures are cleaned up when the worker ends, for now, not when
  the file is done.
* A fixture can't use one with a narrower scope. A `session` fixture can't
  ask for a `function` one, such as `tmp_path`.

## Using a test's parametrized values

A fixture can take a value from the [parametrized](writing-tests.md#one-test-many-values)
test that uses it, by name:

```python
@ok.fixture
def doubled(n):
    return n * 2


@ok.parametrize("n", [1, 2, 3])
def test_double(n, doubled):
    assert doubled == n + n, f"{n=} {doubled=}"
```

## Parametrized fixtures

`@ok.parametrize` works on a fixture the same way it works on a test. The
fixture gets the value as an argument, and every test that uses the fixture,
directly or through another fixture, runs once per value:

```python
@ok.fixture(scope="module")
@ok.parametrize("dialect", ["sqlite", "postgres"])
def db(dialect):
    conn = connect(dialect)
    yield conn
    conn.close()


@ok.parametrize("rows", [1, 100])
def test_save(db, rows):
    ...
```

That runs `test_save[sqlite-1]`, `test_save[sqlite-100]`,
`test_save[postgres-1]` and `test_save[postgres-100]`. There is no
`params=` or `request.param`.

* The decorators can go in either order. `ids=`, `ok.param(..., id=)` and
  `ok.param(..., xfail=)` work as they do on tests.
* Params from the test and from its fixtures combine as a cross product.
  Fixture values come first in the case id and change slowest, so the cases
  for one value run together.
* A `module` or `session` fixture is set up once per value, not once per
  test, and so is a scoped fixture that depends on it. As with other module
  fixtures, each instance is torn down when the worker ends.
* A fixture's params belong to that fixture. Two fixtures can use the same
  name with different values; the test gets every combination. To make
  them agree, see below.
* A test that parametrizes the same name itself picks the values:
  `@ok.parametrize("dialect", ["sqlite"])` on a test runs it with only the
  sqlite `db`. A test param named like the fixture itself (`"db"`) replaces
  the fixture, as before.

A test (or another fixture) can read the value a fixture got by asking for
`<fixture>__<param>`. When `foo` and `bar` are both parametrized on `x`:

```python
def test_both(foo, bar, foo__x, bar__x):
    ...
```

* `foo__x` is read-only. To choose the values, parametrize `x` on the test;
  `@ok.parametrize("foo__x", ...)` is an error that says so.
* The test has to use `foo`, as an argument or through another fixture.
  Asking for `foo__x` without `foo` is an error.
* A misspelled `foo__y` stops with an error that lists `foo`'s params. A
  real fixture named `foo__x` wins over the lookup.

To have several fixtures share one value, parametrize a small fixture that
holds just the value, and have the others take it as an argument. A test
gets one instance of each fixture, so they always match:

```python
@ok.fixture
@ok.parametrize("name", ["sqlite", "postgres"])
def dialect(name):
    return name


@ok.fixture
def db(dialect):
    return connect_db(dialect)


@ok.fixture
def cache(dialect):
    return connect_cache(dialect)


def test_pair(db, cache):
    ...
```

That runs `test_pair[sqlite]` and `test_pair[postgres]`, never a sqlite
`db` with a postgres `cache`. If `db` and `cache` each parametrized
`dialect` themselves, the test would get all four pairs.

## All the options

`@ok.fixture` takes:

* `scope=`: `"function"`, `"module"` or `"session"`; see [Scopes](#scopes).
* `name=`: a name for tests to use, if it isn't the function's name.
* `resource=`: something only one test can use at a time; see
  [Shared resources](shared-resources.md).

ok has no autouse fixtures and no `request`, and fixtures can't be
`async def` yet. To drop tests that can't run in this environment, put
[`@ok.only_if`](startup-checks.md) on the fixture they use.
