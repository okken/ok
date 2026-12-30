"""ok --pytest-compat: installed plugins, ``pytest_plugins``, and the built-in
fixtures that stand in for popular plugins. Needs pytest installed."""

import ok

from helpers import run_ok, write
from test_compat import MODES, needs


def plugin(path, name, entry, module):
    """An "installed" distribution with one pytest11 entry point."""
    write(path, {
        f"{name}-1.0.dist-info/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n",
        f"{name}-1.0.dist-info/entry_points.txt": f"[pytest11]\n{name} = {entry}\n",
        f"{entry.partition(':')[0]}.py": module,
    })


@ok.parametrize("mode", MODES)
def test_fixtures_from_installed_plugins(tmp_path, mode):
    needs("pytest")
    site = tmp_path / "site"
    plugin(site, "ok_good", "good_plug", """
        import pytest

        seen = []

        def pytest_addoption(parser):
            parser.addoption("--color-name", default="teal")

        def pytest_configure(config):
            seen.append("configure")

        def pytest_sessionstart(session):
            seen.append("sessionstart")

        @pytest.fixture
        def from_plugin(pytestconfig):
            return pytestconfig.getoption("--color-name"), seen
    """)
    # None of these may stop the run.
    plugin(site, "ok_broken", "broken_plug", "raise RuntimeError('boom')\n")
    plugin(site, "ok_object", "object_plug:thing", "thing = 1\n")
    plugin(site, "ok_grumpy", "grumpy_plug", """
        import pytest

        def pytest_configure(config):
            raise RuntimeError("expects a real pytest")

        @pytest.fixture
        def grumpy():
            return "still here"
    """)
    suite = tmp_path / "suite"
    write(suite, {"test_a.py": """
        def test_fixture(from_plugin):
            assert from_plugin == ("teal", ["configure", "sessionstart"])

        def test_other(grumpy):
            assert grumpy == "still here"
    """})
    code, out = run_ok(suite, "--pytest-compat", mode, env={"PYTHONPATH": str(site)})
    assert code == 0, out
    assert "2 passed" in out, out


def test_option_added_by_an_installed_plugin(tmp_path):
    needs("pytest")
    site = tmp_path / "site"
    plugin(site, "ok_opts", "opts_plug", """
        def pytest_addoption(parser):
            parser.addoption("--flavor", default="salt")
    """)
    suite = tmp_path / "suite"
    write(suite, {"test_a.py": """
        def test_option(pytestconfig):
            assert pytestconfig.getoption("--flavor") == "salt"
    """})
    code, out = run_ok(suite, "--pytest-compat", "-n0", env={"PYTHONPATH": str(site)})
    assert code == 0, out


@ok.parametrize("value", ['"shared"', '["shared"]'])
def test_pytest_plugins_in_conftest(tmp_path, value):
    needs("pytest")
    write(tmp_path, {
        "conftest.py": f"pytest_plugins = {value}\n",
        "shared.py": """
            import pytest

            @pytest.fixture
            def answer():
                return 42
        """,
        "test_a.py": """
            def test_answer(answer):
                assert answer == 42
        """,
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 0, out


def test_plugin_manager_and_config_stand_ins(tmp_path):
    needs("pytest")
    write(tmp_path, {
        "conftest.py": """
            import warnings

            def pytest_addoption(parser, pluginmanager):
                assert not pluginmanager.has_plugin("xdist")
                assert not pluginmanager.hasplugin("xdist")

            def pytest_make_parametrize_id(config, val):
                if isinstance(val, int):
                    return f"n{val}"
        """,
        "test_a.py": """
            import pytest

            @pytest.mark.parametrize("x", [1, "two"])
            def test_ids(x):
                pass

            def test_config(pytestconfig):
                pm = pytestconfig.pluginmanager
                assert pm.getplugin("terminalreporter") is None
                pm.register(object(), "mine")
                pm.unregister(name="mine")
                assert not pm.get_plugins()
                assert pm.list_name_plugin() == []
                pytestconfig.stash["a key nobody set"].trace("ignored")
                pytestconfig.addinivalue_line("markers", "slow: takes a while")
                assert "slow: takes a while" in pytestconfig.getini("markers")
                pytestconfig.add_cleanup(lambda: None)
                with pytest.warns(UserWarning, match="early"):
                    pytestconfig.issue_config_time_warning(UserWarning("early"), stacklevel=2)
                assert pytestconfig.hook.pytest_no_such_hook(config=pytestconfig) is None
        """,
    })
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    assert code == 0, out
    assert "test_ids[n1] PASSED" in out, out
    assert "test_ids[two] PASSED" in out, out


def test_benchmark_calls_the_function_once(tmp_path):
    needs("pytest")
    write(tmp_path, {"test_a.py": """
        calls = []

        def add(a, b=0):
            calls.append((a, b))
            return a + b

        def test_call(benchmark):
            assert benchmark(add, 1, b=2) == 3
            assert calls == [(1, 2)]
            assert benchmark.disabled
            assert benchmark.stats is None

        def test_pedantic(benchmark):
            assert benchmark.pedantic(add, args=(4,), rounds=10) == 4
            assert benchmark.pedantic(add, setup=lambda: ((5,), {"b": 1})) == 6
            assert benchmark.pedantic(add, args=(7,), setup=lambda: None) == 7
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 0, out


def test_mocker(tmp_path):
    needs("pytest")
    needs("pytest_mock")
    write(tmp_path, {"test_a.py": """
        import os

        def test_patch(mocker):
            mocker.patch("os.getcwd", return_value="elsewhere")
            assert os.getcwd() == "elsewhere"

        def test_undone():
            assert os.getcwd() != "elsewhere"

        def test_wider(module_mocker, session_mocker):
            assert module_mocker.Mock() is not None
            assert session_mocker.Mock() is not None
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 0, out
    assert "3 passed" in out, out


def test_anyio_runs_on_every_installed_backend(tmp_path):
    needs("pytest")
    needs("anyio")
    needs("trio")
    write(tmp_path, {"test_a.py": """
        import pytest

        @pytest.mark.anyio
        async def test_names(anyio_backend, anyio_backend_name, anyio_backend_options):
            assert anyio_backend_name == anyio_backend
            assert anyio_backend_options == {}
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    assert code == 0, out
    assert "test_names[asyncio] PASSED" in out, out
    assert "test_names[trio] PASSED" in out, out


def test_anyio_backend_with_options(tmp_path):
    needs("pytest")
    needs("anyio")
    write(tmp_path, {"test_a.py": """
        import pytest

        @pytest.fixture(scope="module")
        def anyio_backend():
            return "asyncio", {"debug": True}

        @pytest.mark.anyio
        async def test_options(anyio_backend_name, anyio_backend_options):
            assert anyio_backend_name == "asyncio"
            assert anyio_backend_options == {"debug": True}
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 0, out


def test_async_without_a_plugin_is_run(tmp_path):
    # pytest fails these; ok runs them, and a failure inside still shows.
    needs("pytest")
    write(tmp_path, {"test_a.py": """
        async def test_async():
            assert 1 == 2

        def test_returns_a_coroutine():
            async def later():
                assert 3 == 4
            return later()
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0")
    assert code == 1, out
    assert "2 failed" in out, out
