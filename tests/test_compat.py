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


# --- ok --pytest-compat --collect-only ------------------------------------------------


def _pytest_ids(directory, *args):
    import subprocess
    import sys

    from helpers import clean_env

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=directory, capture_output=True, text=True, timeout=60, env=clean_env(),
    )
    return [line for line in proc.stdout.splitlines() if "::" in line]


def _ok_ids(out):
    """Ids from ok's listing, with / in the file part as pytest writes it (ok writes \\ on Windows)."""
    ids = [line.split(" (")[0] for line in out.splitlines() if "::" in line]
    return [_slashes(i) for i in ids]


def _slashes(nodeid):
    path, sep, rest = nodeid.partition("::")
    return path.replace("\\", "/") + sep + rest


def test_collect_only_lists_what_pytest_collects(tmp_path):
    needs("pytest")
    suite(tmp_path)
    code, out = run_ok(tmp_path, "--pytest-compat", "--collect-only")
    assert code == 0, out
    assert _ok_ids(out) == _pytest_ids(tmp_path), out
    assert "45 tests collected, 1 skipped" in out  # the importorskip file, counted once as pytest does
    assert "tests/test_features.py::test_xfail (xfail: known)" in out.replace("\\", "/")
    # Nothing ran: no fixture was set up and no test was called.
    code, again = run_ok(tmp_path, "--pytest-compat", "--collect-only")  # from the listing cache
    assert again.splitlines()[:-1] == out.splitlines()[:-1], again


def test_collect_only_lists_what_a_run_runs(tmp_path):
    needs("pytest")
    suite(tmp_path)
    code, listed = run_ok(tmp_path, "--pytest-compat", "--co")
    code, ran = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    ran_ids = [_slashes(line.split(" ")[0]) for line in ran.splitlines()
               if "::" in line and not line.startswith("_") and "test_modskip" not in line]
    assert _ok_ids(listed) == ran_ids, ran


def test_collect_only_ids_match_pytest(tmp_path):
    import json

    needs("pytest")
    write(tmp_path, {
        "test_ids.py": """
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
                    raise AssertionError("never called")

                @pytest.mark.xfail(reason="later")
                def test_x(self, k):
                    pass

            class TestInit:  # pytest doesn't collect a class with __init__
                def __init__(self):
                    pass

                def test_no(self):
                    pass
        """,
        "test_bad.py": "import nope_not_a_module\n\ndef test_x(): pass\n",
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "--collect-only", "test_ids.py")
    assert code == 0, out
    assert _ok_ids(out) == _pytest_ids(tmp_path, "test_ids.py"), out
    code, out = run_ok(tmp_path, "--pytest-compat", "--co", "--json", "-k", "TestK")
    lines = {_slashes(e["id"]): e["line"] for e in map(json.loads, out.splitlines()) if e["event"] == "collected"}
    assert lines == {"test_ids.py::TestK::test_m[7]": 20, "test_ids.py::TestK::test_x[7]": 24}, out  # the defs
    code, out = run_ok(tmp_path, "--pytest-compat", "--co", "-k", "TestK")
    assert code == 0, out  # as in a run, -k leaves out test_bad.py, which fails to import
    assert _ok_ids(out) == ["test_ids.py::TestK::test_m[7]", "test_ids.py::TestK::test_x[7]"], out
    code, out = run_ok(tmp_path, "--pytest-compat", "--co")
    assert code == 1 and "ERROR collecting test_bad.py::test_x" in out and "ModuleNotFoundError" in out, out


def test_collect_only_json(tmp_path):
    import json
    import subprocess
    import sys

    from helpers import clean_env

    needs("pytest")
    suite(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "ok", "--pytest-compat", "--collect-only", "--json"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, env=clean_env(),
    )
    events = [json.loads(line) for line in proc.stdout.splitlines()]
    tests = {_slashes(e["id"]): e for e in events if e["event"] == "collected"}
    assert len(tests) == 45, proc.stdout + proc.stderr
    xf = tests["tests/test_features.py::test_xfail"]
    assert xf["xfail"] == "known" and xf["path"] == "tests/test_features.py" and xf["case"] is None
    assert events[-1] == {**events[-1], "event": "finish", "collected": 45, "skipped": 1, "errors": 0, "exit_code": 0}


def test_collect_only_keeps_ok_and_compat_listings_apart(tmp_path):
    needs("pytest")
    write(tmp_path, {"test_a.py": """
        import pytest

        class TestA:
            def test_m(self):
                pass

        @pytest.mark.parametrize("x", [1, 2])
        def test_p(x):
            pass
    """})
    for _ in range(2):  # the second time from the cache
        code, out = run_ok(tmp_path, "--pytest-compat", "--co")
        assert _ok_ids(out) == ["test_a.py::TestA::test_m", "test_a.py::test_p[1]", "test_a.py::test_p[2]"], out
        code, out = run_ok(tmp_path, "--co")  # ok's own mode has no classes or pytest marks
        assert _ok_ids(out) == ["test_a.py::test_p"], out


@ok.parametrize("ini, args, expected", [
    ok.param("", [], ["tests/test_a.py::test_it"], id="tests directory without testpaths"),
    ok.param('testpaths = ["checks"]', [], ["checks/test_b.py::test_it"], id="testpaths wins"),
    ok.param('testpaths = ["checks"]', ["."],
             ["checks/test_b.py::test_it", "tests/test_a.py::test_it"], id="dot overrides testpaths"),
])
def test_default_paths(tmp_path, ini, args, expected):
    needs("pytest")
    body = "def test_it(): pass\n"
    write(tmp_path, {
        "pyproject.toml": f"[tool.pytest.ini_options]\n{ini}\n",
        "tests/test_a.py": body,
        "checks/test_b.py": body,
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "--collect-only", *args)
    assert code == 0, out
    assert sorted(line for line in out.splitlines() if "::" in line) == expected
