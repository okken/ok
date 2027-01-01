"""Warnings for what pytest would use and ok doesn't: test classes, and pytest's decorators."""

import json
import re
from pathlib import Path

import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2", "--collect-only"]
DOCS = Path(__file__).parent.parent / "docs"

CLASSES = """
    import unittest

    def test_function(): pass

    class TestUser:
        def test_name(self): assert False
        async def test_age(self): assert False

    class Money(unittest.TestCase):
        def test_add(self): assert False

    class TestServer:
        "A helper, with no tests in it."
        def start(self): pass

    class Helper:
        def test_connection(self): pass
"""


def warnings(out):
    """(place, message) for each warning ok printed."""
    return re.findall(r"^  (\S+:\d+): (.*)$", out, re.MULTILINE)


@ok.parametrize("mode", MODES)
def test_classes_that_were_not_run(tmp_path, mode):
    write(tmp_path, {"test_a.py": CLASSES})
    code, out = run_ok(tmp_path, mode)
    assert code == 0, out
    assert warnings(out) == [
        ("test_a.py:6", "test class TestUser was not run: ok runs only top-level test functions"),
        ("test_a.py:10", "test class Money was not run: ok runs only top-level test functions"),
    ], out
    assert ", 2 warnings in" in out, out


@ok.parametrize("mode", MODES)
def test_a_file_with_only_a_class(tmp_path, mode):
    write(tmp_path, {"test_a.py": "class TestA:\n    def test_a(self): pass\n"})
    code, out = run_ok(tmp_path, mode)
    assert code == 5, out
    assert ", 1 warning in" in out, out


@ok.parametrize("mode", MODES)
@ok.parametrize("args, count", [
    ok.param(["-k", "function"], 0, id="k matches no method"),
    ok.param(["-k", "test_name"], 1, id="k matches a method"),
    ok.param(["test_a.py::test_function"], 0, id="another test by id"),
])
def test_only_classes_that_were_asked_for(tmp_path, mode, args, count):
    write(tmp_path, {"test_a.py": CLASSES})
    code, out = run_ok(tmp_path, mode, *args)
    assert len(warnings(out)) == count, out


PYTEST_STYLE = {
    "conftest.py": "import pytest\n\n@pytest.fixture\ndef shared(): return 1\n",
    "test_a.py": """
        import os
        import pytest as pt
        from os import path
        from pytest import fixture, mark as m

        @fixture
        def number(): return 1

        @m.skip(reason="later")
        def test_skipped(): pass

        @pt.mark.slow
        def test_slow(): pass
    """,
    "test_b.py": "def test_b(): pass\n",
}


@ok.parametrize("mode", MODES)
def test_pytest_decorators_do_nothing(tmp_path, mode):
    write(tmp_path, PYTEST_STYLE)
    code, out = run_ok(tmp_path, mode)
    assert code == 0, out
    assert sorted(warnings(out)) == [
        ("conftest.py:4", "@pytest.fixture on shared does nothing in ok; use @ok.fixture"),
        ("test_a.py:11", "@pytest.mark.skip on test_skipped does nothing in ok; use ok.skip() in the test"),
        ("test_a.py:14", "@pytest.mark.slow on test_slow does nothing in ok"),
        ("test_a.py:8", "@pytest.fixture on number does nothing in ok; use @ok.fixture"),
    ], out


@ok.parametrize("mode", MODES)
def test_decorators_on_tests_that_were_not_picked(tmp_path, mode):
    write(tmp_path, PYTEST_STYLE)
    _, out = run_ok(tmp_path, mode, "test_a.py::test_slow")
    assert "test_skipped" not in out, out
    assert "test_slow does nothing" in out, out


