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
