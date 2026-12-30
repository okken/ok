"""--pytest-compat: the parts of pytest's API that suites call from tests and
conftest.py: config files, options, built-in fixtures, markers on request.node."""

import importlib.util
from unittest import mock

import ok
from ok import compat

from helpers import run_ok, write


def needs_pytest():
    if importlib.util.find_spec("pytest") is None:
        ok.skip("pytest is not installed")


def run(tmp_path, *args):
    return run_ok(tmp_path, "--pytest-compat", "-n0", "-v", *args)


# -- config files: pytest reads settings from any of these --

INI_TEST = """
    def test_ini(pytestconfig):
        assert pytestconfig.getini("markers") == ["slow: takes a while", "db: needs a database"]
        assert pytestconfig.getini("testpaths") == ["tests"]
"""


@ok.parametrize("name, text", [
    ("pytest.ini", "[pytest]\ntestpaths = tests\nmarkers =\n    slow: takes a while\n    db: needs a database\n"),
    ("tox.ini", "[tox]\nenvlist = py\n\n[pytest]\ntestpaths = tests\nmarkers =\n    slow: takes a while\n    db: needs a database\n"),
    ("setup.cfg", "[metadata]\nname = x\n\n[tool:pytest]\ntestpaths = tests\nmarkers =\n    slow: takes a while\n    db: needs a database\n"),
])
def test_settings_come_from_any_config_file(tmp_path, name, text):
    needs_pytest()
    write(tmp_path, {name: text, "tests/test_a.py": INI_TEST, "other/test_b.py": "def test_never(): assert False\n"})
    code, out = run(tmp_path)
    assert code == 0, out
    assert "test_ini PASSED" in out
    assert "test_never" not in out  # testpaths keeps ok to tests/


def test_tox_ini_without_a_pytest_section_is_not_the_config(tmp_path):
    needs_pytest()
    write(tmp_path, {
        "tox.ini": "[tox]\nenvlist = py\n",
        "pytest.ini": "[pytest]\nxfail_strict = true\n",
        "test_a.py": """
            import pytest

            @pytest.mark.xfail(reason="passes anyway")
            def test_strict():
                pass
        """,
    })
    code, out = run(tmp_path)
    assert code == 1, out  # strict from pytest.ini: an xpass fails
    assert "1 failed" in out


def test_pyproject_without_a_pytest_section_is_not_the_config(tmp_path):
    needs_pytest()
    write(tmp_path, {
        "pyproject.toml": "[project]\nname = 'x'\n",
        "tox.ini": "[pytest]\nxfail_strict = true\n",
        "test_a.py": "def test_strict(pytestconfig): assert pytestconfig.getini('xfail_strict')\n",
    })
    code, out = run(tmp_path)
    assert code == 0, out


def test_empty_pytest_ini_marks_the_root(tmp_path):
    needs_pytest()
    write(tmp_path, {"pytest.ini": "", "tests/test_a.py": """
        from pathlib import Path

        def test_root(pytestconfig):
            assert Path(pytestconfig.rootpath).resolve() == Path(__file__).resolve().parent.parent
            assert pytestconfig.getini("testpaths") == []
    """})
    code, out = run(tmp_path, "tests")
    assert code == 0, out


# -- options and ini values a conftest adds --