@ok.parametrize("mode", MODES)
def test_no_warnings_for_ok_tests_or_other_uses_of_pytest(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import functools
        import ok
        import pytest

        @ok.fixture
        def number(): return 1

        @functools.lru_cache
        def cached(): return 1

        @ok.parametrize("n", [1])
        def test_a(n, number):
            with pytest.raises(ValueError):
                int("x")
    """})
    _, out = run_ok(tmp_path, mode)
    assert "warning" not in out, out


@ok.parametrize("mode", MODES)
def test_pytestmark_does_nothing(tmp_path, mode):
    write(tmp_path, {
        "conftest.py": "import pytest\npytestmark = pytest.mark.slow\n",  # pytest ignores it here too
        "test_a.py": "import pytest\npytestmark = [pytest.mark.skip(reason='later'), pytest.mark.slow]\ndef test_a(): pass\n",
        "test_b.py": "from marks import slow\nOTHER = 1\npytestmark: object = slow\ndef test_b(): pass\n",
        "test_c.py": "import pytest\npytestmark = pytest.mark.slow\n",  # nothing for it to apply to
        "marks.py": "slow = lambda f: f\n",
    })
    code, out = run_ok(tmp_path, mode)
    assert code == 0, out
    assert sorted(warnings(out)) == [
        ("test_a.py:2", "pytestmark = pytest.mark.skip does nothing in ok; use ok.skip() in the test"),
        ("test_a.py:2", "pytestmark = pytest.mark.slow does nothing in ok"),
        ("test_b.py:3", "pytestmark does nothing in ok"),
    ], out


IMPORTED = {
    "shared/__init__.py": "from .db import *\n",
    "shared/db.py": """
        import pytest

        @pytest.fixture
        def db(): return 1

        port = 5432

        @pytest.fixture
        def unused(): return 1
    """,
    "shared/web.py": "import pytest\n\n@pytest.fixture\ndef client(): return 1\n",
    "shared/fine.py": "import ok\n\n@ok.fixture\ndef good(): return 1\n",
    "conftest.py": "from json import loads\nfrom shared import db, port, unused\nfrom shared.fine import good\n",
    "test_a.py": """
        import ok
        from shared.web import client as web

        nothing = 1

        @ok.fixture
        def site(web): return web

        def test_db(db): pass

        def test_site(site): pass

        def test_fine(good, tmp_path): pass

        def test_not_fixtures(nothing, nowhere, port, loads): pass
    """,
}
DB = ("shared/db.py:5", "@pytest.fixture on db does nothing in ok; use @ok.fixture")
CLIENT = ("shared/web.py:4", "@pytest.fixture on client does nothing in ok; use @ok.fixture")


@ok.parametrize("mode", MODES)
@ok.parametrize("args, expected", [
    ok.param([], [DB, CLIENT], id="all"),
    ok.param(["test_a.py::test_site"], [CLIENT], id="one test"),
    ok.param(["test_a.py::test_fine"], [], id="ok's own fixture"),
    ok.param(["test_a.py::test_gone"], [], id="no such test"),
])
def test_pytest_fixtures_that_are_imported(tmp_path, mode, args, expected):
    write(tmp_path, IMPORTED)
    _, out = run_ok(tmp_path, mode, *args)
    found = [(place.replace("\\", "/"), message) for place, message in warnings(out)]
    assert sorted(found) == expected, out


def test_imports_that_go_in_a_circle(tmp_path):
    from ok.marks import Marks

    write(tmp_path, {"a.py": "from b import x\n", "b.py": "from a import x\n"})
    a, b = str(tmp_path / "a.py"), str(tmp_path / "b.py")
    assert list(Marks(str(tmp_path), None).sources(a, "x")) == [(b, "x"), (a, "x")]


def test_pytest_compat_runs_them_so_does_not_warn(tmp_path):
    if not has_pytest():
        ok.skip("needs pytest")
    write(tmp_path, {"test_a.py": "class TestA:\n    def test_a(self): pass\n"})
    code, out = run_ok(tmp_path, "--pytest-compat")
    assert code == 0 and "warning" not in out, out


def has_pytest():
    import importlib.util

    return importlib.util.find_spec("pytest") is not None


def test_a_cached_listing_still_warns(tmp_path):
    write(tmp_path, {**PYTEST_STYLE, "test_c.py": CLASSES})
    _, first = run_ok(tmp_path, "--collect-only")
    assert list(tmp_path.glob("__pycache__/*.ok-list*.json")), "nothing was cached"
    _, second = run_ok(tmp_path, "--collect-only")
    assert len(warnings(first)) == 6, first
    assert warnings(second) == warnings(first), second


@ok.parametrize("mode", MODES)
def test_warnings_as_json(tmp_path, mode):
    write(tmp_path, {"sub/test_a.py": "class TestA:\n    def test_a(self): pass\n"})
    _, out = run_ok(tmp_path, mode, "--json")
    events = [json.loads(line) for line in out.splitlines()]
    assert [e["event"] for e in events] == ["start", "warning", "finish"], out
    assert events[1] == {
        "event": "warning", "path": "sub/test_a.py", "line": 1,
        "message": "test class TestA was not run: ok runs only top-level test functions",
    }


def test_a_long_list_is_cut_short(tmp_path):
    write(tmp_path, {"test_a.py": "\n".join(f"class Test{i}:\n    def test_a(self): pass" for i in range(13))})
    _, out = run_ok(tmp_path)
    assert len(warnings(out)) == 10, out
    assert "... and 3 more" in out, out
    assert "13 warnings in" in out, out


@ok.parametrize("args", [["--lf"], ["--assert=nope"], ["@no-such-file"]])
def test_a_bad_option_exits_four(tmp_path, args):
    code, out = run_ok(tmp_path, *args)
    assert code == 4, out
    assert "ok: error: " in out, out


def test_llms_txt_lists_every_page():
    listed = set(re.findall(r"/docs/([\w-]+\.md)\)", (DOCS / "llms.txt").read_text(encoding="utf-8")))
    pages = {p.name for p in DOCS.glob("*.md")} - {"index.md"}
    assert listed == pages, f"missing: {pages - listed}, not a page: {listed - pages}"
