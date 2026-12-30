"""@ok.startup (runs once before collection) and @ok.only_if (deselects by condition)."""

from unittest import mock

import ok
from ok._startup import StartupFailed, startup_conftests

from helpers import run_ok, write

MODES = ["-n0", "-n2"]

INSTRUMENT_CONFTEST = """
    import os
    import time
    from types import SimpleNamespace
    import ok

    LOG = os.path.join(os.path.dirname(__file__), "log.txt")

    def log(line):
        # One writer at a time: on Windows, two workers appending at once can lose a line.
        while True:
            try:
                os.mkdir(LOG + ".lock")
                break
            except OSError:
                time.sleep(0.001)
        with open(LOG, "a") as f:
            f.write(line + "\\n")
        os.rmdir(LOG + ".lock")

    @ok.startup
    def instrument():
        log("start")
        yield SimpleNamespace(model="DSO-2002", channels=2, options={"fft"})
        log("stop")

    def has_decode(instrument):
        return "decode" in instrument.options

    @ok.fixture(scope="session")
    @ok.only_if(has_decode, reason="no serial decode option")
    def decoder(instrument):
        return "decoder"
"""

INSTRUMENT_TESTS = """
    import ok
    from conftest import log

    def test_idn(instrument):
        log("ran test_idn")
        assert instrument.model == "DSO-2002"

    @ok.only_if(lambda instrument: "fft" in instrument.options, reason="no FFT option")
    def test_fft(instrument):
        log("ran test_fft")

    @ok.only_if(lambda instrument: "mask" in instrument.options, reason="no mask test option")
    def test_mask(instrument):
        raise AssertionError("must not run")

    @ok.parametrize("ch", [1, 2, 3, 4])
    @ok.only_if(lambda instrument, ch: ch <= instrument.channels)
    def test_channel(instrument, ch):
        assert ch <= 2

    def test_decode(decoder):
        raise AssertionError("must not run")
"""


@ok.parametrize("mode", MODES)
def test_startup_runs_once_and_conditions_deselect(tmp_path, mode):
    write(tmp_path, {"conftest.py": INSTRUMENT_CONFTEST, "test_scope.py": INSTRUMENT_TESTS})
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out
    assert "4 passed, 4 deselected" in out
    assert "test_scope.py::test_mask DESELECTED (no mask test option)" in out
    assert "test_scope.py::test_channel[3] DESELECTED (false: lambda instrument, ch: ch <= instrument.channels)" in out
    assert "test_scope.py::test_decode DESELECTED (fixture decoder: no serial decode option)" in out
    log = (tmp_path / "log.txt").read_text().splitlines()
    assert log[0] == "start" and log[-1] == "stop", log
    assert log.count("start") == 1 and log.count("stop") == 1  # once, not once per worker
    assert sorted(log[1:-1]) == ["ran test_fft", "ran test_idn"]


def test_startup_with_multiprocessing_workers(tmp_path):
    write(tmp_path, {"conftest.py": INSTRUMENT_CONFTEST, "test_scope.py": INSTRUMENT_TESTS})
    code, out = run_ok(tmp_path, "-n2", env={"OK_WORKERS": "multiprocessing"})
    assert code == 0, out
    assert "4 passed, 4 deselected" in out
    assert (tmp_path / "log.txt").read_text().count("start") == 1


