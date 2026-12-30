"""Mistakes a user can make, and what ok says about them."""

import ok

from helpers import run_ok, write


# -- bad arguments to the API, caught when the decorator is made --


def test_fixture_with_an_unknown_scope():
    with ok.raises(ValueError, match="unknown fixture scope 'class'"):
        ok.fixture(scope="class")


def test_resource_with_no_names():
    with ok.raises(ValueError, match="needs at least one name"):
        ok.resource()


def test_only_if_with_an_empty_reason():
    with ok.raises(ValueError, match="non-empty string"):
        ok.only_if(lambda: True, reason="  ")


def test_only_if_with_something_not_callable():
    with ok.raises(TypeError, match="only_if takes a function"):
        ok.only_if(True)


# -- mistakes found while running --


def test_a_path_that_does_not_exist(tmp_path):
    code, out = run_ok(tmp_path, "no_such_dir")
    assert code == 4
    assert "ok: no such file or directory: no_such_dir" in out


def test_fixture_loop(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def a(b):
            return 1

        @ok.fixture
        def b(a):
            return 2

        def test_loop(a):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "fixture loop: a -> b -> a" in out


def test_generator_fixture_that_never_yields(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def empty():
            return
            yield

        def test_it(empty):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "fixture 'empty' did not yield a value" in out


def test_startup_file_that_fails_to_import(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok
            import no_such_module_anywhere

            @ok.startup
            def thing():
                return 1
        """,
        "test_a.py": """
            def test_it(thing):
                pass
        """,
    })
    code, out = run_ok(tmp_path, "-n0")
    assert code != 0
    assert "[startup] couldn't import conftest.py" in out
    assert "no_such_module_anywhere" in out


def test_two_startup_functions_with_one_name(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def thing():
                return 1
        """,
        "sub/conftest.py": """
            import ok

            @ok.startup
            def thing():
                return 2
        """,
        "sub/test_a.py": """
            def test_it(thing):
                pass
        """,
    })
    # Startup functions in sub/conftest.py load when sub is run.
    code, out = run_ok(tmp_path, "-n0", "sub")
    assert code != 0
    assert "two startup functions are named 'thing'" in out


def test_a_test_name_rebound_to_something_else(tmp_path):
    # Discovery reads the source, so these names look like tests until the
    # module is imported. Then they're errors, in a run and in a listing.
    write(tmp_path, {"test_a.py": """
        def test_x():
            pass

        test_x = 3

        def returns_none(f):
            return None

        @returns_none
        def test_y():
            pass

        def test_fine():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "TypeError: test_x is not a function" in out
    assert "TypeError: test_y is not a function" in out
    assert "2 errors, 1 passed" in out
    code, out = run_ok(tmp_path, "--collect-only")
    assert code != 0
    assert "TypeError: test_x is not a function" in out
    assert "TypeError: test_y is not a function" in out


# -- command line mistakes --


def test_workers_must_be_a_number(tmp_path):
    code, out = run_ok(tmp_path, "-n", "lots")
    assert code == 4
    assert "ok: -n expects a number or 'auto', got 'lots'" in out


def test_test_ids_need_a_file(tmp_path):
    write(tmp_path, {"tests/test_a.py": "def test_x():\n    pass\n"})
    code, out = run_ok(tmp_path, "tests::test_x")
    assert code == 4
    assert "ok: tests is not a file, so it can't have test ids" in out


# -- fixtures and startup functions that yield twice --


def test_fixture_that_yields_twice(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def twice():
            yield 1
            yield 2

        def test_it(twice):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "fixture 'twice' yielded more than once" in out


def test_startup_function_that_yields_twice(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def server():
                yield "up"
                yield "again"
        """,
        "test_a.py": "def test_it(server):\n    assert server == 'up'\n",
    })
    code, out = run_ok(tmp_path, "-n0")
    assert code != 0
    assert "[startup 'server' teardown] it yielded more than once" in out


def test_fixture_that_skips_skips_the_test(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def gpu():
            ok.skip("no GPU here")

        def test_it(gpu):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_it SKIPPED" in out
    assert "1 skipped" in out


# -- errors found while listing --


STARTUP_FAILS = {
    "conftest.py": """
        import ok

        @ok.startup
        def server():
            raise RuntimeError("can't reach the server")
    """,
    "test_a.py": "def test_it(server):\n    pass\n",
}


def test_listing_reports_a_failed_startup(tmp_path):
    write(tmp_path, STARTUP_FAILS)
    code, out = run_ok(tmp_path, "--collect-only")
    assert code != 0
    assert "ERROR" in out
    assert "can't reach the server" in out


def test_json_reports_a_failed_startup(tmp_path):
    import json

    write(tmp_path, STARTUP_FAILS)
    code, out = run_ok(tmp_path, "--json")
    assert code != 0
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    errors = [e for e in events if e.get("event") == "error"]
    assert errors, out
    assert errors[0]["id"] is None
    assert "can't reach the server" in errors[0]["details"]


def test_listing_reports_a_badly_parametrized_fixture(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        @ok.parametrize("dialect", ["sqlite", "postgres"])
        def db():
            return 1

        def test_it(db):
            pass
    """})
    code, out = run_ok(tmp_path, "--collect-only")
    assert code != 0
    assert "fixture 'db'" in out
    assert "parametrized on 'dialect', which it doesn't take as an argument" in out


def test_listing_reports_two_xfails_on_one_case(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.parametrize("a", [ok.param(1, xfail="first")])
        @ok.parametrize("b", [ok.param(2, xfail="second")])
        def test_it(a, b):
            pass
    """})
    for args in (["--collect-only"], ["-n0"]):
        code, out = run_ok(tmp_path, *args)
        assert code != 0, out
        assert "gets an xfail mark from more than one ok.param" in out


def test_deselected_lambda_shows_its_source(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.only_if(lambda n: n in (2, 3), )
        @ok.parametrize("n", [1, 2])
        def test_it(n):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "false: lambda n: n in (2, 3)" in out


@ok.parametrize("args", [["-n0"], ["-n2"], ["--collect-only"]], ids=["n0", "n2", "listing"])
@ok.parametrize("body", ["return 1", "yield 1"], ids=["return", "yield"])
def test_async_fixture_is_an_error(tmp_path, body, args):
    write(tmp_path, {"test_a.py": f"""
        import ok

        @ok.fixture
        async def conn():
            {body}

        @ok.fixture
        def user(conn):
            return conn

        def test_through_another_fixture(user):
            pass

        def test_other():
            pass
    """})
    code, out = run_ok(tmp_path, *args)
    assert code == 1, out
    assert "[setup] fixture 'conn' (" in out, out
    assert "is async, which ok doesn't support yet" in out, out
    assert "never awaited" not in out, out
    counted = "1 test collected, 1 error" if "--collect-only" in args else "1 error, 1 passed"
    assert counted in out, out


def test_async_fixture_behind_a_signature_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": """
        import inspect
        import ok

        async def conn():
            return 1

        conn.__signature__ = inspect.Signature()
        conn = ok.fixture(conn)

        def test_it(conn):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "is async, which ok doesn't support yet" in out, out
