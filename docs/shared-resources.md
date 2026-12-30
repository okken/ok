# Shared resources

Some tests use something that only one test can use at a time: a database,
a lab instrument, an outside API with rate limits, a directory outside
`tmp_path`. Name it on the fixture that provides it:

```python
import ok


@ok.fixture(scope="session", resource="db")
def db():
    conn = connect()
    yield conn
    conn.close()


@ok.fixture
def user(db):              # uses the database through db
    return db.make_user()


def test_login(user):      # runs one at a time with every other "db" test
    ...


@ok.resource("filesystem")  # no fixture? mark the test
def test_writes_config():
    ...
```

To use the same `@ok.resource` in many files, give it a name in one place and
import it:

```python
# tests/resources.py
import ok

workdir = ok.resource("workdir")
```

```python
# tests/test_config.py
from resources import workdir


@workdir
def test_writes_config():
    ...
```

Coming from pytest-xdist? `@ok.resource("name")` does the job of
`@pytest.mark.xdist_group("name")`, with nothing like `--dist loadgroup` to
remember on the command line.

* Every test that reaches the fixture, directly or through other fixtures,
  runs on one worker, one at a time. The rest of the suite stays parallel on
  the other workers.
* A `session` fixture with a resource is set up once for the whole run, not
  once per worker, since only that worker uses it.
* `resource=` takes a name or several (`resource=("db", "cache")`).
  `@ok.resource(...)` adds names to a single test.
* All resource tests share that one worker, so tests for different resources
  (say `"db"` and `"instrument"`) also run one at a time. That keeps a test
  that uses two resources safe.
* If that worker crashes, the test it was running is reported and a new
  worker carries on with the rest of the resource tests. A `session` resource
  fixture is set up again in the new worker.
* ok finds resource tests while it reads test files, before importing them.
  It can't see a fixture that `conftest.py` imports from another module; a
  test that turns out to use one is reported as an error instead of running
  alongside other resource tests. Define the fixture with `@ok.fixture` in the
  test file or a `conftest.py`, or put `@ok.resource` on the test. A named one
  like `workdir` above is found through imports of your own files, as long as
  it is a plain `name = ok.resource(...)` at the top level of one.
* With `-n 0` everything runs one at a time anyway.