def test_conftest_options_and_ini_values(tmp_path):
    needs_pytest()
    write(tmp_path, {
        "pytest.ini": "[pytest]\nbase_url = https://example.test\n",
        "conftest.py": """
            def pytest_addoption(parser):
                group = parser.getgroup("mine")
                group.addoption("--env", default="dev", help="which environment")
                group.addoption("--fast", action="store_true")
                parser.addoption("--slow", action="store_false")
                parser.addoption("-V", "--verbosity-level", action="count")
                parser.addoption("--name")
                parser.addini("base_url", help="where the app lives")
                parser.addini("extra_paths", type="linelist", help="more places")
                parser.addini("plain", help="a string with no default")
        """,
        "test_a.py": """
            import pytest

            def test_options(pytestconfig, request):
                assert pytestconfig.getoption("--env") == "dev"
                assert pytestconfig.getoption("env") == "dev"
                assert request.config.getoption("--fast") is False
                assert pytestconfig.getoption("--slow") is True
                assert pytestconfig.getoption("--verbosity-level") == 0
                assert pytestconfig.getoption("--name") is None
                assert pytestconfig.getoption("--no-such", default=7) == 7
                assert pytestconfig.getvalue("env") == "dev"

            def test_ini(pytestconfig):
                assert pytestconfig.getini("base_url") == "https://example.test"
                assert pytestconfig.getini("extra_paths") == []
                assert pytestconfig.getini("plain") == ""
                pytestconfig.addinivalue_line("markers", "added: by a test")
                assert "added: by a test" in pytestconfig.getini("markers")

            def test_unknown_ini(pytestconfig):
                with pytest.raises(ValueError, match="unknown configuration value"):
                    pytestconfig.getini("no_such_value")

            def test_option_with_no_value_can_skip(pytestconfig):
                pytestconfig.getoption("--name", skip=True)

            def test_unknown_option_can_skip(pytestconfig):
                pytestconfig.getoption("--no-such-thing", skip=True)
        """,
    })
    code, out = run(tmp_path)
    assert code == 0, out
    assert "3 passed, 2 skipped" in out
    assert "no '--name' option found" in out or "test_option_with_no_value_can_skip SKIPPED" in out


# -- built-in fixtures --