def test_deselected_tests_print_no_mark(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.only_if(lambda: False)
        def test_dropped():
            pass

        def test_kept():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out
    lines = out.splitlines()
    assert "." in lines and "1 passed, 1 deselected" in out  # one dot, no mark for the deselected test


def test_named_condition_without_reason(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        def never():
            return False

        @ok.only_if(never)
        def test_a():
            pass

        def test_b():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_a.py::test_a DESELECTED (never() is false)" in out


@ok.parametrize("mode", MODES)
def test_all_deselected_exits_five(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.only_if(lambda: False, reason="not today")
        def test_a():
            pass
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 5, out
    assert "1 deselected" in out


def test_condition_on_parametrized_fixture_sees_its_own_values(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            from types import SimpleNamespace
            import ok

            @ok.startup
            def instrument():
                return SimpleNamespace(ranges={"1V", "10V"})

            @ok.parametrize("vrange", ["1V", "10V", "100V"])
            @ok.only_if(lambda instrument, vrange: vrange in instrument.ranges, reason="range not fitted")
            @ok.fixture
            def meter(vrange):
                return vrange
        """,
        "test_a.py": """
            def test_read(meter):
                assert meter != "100V"
        """,
    })
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_a.py::test_read[100V] DESELECTED (fixture meter: range not fitted)" in out
    assert "2 passed, 1 deselected" in out


def test_condition_with_unknown_argument_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def db():
            return 1

        @ok.only_if(lambda db: db == 1)
        def test_a(db):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "the condition on the test takes 'db', which is not a startup value or a parametrize value" in out


def test_condition_that_raises_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.only_if(lambda: 1 / 0)
        def test_a():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "[only_if]" in out and "ZeroDivisionError" in out


def test_failed_startup_runs_no_tests(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def instrument():
                raise ConnectionError("no instrument at 10.0.0.5")
        """,
        "test_a.py": "def test_a(): pass\n",
    })
    code, out = run_ok(tmp_path, "-n2")
    assert code == 1, out
    assert "startup function 'instrument' (conftest.py) failed, so no tests ran" in out
    assert "ConnectionError: no instrument at 10.0.0.5" in out
    assert "no tests ran" in out


def test_startup_value_must_pickle(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import threading
            import ok

            @ok.startup
            def instrument():
                return threading.Lock()
        """,
        "test_a.py": "def test_a(): pass\n",
    })
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "gave a value ok can't copy to workers" in out


def test_startup_takes_no_arguments(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def instrument(tmp_path):
                return 1
        """,
        "test_a.py": "def test_a(): pass\n",
    })
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "startup functions take no arguments" in out


def test_startup_runs_once_for_two_paths_under_one_conftest(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def thing():
                return 1
        """,
        "test_a.py": """
            def test_a(thing):
                assert thing == 1
        """,
        "test_b.py": """
            def test_b(thing):
                assert thing == 1
        """,
    })
    code, out = run_ok(tmp_path, "test_a.py", "test_b.py", "-n0")
    assert code == 0, out
    assert "2 passed" in out


def test_conftest_that_cannot_be_read(tmp_path):
    write(tmp_path, {"conftest.py": "import ok"})
    # chmod wouldn't stop the read on Windows, or for root.
    denied = mock.patch("ok._startup.open", create=True, side_effect=PermissionError("denied"))
    with denied, ok.raises(StartupFailed, match="couldn't read conftest.py: denied"):
        startup_conftests(str(tmp_path), [str(tmp_path)])


def test_startup_in_conftest_above_the_given_path(tmp_path):
    write(tmp_path, {
        "tests/conftest.py": """
            import ok

            @ok.startup
            def instrument():
                return {"channels": 4}
        """,
        "tests/sub/conftest.py": """
            import ok

            @ok.startup
            def deeper():
                return 1
        """,
        "tests/test_a.py": """
            def test_a(instrument):
                assert instrument["channels"] == 4
        """,
        "tests/sub/test_b.py": """
            def test_b(deeper):
                pass
        """,
    })
    code, out = run_ok(tmp_path, "tests", "-n0")
    assert code == 1, out
    assert "1 error, 1 passed" in out
    assert "startup function 'deeper'" in out and "didn't run" in out
    code, out = run_ok(tmp_path, "tests/sub", "-n0")  # now tests/sub/conftest.py covers the whole run
    assert "startup function 'deeper'" not in out
    assert "1 passed" in out


def test_teardown_error_after_run_is_reported(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def instrument():
                yield 1
                raise RuntimeError("left the output on")
        """,
        "test_a.py": "def test_a(instrument): assert instrument == 1\n",
    })
    code, out = run_ok(tmp_path, "-n2")
    assert code == 1, out
    assert "1 passed" in out and "RuntimeError: left the output on" in out


def test_only_if_needs_a_function():
    try:
        ok.only_if(True)
    except TypeError as e:
        assert "only_if takes a function" in str(e)
    else:
        raise AssertionError("expected TypeError")
