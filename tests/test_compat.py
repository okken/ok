"""ok --pytest-compat: run pytest-style suites. Needs pytest installed."""

import importlib.util
from pathlib import Path

import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2"]
CASES = Path(__file__).parent / "compat_cases"


def needs(module):
    if importlib.util.find_spec(module) is None:
        ok.skip(f"{module} is not installed")


def suite(tmp_path):
    write(tmp_path, {
        "pyproject.toml": """
            [tool.pytest.ini_options]
            testpaths = ["tests"]
            filterwarnings = ["error", "ignore:ignored-message:UserWarning"]
            xfail_strict = true
        """,
        "tests/__init__.py": "",
        "tests/helpers.py": "VALUE = 42\n",
        "tests/conftest.py": (CASES / "conftest.txt").read_text(),
        "tests/test_features.py": (CASES / "features.txt").read_text(),
        "tests/sub/__init__.py": "",
        "tests/sub/test_modskip.py": """
            import pytest
            pytest.importorskip("not_a_real_module")
            def test_never():
                pass
        """,
    })


@ok.parametrize("mode", MODES)
def test_outcomes_match_pytest(tmp_path, mode):
    # pytest 9.2 gives the same outcome for every test. Its summary says 30 passed and
    # 5 skipped because it counts test_teardown_error as passed and error, and the
    # skipped module once (ok counts the test in it).
    needs("pytest")
    suite(tmp_path)
    code, out = run_ok(tmp_path, "--pytest-compat", mode)
    assert code == 1, out
    assert "5 failed, 3 errors, 29 passed, 5 skipped, 3 xfailed, 1 xpassed" in out, out


def test_ids_match_pytest(tmp_path):
    needs("pytest")
    write(tmp_path, {"test_ids.py": """
        import pytest

        @pytest.fixture(params=["fa", "fb"])
        def fx(request):
            return request.param

        @pytest.mark.parametrize("a", [1, 2])
        @pytest.mark.parametrize("b", ["x", None])
        def test_stack(a, b, fx):
            pass

        @pytest.mark.parametrize("d", [1, 1])
        def test_dup(d):
            pass

        class TestK:
            pytestmark = pytest.mark.parametrize("k", [7])

            def test_m(self, k):
                pass
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    assert code == 0, out
    for nodeid in ("test_stack[fa-x-1]", "test_stack[fb-None-2]", "test_dup[1_0]", "test_dup[1_1]", "TestK::test_m[7]"):
        assert f"test_ids.py::{nodeid} PASSED" in out, out


def test_module_fixtures_torn_down_per_file(tmp_path):
    # Two files create and remove the same directory in a module fixture.
    needs("pytest")
    body = """
        import os, pytest

        @pytest.fixture(scope="module")
        def shared():
            os.mkdir("shared")
            yield
            os.rmdir("shared")

        def test_a(shared):
            assert os.path.isdir("shared")
    """
    write(tmp_path, {"test_one.py": body, "test_two.py": body})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 0, out
    assert "2 passed" in out


def test_anyio_tests_and_async_fixtures(tmp_path):
    needs("pytest")
    needs("anyio")
    write(tmp_path, {"test_async.py": """
        import pytest

        pytestmark = pytest.mark.anyio

        @pytest.fixture
        def anyio_backend():
            return "asyncio"

        @pytest.fixture
        async def value():
            yield 5

        async def test_uses_async_fixture(value):
            assert value == 5
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 0, out
    assert "1 passed" in out


def test_fixture_mistakes_under_compat(tmp_path):
    needs("pytest")
    write(tmp_path, {"test_a.py": """
        import pytest

        @pytest.fixture
        def a(b):
            return 1

        @pytest.fixture
        def b(a):
            return 2

        @pytest.fixture
        def empty():
            return
            yield

        @pytest.fixture
        def twice():
            yield 1
            yield 2

        def test_loop(a):
            pass

        def test_empty(empty):
            pass

        def test_twice(twice):
            pass

        def test_unknown_option(request):
            request.config.getoption("--no-such-option")
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 1
    assert "fixture loop: a -> b -> a" in out
    assert "empty did not yield a value" in out
    assert "fixture 'twice' yielded more than once" in out
    assert "no option named '--no-such-option'" in out
