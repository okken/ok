"""@ok.parametrize on fixtures: every test using the fixture runs once per value."""

import textwrap

import ok
from ok.fixtures import fixtures_in

from helpers import run_ok, write

MODES = ["-n0", "-n2"]


@ok.parametrize("mode", MODES)
def test_fixture_values_multiply_tests(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("dialect", ["sqlite", "postgres"])
        def db(dialect):
            return {"dialect": dialect}

        @ok.fixture
        def conn(db):
            return db["dialect"] + "-conn"

        def test_direct(db):
            assert db["dialect"] in ("sqlite", "postgres")

        def test_through_another_fixture(conn):
            assert conn.endswith("-conn")

        @ok.parametrize("n", [1, 2])
        def test_with_own_params(db, n):
            assert n in (1, 2)

        def test_plain():
            pass
    """})
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out
    for nodeid in [
        "test_direct[sqlite]", "test_direct[postgres]",
        "test_through_another_fixture[sqlite]", "test_through_another_fixture[postgres]",
        "test_with_own_params[sqlite-1]", "test_with_own_params[sqlite-2]",
        "test_with_own_params[postgres-1]", "test_with_own_params[postgres-2]",
        "test_plain PASSED",
    ]:
        assert f"test_a.py::{nodeid}" in out, nodeid
    assert "9 passed" in out


def test_decorator_order_and_ids(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.parametrize("size", [1, 10], ids=["small", "big"])
        @ok.fixture
        def payload(size):
            return "x" * size

        @ok.fixture
        @ok.parametrize("a, b", [(1, 2), ok.param(3, 4, id="three")])
        def pair(a, b):
            return a + b

        def test_both(payload, pair):
            assert payload and pair
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    for case in ["small-1-2", "small-three", "big-1-2", "big-three"]:
        assert f"test_a.py::test_both[{case}] PASSED" in out, case


@ok.parametrize("mode", MODES)
def test_module_and_session_fixtures_set_up_once_per_value(tmp_path, mode):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.fixture(scope="session")
            @ok.parametrize("color", ["red", "blue"])
            def palette(color, tmp_path_factory=None):
                yield color
        """,
        "test_a.py": """
            import ok

            log = []

            @ok.fixture(scope="module")
            @ok.parametrize("dialect", ["sqlite", "postgres"])
            def db(dialect):
                log.append(("setup", dialect))
                yield dialect
                log.append(("teardown", dialect))

            @ok.fixture(scope="module")
            def schema(db):
                log.append(("schema", db))
                return db + "-schema"

            @ok.parametrize("n", [1, 2, 3])
            def test_uses(schema, n):
                assert schema in ("sqlite-schema", "postgres-schema")

            def test_zz_counts():
                setups = [e for e in log if e[0] != "teardown"]
                assert setups == [
                    ("setup", "sqlite"), ("schema", "sqlite"),
                    ("setup", "postgres"), ("schema", "postgres"),
                ], log
        """,
        "test_b.py": """
            seen = []

            def test_p1(palette):
                seen.append(palette)

            def test_p2(palette):
                seen.append(palette)
        """,
    })
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out
    assert "test_a.py::test_uses[postgres-3] PASSED" in out
    assert "test_b.py::test_p2[blue] PASSED" in out
    assert "11 passed" in out