def test_capture_fixtures(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": """
        import sys

        def test_capfd(capfd):
            print("out")
            print("err", file=sys.stderr)
            assert capfd.readouterr() == ("out\\n", "err\\n")
            assert capfd.readouterr() == ("", "")

        def test_capsysbinary(capsysbinary):
            print("bytes")
            out, err = capsysbinary.readouterr()
            assert out == b"bytes\\n"
            assert err == b""

        def test_disabled(capsys):
            with capsys.disabled():
                print("straight through")
            print("captured")
            assert capsys.readouterr().out == "captured\\n"
    """})
    code, out = run(tmp_path, "-s")
    assert code == 0, out
    assert "3 passed" in out
    assert "straight through" in out


def test_tmpdir(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": """
        def test_tmpdir(tmpdir, tmp_path):
            assert str(tmpdir) == str(tmp_path)
            tmpdir.join("f.txt").write("hi")
            assert (tmp_path / "f.txt").read_text() == "hi"
    """})
    code, out = run(tmp_path)
    assert code == 0, out


def test_caplog(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": """
        import logging

        log = logging.getLogger("app")

        def test_record_tuples(caplog):
            caplog.set_level(logging.INFO)
            log.info("hello %s", "you")
            log.debug("too quiet")
            assert caplog.record_tuples == [("app", logging.INFO, "hello you")]
            assert [r.getMessage() for r in caplog.get_records("call")] == ["hello you"]
            assert "hello you" in caplog.text
            caplog.clear()
            assert caplog.records == []
            assert caplog.text == ""

        def test_at_level(caplog):
            logging.getLogger().setLevel(logging.WARNING)
            with caplog.at_level(logging.DEBUG, logger="app"):
                log.debug("inside")
            log.debug("outside")
            assert caplog.messages == ["inside"]
            assert logging.getLogger("app").level == logging.NOTSET

        def test_filtering(caplog):
            caplog.set_level(logging.INFO)
            with caplog.filtering(lambda record: "keep" in record.getMessage()):
                log.info("keep this")
                log.info("drop this")
            log.info("after")
            assert caplog.messages == ["keep this", "after"]
    """})
    code, out = run(tmp_path)
    assert code == 0, out
    assert "3 passed" in out


# -- markers on request.node --


def test_markers_on_the_node(tmp_path):
    needs_pytest()
    write(tmp_path, {
        "conftest.py": """
            import pytest

            @pytest.fixture
            def needs_db(request):
                marker = request.node.get_closest_marker("db")
                return marker.args[0] if marker else None
        """,
        "test_a.py": """
            import pytest

            @pytest.mark.db("postgres")
            @pytest.mark.slow
            def test_reads_marks(request, needs_db):
                assert needs_db == "postgres"
                assert sorted(m.name for m in request.node.iter_markers()) == ["db", "slow"]
                assert [m.name for m in request.node.iter_markers("slow")] == ["slow"]
                assert request.node.get_closest_marker("nope") is None
                assert request.node.get_closest_marker("nope", "d") == "d"
                assert "slow" in request.node.listextrakeywords()
                assert repr(request.node) == "<Function test_reads_marks>"

            def test_adds_marks(request):
                request.node.add_marker("first")
                request.node.add_marker(pytest.mark.second(2))
                request.node.add_marker(pytest.mark.zeroth, append=False)
                request.applymarker(pytest.mark.third)
                assert [m.name for m in request.node.iter_markers()] == ["zeroth", "first", "second", "third"]
                assert request.node.get_closest_marker("second").args == (2,)
                assert "third" in request.keywords
    """})
    code, out = run(tmp_path)
    assert code == 0, out
    assert "2 passed" in out


def test_xfail_mark_added_while_running(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": """
        import pytest

        @pytest.fixture
        def known_bad(request):
            request.applymarker(pytest.mark.xfail(reason="from a fixture"))

        def test_from_fixture(known_bad):
            assert False

        def test_from_the_test(request):
            request.node.add_marker(pytest.mark.xfail(reason="from the test"))
            assert False

        def test_added_but_passes(request):
            request.applymarker(pytest.mark.xfail(reason="not really"))

        def test_other_mark_only(request):
            request.applymarker(pytest.mark.slow)
            assert False
    """})
    code, out = run(tmp_path)
    assert code == 1, out
    assert "test_from_fixture XFAIL" in out
    assert "test_from_the_test XFAIL" in out
    assert "test_added_but_passes XPASS" in out
    assert "test_other_mark_only FAILED" in out


# -- tests that try to leave --


@ok.parametrize("mode", ["-n0", "-n2"])
def test_sys_exit_is_a_failure(tmp_path, mode):
    needs_pytest()
    write(tmp_path, {
        "test_a.py": """
            import sys
            import pytest

            def test_exit():
                sys.exit(0)

            @pytest.fixture
            def leaves():
                sys.exit(0)

            def test_fixture_exit(leaves): pass

            def test_after(): pass
        """,
        "test_b.py": "import sys\nsys.exit(0)\ndef test_never(): pass\n",
    })
    code, out = run_ok(tmp_path, "--pytest-compat", mode)
    assert code == 1, out
    assert "1 failed, 2 errors, 1 passed" in out


@ok.parametrize("mode", ["-n0", "-n2"])
@ok.parametrize("body", [
    ok.param("def test_a(): pytest.exit('enough')", id="exit in a test"),
    ok.param("def test_a(): raise KeyboardInterrupt", id="interrupt in a test"),
    ok.param("@pytest.fixture\ndef fx(): pytest.exit('enough')\ndef test_a(fx): pass", id="exit in a fixture"),
    ok.param("@pytest.fixture\ndef fx(): raise KeyboardInterrupt\ndef test_a(fx): pass", id="interrupt in a fixture"),
    ok.param("def ids(v): raise KeyboardInterrupt\n@pytest.mark.parametrize('v', [1], ids=ids)\ndef test_a(v): pass",
             id="interrupt while making ids"),
    ok.param("raise KeyboardInterrupt\ndef test_a(): pass", id="interrupt in a module"),
])
def test_exit_and_interrupt_stop_the_run(tmp_path, mode, body):
    needs_pytest()
    (tmp_path / "test_a.py").write_text(f"import pytest\n\n{body}\n")
    code, out = run_ok(tmp_path, "--pytest-compat", mode)
    assert code == 2, out
    assert "interrupted: no tests ran" in out


# -- where ok goes its own way, or reads what pytest wouldn't --


def test_ok_fixtures_and_skips_work_too(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": """
        import ok
        import pytest

        @ok.fixture
        def five(): return 5

        def test_ok_fixture(five): assert five == 5

        def test_ok_skip(): ok.skip("not here")

        async def test_async_passes(): pass

        @pytest.fixture
        async def later(): return 1

        def test_async_fixture_needs_a_plugin(later): pass

        @pytest.mark.parametrize("n", [3], indirect=True)
        def test_indirect_without_a_fixture(n): assert n == 3

        @pytest.mark.parametrize("a, b", [(1, 2, 3)])
        def test_wrong_count(a, b): pass

        class TestClass:
            @pytest.fixture(scope="class")
            def broken(self):
                yield
                raise ValueError("no teardown")

            def test_m(self, broken): pass
    """})
    code, out = run(tmp_path)
    assert code == 1, out
    assert "test_ok_fixture PASSED" in out
    assert "test_ok_skip SKIPPED (not here)" in out
    assert "test_async_passes PASSED" in out
    assert "async fixture 'later' needs an async plugin" in out
    assert "test_indirect_without_a_fixture[3] PASSED" in out
    assert "test_wrong_count ERROR" in out and "must be equal to the number of values" in out
    assert "test_m PASSED" in out and "no teardown" in out


def test_two_files_with_one_name(tmp_path):
    # pytest stops with "import file mismatch"; ok runs both.
    needs_pytest()
    write(tmp_path, {"a/test_x.py": "def test_a(): pass\n", "b/test_x.py": "def test_b(): pass\n"})
    code, out = run(tmp_path)
    assert code == 0, out
    assert "2 passed" in out


def test_addoption_hooks_that_repeat_or_fail(tmp_path):
    needs_pytest()
    write(tmp_path, {
        "conftest.py": """
            def pytest_addoption(parser):
                parser.addoption("--env", default="dev")
                parser.addoption("--env", default="prod")
                parser.addini("retries", help="how many", default=3)
                raise RuntimeError("needs a real pytest")
        """,
        "test_a.py": """
            def test_config(pytestconfig, request):
                assert pytestconfig.getoption("--env") == "dev"
                assert pytestconfig.getini("retries") == 3
                assert not hasattr(pytestconfig.hook, "__wrapped__")

            import pytest

            @pytest.fixture
            def named(request): return request.fixturedef

            def test_fixturedef(named): assert repr(named).startswith("<fixture named scope=function from ")
        """,
    })
    code, out = run(tmp_path)
    assert code == 0, out


def test_marks_that_are_not_marks_are_ignored(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": "pytestmark = ['slow']\n\ndef test_a(): pass\n"})
    code, out = run(tmp_path)
    assert code == 0, out


def test_listing_leaves_a_failing_xfail_condition_to_the_run(tmp_path):
    needs_pytest()
    write(tmp_path, {"test_a.py": """
        import pytest

        @pytest.mark.xfail("1 / 0", reason="broken")
        def test_a(): pass
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "--collect-only")
    assert code == 0, out
    assert "test_a.py::test_a\n" in out


