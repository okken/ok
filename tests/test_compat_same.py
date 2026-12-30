"""--pytest-compat: each suite here runs under pytest and under ok, and every
test must get the same outcome. Needs pytest installed."""

import re
import subprocess
import sys

import ok

from helpers import clean_env, run_ok, write
from test_compat import needs

_OUTCOME = re.compile(r"^(\S+::.+?) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", re.M)


def outcomes(text):
    """{test id: outcome}; the last one counts, as pytest shows PASSED and then a teardown's ERROR."""
    return {nodeid.replace("\\", "/"): word for nodeid, word in _OUTCOME.findall(text)}


def check_same(directory, files, *args, **env):
    needs("pytest")
    write(directory, files)
    theirs = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider", *args],
        cwd=directory, capture_output=True, text=True, timeout=60, env=clean_env(**env),
    ).stdout
    code, ours = run_ok(directory, "--pytest-compat", "-n0", "-v", *args, env=env)
    assert outcomes(theirs), theirs
    assert outcomes(ours) == outcomes(theirs), f"ok:\n{ours}\n\npytest:\n{theirs}"
    return ours


SUITES = {
    "fixtures": """
        import pytest

        class Loud:
            # A proxy with nothing behind it: every attribute raises.
            def __getattr__(self, name):
                raise RuntimeError(name)

        proxy = Loud()

        @pytest.fixture(scope="package")
        def package():
            return []

        def test_package_one(package): package.append(1)
        def test_package_two(package): assert package == [1]

        class TestInClass:
            @pytest.fixture
            @staticmethod
            def static(): return 5

            @pytest.fixture
            def test_not_a_test(self): return 1

            def test_static(self, static): assert static == 5

        class TestTeardown:
            @pytest.fixture(scope="class")
            def broken(self):
                yield
                raise ValueError("teardown")

        @pytest.fixture(autouse=True)
        def everywhere(): return "outer"

        class TestOverride:
            @pytest.fixture(autouse=True)
            def everywhere(self): return "inner"

            def test_override(self, everywhere): assert everywhere == "inner"

        @pytest.fixture
        def skips(): pytest.skip("not today")
        def test_fixture_skips(skips): pass

        @pytest.fixture
        def xfails(): pytest.xfail("known")
        def test_fixture_xfails(xfails): pass

        @pytest.fixture
        def narrow(): pass
        @pytest.fixture(scope="session")
        def wide(narrow): pass
        def test_scope_mismatch(wide): pass

        @pytest.fixture
        def test_named_like_a_test(): return 1
        def test_uses_it(test_named_like_a_test): assert test_named_like_a_test == 1

        def test_request(request):
            with pytest.raises(LookupError, match="told you"):
                request.raiseerror("told you")
    """,
    "marks": """
        import pytest

        pytestmark = [pytest.mark.slow]

        @pytest.mark.parametrize(argnames="a", argvalues=[1, 2])
        def test_keywords(a): assert a < 2

        @pytest.mark.parametrize("a", argvalues=[1, 2])
        def test_one_keyword(a): assert a < 2

        @pytest.mark.xfail(run=False, reason="crashes")
        def test_not_run(): raise SystemExit

        @pytest.mark.xfail(False, reason="only elsewhere")
        def test_condition_false(): pass

        @pytest.mark.xfail("1 / 0", reason="broken")
        def test_condition_fails(): pass

        @pytest.mark.skipif("no_such_name", reason="broken")
        def test_skip_condition_fails(): pass

        def test_after(): pass
    """,
    "patched": """
        from unittest import mock
        import os
        import pytest

        @pytest.fixture
        def five(): return 5

        @mock.patch("os.getcwd")
        @mock.patch("os.sep", "!")
        def test_patched(getcwd, five):
            getcwd.return_value = "here"
            assert os.getcwd() == "here" and os.sep == "!" and five == 5
    """,
    "names": """
        import pytest

        if True:
            def test_twice(): pass
        else:
            def test_twice(): assert False

        limit = 3
        test_limit = limit

        class TestOther:
            size: int
            "a class with more than methods in it"
            test_value = 3
            class test_inner: pass
            def test_m(self): pass
    """,
}


@ok.parametrize("name", list(SUITES))
def test_same_outcomes(tmp_path, name):
    check_same(tmp_path, {f"test_{name}.py": SUITES[name]})


def test_same_settings(tmp_path):
    # Settings as one string, a path given twice, and a folder left out.
    ours = check_same(tmp_path, {
        "pyproject.toml": """
            [tool.pytest.ini_options]
            testpaths = "tests"
            pythonpath = "lib lib"
            norecursedirs = "data"
        """,
        "lib/helper.py": "VALUE = 1\n",
        "tests/test_a.py": "from helper import VALUE\n\ndef test_a(): assert VALUE == 1\n",
        "tests/data/test_never.py": "def test_never(): assert False\n",
        "tests/test_empty.py": "VALUE = 1\n",
    })
    assert "1 passed" in ours


def test_same_with_warnings_turned_on_from_outside(tmp_path):
    check_same(tmp_path, {"test_a.py": """
        import warnings

        def test_a():
            warnings.warn("old", DeprecationWarning)
    """}, PYTHONWARNINGS="error")


def test_same_when_tests_import_each_other(tmp_path):
    check_same(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/test_a.py": "from . import test_b\n\ndef test_a(): assert test_b.VALUE == 1\n",
        "pkg/test_b.py": "VALUE = 1\n\ndef test_b(): pass\n",
    })


def test_same_with_async_fixtures(tmp_path):
    needs("anyio")
    check_same(tmp_path, {"test_a.py": """
        import pytest

        @pytest.fixture
        def anyio_backend(): return "asyncio"

        @pytest.fixture
        async def five(): return 5

        @pytest.mark.anyio
        async def test_five(five): assert five == 5
    """})