def test_session_fixture_instance_per_value(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        made = []

        @ok.fixture(scope="session")
        @ok.parametrize("n", [1, 2])
        def thing(n):
            made.append(n)
            return object()

        def test_a(thing):
            pass

        def test_b(thing):
            pass

        def test_zz():
            assert made == [1, 2], made
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out
    assert "5 passed" in out


def test_teardown_runs_for_each_value(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        log = []

        @ok.fixture
        @ok.parametrize("v", ["a", "b"])
        def res(v):
            log.append("up " + v)
            yield v
            log.append("down " + v)

        def test_res(res):
            pass

        def test_zz():
            assert log == ["up a", "down a", "up b", "down b"], log
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out


def test_test_param_with_same_name_narrows_fixture(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        made = []

        @ok.fixture(scope="module")
        @ok.parametrize("dialect", ["sqlite", "postgres"])
        def db(dialect):
            made.append(dialect)
            return dialect

        @ok.parametrize("dialect", ["sqlite"])
        def test_only_sqlite(db, dialect):
            assert db == "sqlite"

        def test_all(db):
            pass

        def test_zz():
            assert made == ["sqlite", "postgres"], made
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_a.py::test_only_sqlite[sqlite] PASSED" in out
    assert "test_only_sqlite[postgres]" not in out
    assert "test_a.py::test_all[postgres] PASSED" in out


def test_test_param_named_like_fixture_replaces_it(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("dialect", ["sqlite", "postgres"])
        def db(dialect):
            raise AssertionError("not used")

        @ok.parametrize("db", ["fake"])
        def test_fake(db):
            assert db == "fake"
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_a.py::test_fake[fake] PASSED" in out
    assert "1 passed" in out


def test_module_fixture_using_test_param_gets_instance_per_value(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture(scope="module")
        def doubled(n):
            return n * 2

        @ok.parametrize("n", [1, 2])
        def test_doubled(n, doubled):
            assert doubled == n * 2
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out
    assert "2 passed" in out


def test_per_case_xfail_on_fixture_param(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, ok.param(2, id="two", xfail="two is broken, issue 3")])
        def num(x):
            return x

        def test_num(num):
            assert num == 1

        @ok.parametrize("y", [ok.param(0, xfail="zero")])
        def test_two_marks(num, y):
            assert False
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1, out
    assert "test_a.py::test_num[1] PASSED" in out
    assert "test_a.py::test_num[two] XFAIL (two is broken, issue 3)" in out
    assert "test_a.py::test_two_marks[1-0] XFAIL (zero)" in out
    assert "test_a.py::test_two_marks[two-0] ERROR" in out
    assert "more than one ok.param" in out


def test_param_not_an_argument_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("dialect", ["sqlite"])
        def db():
            return 1

        def test_db(db):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "parametrized on 'dialect', which it doesn't take as an argument" in out


def test_partly_replaced_layer_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("host, port", [("a", 1), ("b", 2)])
        def server(host, port):
            return host, port

        @ok.parametrize("port", [9])
        def test_server(server, port):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "give all of those names in the test, or none" in out


@ok.parametrize("mode", MODES)
def test_parametrized_resource_fixture(tmp_path, mode):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.fixture(scope="session", resource="instrument")
            @ok.parametrize("channel", [1, 2])
            def scope_channel(channel):
                return channel
        """,
        "test_a.py": """
            import os

            def test_a(scope_channel):
                assert scope_channel in (1, 2)

            def test_b(scope_channel):
                assert scope_channel in (1, 2)

            def test_free():
                pass
        """,
    })
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out
    assert "test_a.py::test_b[2] PASSED" in out
    assert "5 passed" in out


@ok.parametrize("mode", MODES)
def test_read_each_fixtures_value_with_double_underscore(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, 2])
        def foo(x):
            return {"foo": x}

        @ok.fixture
        @ok.parametrize("x", [10, 20])
        def bar(x):
            return {"bar": x}

        @ok.fixture
        def uses_bar(bar):
            return bar

        def test_both(foo, bar, foo__x, bar__x):
            assert foo == {"foo": foo__x}
            assert bar == {"bar": bar__x}

        def test_through_another_fixture(uses_bar, bar__x):
            assert uses_bar == {"bar": bar__x}
    """})
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out
    for case in ["test_both[1-10]", "test_both[2-20]", "test_through_another_fixture[20]"]:
        assert f"test_a.py::{case} PASSED" in out, case
    assert "6 passed" in out


def test_double_underscore_value_follows_a_narrowing_test_param(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, 2, 3])
        def foo(x):
            return x

        @ok.parametrize("x", [2])
        def test_narrowed(foo, foo__x):
            assert foo == foo__x == 2
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "1 passed" in out


def test_a_scoped_fixture_can_read_another_fixtures_value(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("dialect", ["sqlite", "postgres"])
        def db(dialect):
            return dialect

        @ok.fixture(scope="module")
        def label(db__dialect):
            return "label-" + db__dialect

        def test_label(db, label):
            assert label == "label-" + db
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "2 passed" in out


def test_double_underscore_names_are_read_only(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, 2])
        def foo(x):
            return x

        @ok.parametrize("foo__x", [1])
        def test_pick(foo):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "'foo__x' is read-only" in out
    assert "@ok.parametrize('x', [...])" in out


def test_double_underscore_mistakes_are_clear(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, 2])
        def foo(x):
            return x

        @ok.fixture
        def plain():
            return 1

        def test_wrong_param(foo__y):
            pass

        def test_not_parametrized(plain__x):
            pass

        def test_unknown_fixture(nope__x):
            pass

        @ok.parametrize("foo", ["fake"])
        def test_replaced(foo, foo__x):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "'foo__y': fixture 'foo' has no parametrized argument 'y' (it has 'x')" in out
    assert "'plain__x': fixture 'plain' isn't parametrized" in out
    assert "fixture 'nope__x' not found" in out
    assert "'foo__x' reads a param of fixture 'foo', but the test replaces 'foo'" in out
    assert out.count("_____ ERROR") == 4, out


