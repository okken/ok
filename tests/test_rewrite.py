import os
import sys
from unittest import mock

import ok

from helpers import run_ok, write

from ok import check, rewrite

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


# Asserts whose failure message should read exactly as pytest's does.
# test_messages_match_pytest runs each under pytest itself and compares.
SAME_AS_PYTEST = {
    "str_eq": "def test_it():\n    a = 'spam\\neggs'\n    assert a == 'spam\\nham'\n",
    "str_long_common_prefix": "def test_it():\n    a = 'x' * 60 + 'abc'\n    assert a == 'x' * 60 + 'abd'\n",
    "str_long_common_suffix": "def test_it():\n    a = 'abc' + 'y' * 60\n    assert a == 'abd' + 'y' * 60\n",
    "str_whitespace": "def test_it():\n    assert ' ' == '  '\n",
    "long_repr": "def test_it():\n    x = 'a' * 300\n    assert x == 'b'\n",
    "set_eq": "def test_it():\n    assert {1, 2} == {2, 3}\n",
    "dict_eq": "def test_it():\n    assert {'a': 1, 'b': 2, 'c': 3} == {'a': 1, 'b': 5, 'd': 4}\n",
    "dict_two_extra": "def test_it():\n    assert {'a': 1, 'b': 2} == {}\n",
    "seq_one_more_left": "def test_it():\n    assert [1, 2, 3] == [1, 2]\n",
    "seq_more_right": "def test_it():\n    assert (1,) == (1, 2, 3)\n",
    "not_in_str": "def test_it():\n    assert 'ell' not in 'hello'\n",
    "not_in_multiline": "def test_it():\n    assert 'cat' not in 'one\\nthe cat sat\\nthree'\n",
    "unary_not": "def test_it():\n    x = [1]\n    assert not x\n",
    "unary_neg": "def test_it():\n    x = 3\n    assert -x > 0\n",
    "call_star_and_keyword": "def f(*a, **k):\n    return False\ndef test_it():\n    args = (1, 2)\n    assert f(*args, 3, key='v')\n",
    "call_double_star": "def f(**k):\n    return False\ndef test_it():\n    kw = {'a': 1}\n    assert f(**kw)\n",
    "broken_repr": (
        "class B:\n    def __repr__(self):\n        raise ValueError('nope')\n"
        "    def __eq__(self, o):\n        return False\n"
        "def test_it():\n    b = B()\n    assert b == 1\n"
    ),
    "set_only_left": "def test_it():\n    assert {1, 2} == {1}\n",
    "set_only_right": "def test_it():\n    assert {1} == {1, 2}\n",
    "dict_only_right": "def test_it():\n    assert {'a': 1} == {'a': 1, 'b': 2}\n",
    "equal_text_that_says_no": (
        "class S(str):\n    def __eq__(self, o):\n        return False\n"
        "def test_it():\n    assert S('spam') == 'spam'\n"
    ),
    "message_not_a_string": "def test_it():\n    assert 1 == 2, {'why': 'x'}\n",
    "message_two_lines": "def test_it():\n    assert 1 == 2, 'line one\\nline two'\n",
    "method_call": "class O:\n    def m(self):\n        return 0\ndef test_it():\n    o = O()\n    assert o.m()\n",
    "docstring_and_future": '"""Doc."""\nfrom __future__ import annotations\ndef test_it():\n    x = 1\n    assert x == 2\n',
}

_COLLECT_MESSAGES = """
import json, os

MESSAGES = {}

def pytest_runtest_logreport(report):
    if report.when == "call" and report.failed:
        MESSAGES[report.nodeid.split(".py")[0]] = report.longrepr.reprcrash.message

def pytest_sessionfinish(session):
    with open(os.path.join(os.path.dirname(__file__), "messages.json"), "w") as f:
        json.dump(MESSAGES, f)
"""


def test_messages_match_pytest(tmp_path):
    import importlib.util
    import json
    import os
    import re
    import subprocess
    import sys

    if importlib.util.find_spec("pytest") is None:
        ok.skip("pytest is not installed")
    write(tmp_path, {"conftest.py": _COLLECT_MESSAGES})
    for name, source in SAME_AS_PYTEST.items():
        (tmp_path / f"test_{name}.py").write_text(source)
    # On CI, pytest shows fuller diffs than it does by default; ok matches the default.
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "BUILD_NUMBER")}
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120, env=env,
    )
    theirs = json.loads((tmp_path / "messages.json").read_text())

    def same_shape(text):  # addresses and module names differ between the two runs
        text = re.sub(r" at 0x[0-9a-fA-F]+>", ">", text)
        return re.sub(r"<(?:\w+\.)+(\w+) object>", r"<\1 object>", text)

    for name, source in SAME_AS_PYTEST.items():
        ours = _message(source)
        pytest_msg = theirs[f"test_{name}"].removeprefix("AssertionError: ")
        with check(name):
            assert same_shape(ours) == same_shape(pytest_msg)


