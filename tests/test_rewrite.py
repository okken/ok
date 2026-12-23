import os

import ok

from helpers import run_ok, write

from ok import rewrite

MODES = ["-n0", "-n2"]


def _message(source, name="test_it"):
    """Run one function from rewritten source and return its AssertionError text."""
    namespace = {"__name__": "probe"}
    exec(rewrite.rewrite_source(source.encode(), "test_probe.py"), namespace)
    try:
        namespace[name]()
    except AssertionError as e:
        return str(e)
    return None


def test_compare_with_message_matches_pytest():
    source = "def test_it():\n    v = 4\n    assert v > 5, 'Must be greater than 5'\n"
    assert _message(source) == "Must be greater than 5\nassert 4 > 5"


def test_calls_and_attributes_get_where_lines():
    source = (
        "def f(a):\n    return a * 2\n"
        "class O:\n    x = 1\n"
        "def test_it():\n    o = O()\n    assert f(o.x) == 3\n"
    )
    msg = _message(source)
    assert msg.startswith("assert 2 == 3\n +  where 2 = f(1)\n +    where 1 = <")
    assert msg.endswith(">.x")


def test_each_value_is_evaluated_once():
    source = "def test_it():\n    s = [1, 2, 3]\n    assert s.pop() == 2\n    \n"
    msg = _message(source)
    assert msg.startswith("assert 3 == 2")
    # pop ran once: the list in the explanation still holds 1 and 2
    assert "= [1, 2].pop" in msg


def test_and_or_short_circuit():
    source = (
        "calls = []\n"
        "def f(x):\n    calls.append(x)\n    return x\n"
        "def test_and():\n    assert f(0) and f(1)\n"
        "def test_or():\n    assert f(1) or f(2)\n"
    )
    namespace = {"__name__": "probe"}
    exec(rewrite.rewrite_source(source.encode(), "test_probe.py"), namespace)
    try:
        namespace["test_and"]()
        raise RuntimeError("test_and should fail")
    except AssertionError as e:
        assert str(e) == "assert (0)\n +  where 0 = f(0)"
    namespace["test_or"]()
    assert namespace["calls"] == [0, 1]


def test_chain_explains_the_false_link():
    source = "def test_it():\n    a, b, c = 1, 3, 2\n    assert a < b < c\n"
    assert _message(source) == "assert 3 < 2"


def test_container_diffs():
    source = "def test_it():\n    assert [1, 2] == [1, 3]\n"
    assert _message(source) == "assert [1, 2] == [1, 3]\n  \n  At index 1 diff: 2 != 3\n  Use -v to get more diff"


def test_dont_rewrite_marker():
    source = '"""OK_DONT_REWRITE"""\ndef test_it():\n    x = 1\n    assert x == 2\n'
    assert _message(source) == ""


@ok.parametrize("mode", MODES)
def test_failures_are_explained_in_runs(tmp_path, mode):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.fixture
            def checked():
                value = 7
                assert value == 8
        """,
        "helper.py": """
            def plain():
                x = 1
                assert x == 2
        """,
        "test_a.py": """
            from helper import plain

            def double(n):
                return n * 2

            def test_call():
                assert double(2) == 5

            def test_conftest(checked):
                pass

            def test_helper_left_alone():
                plain()
        """,
    })
    code, out = run_ok(tmp_path, mode, "--assert=rewrite")
    assert code == 1
    assert "AssertionError: assert 4 == 5" in out
    assert "+  where 4 = double(2)" in out
    assert "AssertionError: assert 7 == 8" in out  # conftest.py is rewritten
    assert "AssertionError\n" in out  # helper.py is not
    assert "@ok_" not in out  # hidden locals don't show up in "locals:"


def test_off_by_default_and_plain_turns_it_off(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a():\n    x = 3\n    assert x == 4\n"})
    for args in ((), ("--assert=plain",)):
        code, out = run_ok(tmp_path, "-n0", *args)
        assert code == 1
        assert "assert 3 == 4" not in out
        assert "x = 3" in out
    assert not (tmp_path / "__pycache__" / f"test_a.{rewrite.CACHE_TAG}.pyc").exists()


def test_rewritten_code_is_cached_and_refreshed(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a():\n    x = 3\n    assert x == 4\n"})
    run_ok(tmp_path, "-n0", "--assert=rewrite")
    cache = tmp_path / "__pycache__" / f"test_a.{rewrite.CACHE_TAG}.pyc"
    assert cache.exists()
    first = cache.stat().st_mtime_ns
    code, out = run_ok(tmp_path, "-n0", "--assert=rewrite")
    assert "assert 3 == 4" in out
    assert cache.stat().st_mtime_ns == first  # read, not written again
    # an edit (new size) is picked up
    write(tmp_path, {"test_a.py": "def test_a():\n    x = 3\n    assert x == 40\n"})
    code, out = run_ok(tmp_path, "-n0", "--assert=rewrite")
    assert "assert 3 == 40" in out


def test_check_blocks_show_the_explanation(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_a():
            items = [1, 2]
            with check:
                assert len(items) == 3
    """})
    code, out = run_ok(tmp_path, "-n0", "--assert=rewrite")
    assert code == 1
    assert "assert 2 == 3" in out
    assert "where 2 = len([1, 2])" in out


def test_pytest_compat_rewrites_by_default(tmp_path):
    try:
        import pytest  # noqa: F401
    except ImportError:
        ok.skip("pytest is not installed")
    write(tmp_path, {
        "tests/__init__.py": "",
        "tests/test_a.py": "def test_a():\n    x = [1]\n    assert len(x) == 2\n",
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "tests")
    assert code == 1
    assert "assert 1 == 2" in out
    assert os.path.exists(tmp_path / "tests" / "__pycache__" / f"test_a.{rewrite.CACHE_TAG}.pyc")
    # --assert=plain turns it off in compat mode too
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "--assert=plain", "tests")
    assert code == 1
    assert "assert 1 == 2" not in out


def test_shadowed_builtins_and_module_level_asserts():
    source = (
        "locals = globals = None\n"
        "LIMIT = 3\n"
        "assert LIMIT == 3\n"
        "class C:\n    size = 2\n    assert size == 2\n"
        "def test_it():\n    n = 5\n    assert n < LIMIT\n"
    )
    assert _message(source) == "assert 5 < 3"


def test_or_explains_only_operands_that_ran():
    source = "def test_it():\n    a, b = 0, []\n    assert a or b or len(b)\n"
    assert _message(source) == "assert (0 or [] or 0)\n +  where 0 = len([])"
