# Checking the setup before tests run

Some suites need to ask something before they know which tests make sense:
which version a database server runs and which extensions it has, how many
GPUs a machine has, which options a lab instrument was bought with. Put that
code in a function marked `@ok.startup`, and give tests a condition with
`@ok.only_if`:

```python
# conftest.py
import os
from types import SimpleNamespace
import ok

DATABASE_URL = os.environ["DATABASE_URL"]


@ok.startup
def db_server():
    """Runs once, in the main process, before ok looks for tests or starts workers."""
    with connect(DATABASE_URL) as conn:      # your driver
        return SimpleNamespace(
            version=conn.server_version,     # like (16, 4)
            extensions=conn.installed_extensions(),
            index_types=conn.index_types(),  # from pg_am
        )


@ok.fixture(scope="session", resource="db")
def db():
    conn = connect(DATABASE_URL)
    yield conn
    conn.close()


def has_pgvector(db_server):                 # a named function works as a condition
    return "vector" in db_server.extensions


@ok.fixture
@ok.only_if(has_pgvector, reason="pgvector not installed")
def vectors(db):
    ...
```

```python
# test_db.py
import ok


def test_connects(db_server):                # the startup value is a fixture
    assert db_server.version >= (14,)


@ok.only_if(lambda db_server: db_server.version >= (17,), reason="needs Postgres 17+")
def test_merge_returning(db):
    ...


@ok.parametrize("index", ["btree", "gin", "hnsw"])
@ok.only_if(lambda db_server, index: index in db_server.index_types, reason="index type not available")
def test_build_index(db, index):
    ...


def test_similarity_search(vectors):         # dropped by the fixture's condition
    ...
```

Against Postgres 16 without pgvector:

```
$ ok -v
test_db.py::test_connects PASSED
test_db.py::test_merge_returning DESELECTED (needs Postgres 17+)
test_db.py::test_build_index[btree] PASSED
test_db.py::test_build_index[gin] PASSED
test_db.py::test_build_index[hnsw] DESELECTED (index type not available)
test_db.py::test_similarity_search DESELECTED (fixture vectors: pgvector not installed)

3 passed, 3 deselected in 0.05s
```

The same pattern fits hardware: count the GPUs at startup and drop the cases
that need more, or read an instrument's options and drop the tests for
options it doesn't have.

* A startup function runs once per run, not once per worker. Its return
  value, or the value it yields, becomes a fixture with the function's name
  for every test, fixture and condition. Code after `yield` runs when the
  whole run is over.
* Each worker gets a copy of the value, so it has to be plain data that
  pickles: numbers, strings, sets, dicts, a `SimpleNamespace`. Open the
  connection tests use in a fixture, like `db` above.
* Startup functions take no arguments, and live in a `conftest.py` that
  covers the whole run: the one at the root, or one above the paths you give
  ok (`ok tests` also reads `tests/conftest.py`). If one fails, no tests run.
* A condition is a function, a lambda or a named one. ok fills its arguments
  by name from startup values and from the case's own parametrize values,
  and calls it once per case before setting up any fixture. If it returns
  something false, that case is deselected.
* On a fixture, a condition covers every test that uses the fixture,
  directly or through another fixture, and it can also take the fixture's
  own parametrize values.
* Deselected tests are counted in the summary and listed with `-v`, with the
  `reason=` or the condition itself. They don't fail the run. If every test
  is deselected, ok exits with 5, as when there are no tests.
* A condition that raises, or that asks for a name that is neither a startup
  value nor a parametrize value, makes the test an error.
* Not with `--pytest-compat`, which keeps pytest's own ways of doing this.