# -- odd values and sources --


def test_a_module_that_only_mentions_assert():
    tree = rewrite.ast.parse("# assert nothing\nx = 1\n")
    rewrite.rewrite_tree(tree)
    assert [type(node).__name__ for node in tree.body] == ["Assign"]  # no helper import added


def test_a_module_that_starts_with_a_constant():
    assert _message("...\ndef test_it():\n    x = 1\n    assert x == 2\n") == "assert 1 == 2"


def test_a_list_that_says_it_differs_from_its_twin():
    source = "class L(list):\n    def __eq__(self, o):\n        return False\ndef test_it():\n    assert L([1]) == L([1])\n"
    assert _message(source).startswith("assert [1] == [1]")


def test_an_error_while_explaining_leaves_the_plain_message():
    source = (
        "class L(list):\n    def __eq__(self, o):\n        return False\n"
        "    def __iter__(self):\n        raise ValueError\n"
        "def test_it():\n    assert L([1]) == L([2])\n"
    )
    assert _message(source).startswith("assert [1] == [2]")


def test_a_global_whose_attributes_raise():
    # A proxy with nothing behind it, like flask.request outside a request.
    source = (
        "class Proxy:\n    def __getattr__(self, name):\n        raise RuntimeError('no request')\n"
        "    def __bool__(self):\n        return False\n    def __repr__(self):\n        return '<proxy>'\n"
        "proxy = Proxy()\ndef test_it():\n    assert proxy\n"
    )
    assert _message(source) == "assert <proxy>"


def test_a_repr_that_fails_with_an_error_that_cannot_be_shown():
    source = (
        "class E(Exception):\n    def __repr__(self):\n        raise ValueError('nope')\n"
        "class B:\n    def __repr__(self):\n        raise E\n"
        "def test_it():\n    assert B() == 1\n"
    )
    assert "<[unpresentable exception (E) raised in repr()] B object at" in _message(source)


def test_an_explanation_with_a_stray_newline():
    assert rewrite.format_explanation("assert a\nb") == "assert a\\nb"


# -- the cached code --


def _fails_as_expected(tmp_path, **env):
    code, out = run_ok(tmp_path, "-n0", "--assert", "rewrite", env=env)
    assert code == 1, out
    assert "assert 3 == 4" in out


THREE_IS_FOUR = {"test_a.py": "def test_a():\n    x = 3\n    assert x == 4\n"}


def test_a_damaged_cache_file_is_replaced(tmp_path):
    write(tmp_path, THREE_IS_FOUR)
    _fails_as_expected(tmp_path)
    (pyc,) = (tmp_path / "__pycache__").glob("test_a.*ok*.pyc")
    whole = pyc.read_bytes()
    pyc.write_bytes(whole[:20])  # right header, code cut short
    _fails_as_expected(tmp_path)
    assert len(pyc.read_bytes()) == len(whole)


def test_no_cache_file_when_python_writes_none(tmp_path):
    write(tmp_path, THREE_IS_FOUR)
    _fails_as_expected(tmp_path, PYTHONDONTWRITEBYTECODE="1")
    assert not (tmp_path / "__pycache__").exists()


def test_rewriting_works_where_the_cache_cannot_be_written(tmp_path):
    write(tmp_path, THREE_IS_FOUR)
    (tmp_path / "__pycache__").write_text("a file, so no cache can go in it")
    _fails_as_expected(tmp_path)


# -- which imports are rewritten --


def test_finder_leaves_other_modules_alone(tmp_path):
    write(tmp_path, {"mine/test_here.py": "", "other/test_there.py": "", "mine/test_folder/data.txt": ""})
    finder = rewrite.RewriteFinder(str(tmp_path / "mine"))
    mine, other = [str(tmp_path / "mine")], [str(tmp_path / "other")]
    assert isinstance(finder.find_spec("test_here", mine).loader, rewrite.RewritingLoader)
    assert finder.find_spec("json") is None  # not named like a test
    assert finder.find_spec("test_nowhere", mine) is None
    assert finder.find_spec("test_folder", mine) is None  # a directory, with no source to rewrite
    assert finder.find_spec("test_there", other) is None  # outside the root


def test_the_finder_goes_in_once(tmp_path):
    with mock.patch.object(rewrite, "_installed", None), mock.patch.object(sys, "meta_path", list(sys.meta_path)):
        before = len(sys.meta_path)
        first = rewrite.install(str(tmp_path))
        assert rewrite.install(str(tmp_path)) is first
        assert len(sys.meta_path) == before + 1


def test_a_file_not_named_like_a_test_is_left_alone(tmp_path):
    write(tmp_path, {"checks.py": "def test_a():\n    x = 3\n    assert x == 4\n"})
    code, out = run_ok(tmp_path, "-n0", "--assert", "rewrite", "checks.py")
    assert code == 1, out
    assert "assert 3 == 4" not in out
    assert "x = 3" in out  # plain assert: the locals
