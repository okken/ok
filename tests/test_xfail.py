"""@ok.xfail: strict expected failures with a required reason."""

import importlib.util

import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2"]


@ok.parametrize("mode", MODES)
def test_expected_failure_and_unexpected_pass(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.xfail("bug 12")
        def test_known_bug():
            assert 1 == 2

        @ok.xfail("bug 13")
        def test_fixed_bug():
            pass

        def test_plain():
            pass
    """})
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 1, out
    assert "test_a.py::test_known_bug XFAIL (bug 12)" in out
    assert "test_a.py::test_fixed_bug FAILED" in out
    assert "[XPASS(strict)] expected to fail, but passed: bug 13" in out
    assert "1 failed, 1 passed, 1 xfailed" in out


def test_xfailed_alone_exits_zero(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.xfail("bug 12")
        def test_known_bug():
            raise RuntimeError("boom")
    """})
    code, out = run_ok(tmp_path, "-x")
    assert code == 0, out
    assert "1 xfailed" in out


def test_raises_narrows_the_expected_failure(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        @ok.xfail("parser bug", raises=KeyError)
        def test_right_error():
            {}["missing"]

        @ok.xfail("parser bug", raises=(KeyError, IndexError))
        def test_one_of_several():
            [][0]

        @ok.xfail("parser bug", raises=KeyError)
        def test_wrong_error():
            raise ValueError("other bug")

        @ok.xfail("parser bug", raises=KeyError)
        def test_check_only():
            check.equal(1, 2)
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1, out
    assert "test_right_error XFAIL" in out
    assert "test_one_of_several XFAIL" in out
    assert "[xfail] expected KeyError (parser bug), got ValueError" in out
    assert "ValueError: other bug" in out  # the real traceback is kept
    assert "got failed checks and no exception" in out
    assert "2 failed, 2 xfailed" in out


def test_condition_is_a_plain_bool(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.xfail("only broken off", condition=False)
        def test_off_passes():
            pass

        @ok.xfail("only broken off", condition=False)
        def test_off_fails():
            assert False

        @ok.xfail("broken here", condition=True)
        def test_on():
            assert False
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1, out
    assert "test_off_passes PASSED" in out
    assert "test_off_fails FAILED" in out
    assert "test_on XFAIL" in out


def test_failed_checks_are_the_expected_failure(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        @ok.xfail("rounding bug")
        def test_checks():
            check.equal(0.1 + 0.2, 0.3)
            check.equal(1, 1)
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_checks XFAIL (rounding bug)" in out


def test_setup_errors_and_skips_are_not_hidden(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def broken():
            raise RuntimeError("no database")

        @ok.xfail("bug 12")
        def test_setup_error(broken):
            assert False

        @ok.xfail("bug 12")
        def test_skipped():
            ok.skip("not today")
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1, out
    assert "test_setup_error ERROR" in out
    assert "RuntimeError: no database" in out
    assert "test_skipped SKIPPED (not today)" in out


def test_parametrized_cases_each_count(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.xfail("odd numbers are wrong")
        @ok.parametrize("n", [1, 3])
        def test_odd(n):
            assert n % 2 == 0

        @ok.parametrize("n", [1, 2])
        @ok.xfail("decorator order doesn't matter")
        def test_mixed(n):
            assert n % 2 == 0
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1, out
    assert "test_odd[1] XFAIL" in out and "test_odd[3] XFAIL" in out
    assert "test_mixed[1] XFAIL" in out
    assert "test_mixed[2] FAILED" in out


def test_async_test(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.xfail("async bug", raises=ZeroDivisionError)
        async def test_async():
            1 / 0
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_async XFAIL" in out


def bad_mark(**kwargs):
    try:
        ok.xfail(**kwargs)(lambda: None)
    except (TypeError, ValueError) as e:
        return str(e)
    return None


def test_mark_needs_a_reason():
    try:
        ok.xfail(lambda: None)
    except TypeError as e:
        assert 'use @ok.xfail("why it fails")' in str(e)
    else:
        raise AssertionError("bare @ok.xfail was accepted")
    assert "needs a reason" in bad_mark(reason="")
    assert "needs a reason" in bad_mark(reason="   ")


def test_mark_checks_its_arguments():
    assert "exception class" in bad_mark(reason="r", raises="KeyError")
    assert "exception class" in bad_mark(reason="r", raises=(KeyError, 3))
    assert "exception class" in bad_mark(reason="r", raises=())
    assert "not a string" in bad_mark(reason="r", condition="sys.platform == 'win32'")
    assert bad_mark(reason="r", raises=KeyError, condition=False) is None


def test_one_mark_per_test():
    def f():
        pass

    ok.xfail("first")(f)
    try:
        ok.xfail("second")(f)
    except ValueError as e:
        assert "already has @ok.xfail" in str(e)
    else:
        raise AssertionError("second mark was accepted")


def test_pytest_compat_keeps_each_marks_rules(tmp_path):
    if importlib.util.find_spec("pytest") is None:
        ok.skip("pytest is not installed")
    write(tmp_path, {"test_a.py": """
        import ok
        import pytest

        @pytest.mark.xfail(reason="pytest's default")
        def test_pytest_xpass():
            pass

        @ok.xfail("ok's own")
        def test_ok_xpass():
            pass

        @ok.xfail("ok's own")
        def test_ok_xfail():
            assert False

        @pytest.fixture
        def broken():
            raise RuntimeError("no database")

        @ok.xfail("ok's own")
        def test_ok_setup_error(broken):
            pass
    """})
    code, out = run_ok(tmp_path, "--pytest-compat", "-n0", "-v")
    assert code == 1, out
    assert "test_pytest_xpass XPASS" in out  # pytest's mark stays non-strict
    assert "test_ok_xpass FAILED" in out
    assert "test_ok_xfail XFAIL" in out
    assert "test_ok_setup_error ERROR" in out