def test_built_in_fixtures_match_what_is_installed():
    needs_pytest()
    everything = {f.name for f in compat._builtin_fixtures()}
    with mock.patch.object(compat, "_importable", return_value=False):
        without = {f.name for f in compat._builtin_fixtures()}
        assert compat._anyio_backends() == ["asyncio"]
    assert {"tmp_path", "monkeypatch"} <= without <= everything
    assert not {"mocker", "anyio_backend"} & without
    assert not compat._importable("no_such_package.plugin")


def test_arguments_of_something_with_no_signature():
    class Odd:
        __signature__ = "not a signature"

        def __call__(self): pass

    assert compat._argnames(Odd()) == []


def test_the_line_of_a_def(tmp_path):
    path = tmp_path / "many.py"
    namespace = {}
    source = "@same\n@same\ndef short(): pass\n\n@pick([\n" + "    1,\n" * 60 + "])\ndef long(): pass\n"
    path.write_text(source)
    exec(compile(source, str(path), "exec"), {"same": lambda f: f, "pick": lambda _: lambda f: f}, namespace)
    assert compat._def_line(namespace["short"]) == 3
    assert compat._def_line(namespace["long"]) == 5  # too far down: the first decorator will do
    exec("def no_source(): pass", namespace)
    assert compat._def_line(namespace["no_source"]) == 1
    assert compat._def_line(print) is None