def test_a_real_fixture_with_a_double_underscore_name_wins(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, 2])
        def foo(x):
            return x

        @ok.fixture
        def foo__x():
            return "mine"

        def test_it(foo__x):
            assert foo__x == "mine"
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_a.py::test_it PASSED" in out


@ok.parametrize("mode", MODES)
def test_double_underscore_needs_the_test_to_use_the_fixture(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("x", [1, 2])
        def foo(x):
            return x

        @ok.fixture
        def uses_foo(foo):
            return foo

        @ok.fixture
        def reads_foo(foo__x):
            return foo__x

        def test_value_only(foo__x):
            pass

        def test_through_a_reader(reads_foo):
            pass

        def test_reader_and_foo(reads_foo, uses_foo):
            assert reads_foo == uses_foo
    """})
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 1, out
    assert "test_a.py::test_value_only ERROR" in out
    assert "test_a.py::test_through_a_reader ERROR" in out
    assert "'foo__x' reads the value fixture 'foo' got, but this test doesn't use 'foo'" in out
    assert "test_a.py::test_reader_and_foo[1] PASSED" in out
    assert "test_a.py::test_reader_and_foo[2] PASSED" in out


@ok.parametrize("body, message", [
    ("""
        @ok.fixture
        def db():
            return 1

        @ok.fixture
        def schema(db__dialect):
            return db__dialect

        def test_a(schema):
            pass
     """, "fixture 'db' isn't parametrized, so there is no 'dialect' to read"),
    ("""
        @ok.fixture
        @ok.parametrize("dialect", ["sqlite"])
        def db(dialect):
            return dialect

        @ok.fixture
        def schema(db__dialect):
            return db__dialect

        @ok.parametrize("db", [1])
        def test_a(db, schema):
            pass
     """, "'db__dialect' reads a param of fixture 'db', but the test replaces 'db'"),
])
def test_a_fixture_reading_a_param_that_is_not_there(tmp_path, body, message):
    write(tmp_path, {"test_a.py": "import ok\n" + textwrap.dedent(body)})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert message in out, out


def test_scoped_fixture_with_unhashable_params(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        built = []

        @ok.fixture(scope="module")
        @ok.parametrize("config", [{"a": 1}, {"a": 2}])
        def server(config):
            built.append(config["a"])
            return config["a"]

        def test_one(server):
            assert server in (1, 2)

        def test_two(server):
            assert sorted(built) == [1, 2]  # one instance for each value, shared
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out
    assert "4 passed" in out, out


def test_two_fixtures_sharing_one_get_the_same_instance(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture(scope="module")
        @ok.parametrize("n", [1, 2])
        def base(n):
            return [n]

        @ok.fixture(scope="module")
        def left(base): return base

        @ok.fixture(scope="module")
        def right(base): return base

        @ok.fixture(scope="module")
        def both(left, right): return left, right

        def test_same(both):
            assert both[0] is both[1]
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out
    assert "2 passed" in out


def test_a_wrapped_generator_fixture(tmp_path):
    # A decorator that keeps the generator function's signature: read through inspect.
    write(tmp_path, {"test_a.py": """
        import functools
        import ok

        log = []

        def logged(func):
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                log.append("start")
                yield from func(*args, **kwargs)
                log.append("stop")
            return wrapper

        @ok.fixture
        @logged
        def value():
            yield 5

        def test_value(value):
            assert value == 5 and log == ["start"]

        def test_torn_down():
            assert log == ["start", "stop"]
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out


def test_reprs_say_what_they_are():
    assert repr(ok.param(1, "a")) == "param(1, 'a')"

    @ok.fixture(scope="module")
    def db():
        return 1

    fixture = fixtures_in({"db": db}, "conftest.py")["db"]
    assert repr(fixture) == "<fixture db scope=module from conftest.py>"
