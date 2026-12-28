import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2"]


@ok.parametrize("mode", MODES)
def test_failed_checks_keep_the_test_running(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_many():
            a = 1
            check.greater(a, 2)
            check.equal(a, 3, "three")
            check.is_in(a, [2, 4])
            print("reached the end")

        def test_all_pass():
            assert check.equal(1, 1)
            assert check.between(2, 1, 3)
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "1 failed, 1 passed" in out
    assert "check failed: 1 > 2" in out
    assert "check failed: 1 == 3: three" in out
    assert "check failed: 1 in [2, 4]" in out
    assert "test_a.py:6 in test_many -> check.greater(a, 2)" in out
    assert "3 failed checks" in out
    assert "reached the end" in out  # the test ran to the end


@ok.parametrize("mode", MODES)
def test_check_block_shows_line_and_locals(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_block():
            x = 3
            with check:
                assert x == 4
            with check("parsing"):
                int("nope")
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "test_a.py:7 in test_block -> assert x == 4" in out
    assert "x = 3" in out
    assert "ValueError: invalid literal" in out
    assert ": parsing" in out
    assert "2 failed checks" in out


def test_checks_and_a_hard_failure_are_both_shown(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_both():
            check.equal(1, 2)
            y = 5
            assert y == 6
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed: 1 == 2" in out
    assert "assert y == 6" in out
    assert out.index("1 failed check") < out.index("assert y == 6")


def test_check_fixture_raises_and_func(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check as imported

        @imported.func
        def is_four(n):
            assert n == 4

        def test_fixture_is_the_same_object(check):
            assert check is imported

        def test_raises(check):
            with check.raises(ValueError) as r:
                raise ValueError("bad")
            assert str(r.value) == "bad"
            with check.raises(KeyError):
                pass
            with check.raises(KeyError, "wrong one"):
                1 / 0

        def test_func(check):
            assert is_four(4) is True
            assert check.any_failures() is False
            assert is_four(1) is False
            assert check.any_failures() is True
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1
    assert "test_fixture_is_the_same_object PASSED" in out
    assert "check failed: did not raise KeyError" in out
    assert "expected KeyError, got ZeroDivisionError: division by zero: wrong one" in out
    assert "test_a.py:6 in is_four -> assert n == 4" in out
    assert "n = 1" in out


def test_skip_passes_through_a_check_block(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        def test_skip_inside():
            with check:
                ok.skip("not here")
            check.fail("never reached")

        def test_failed_then_skipped():
            check.fail("broken")
            ok.skip("later")
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1
    assert "test_skip_inside SKIPPED (not here)" in out
    assert "never reached" not in out
    # a failed check is not wiped out by a later skip
    assert "test_failed_then_skipped FAILED" in out
    assert "[skipped after failed checks] later" in out


@ok.parametrize("mode", MODES)
def test_checks_from_threads_and_async_tests_count(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import threading
        from ok import check

        def test_thread():
            t = threading.Thread(target=check.equal, args=(1, 2, "from a thread"))
            t.start()
            t.join()

        async def test_async():
            check.equal("a", "b")
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "2 failed" in out
    assert "1 == 2: from a thread" in out
    assert "'a' == 'b'" in out


def test_checks_in_fixtures_count_and_dont_leak(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        @ok.fixture
        def thing():
            check.equal("setup", "x")
            yield 1
            check.equal("teardown", "y")

        def test_uses_fixture(thing):
            pass

        def test_after():
            assert not check.any_failures()
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1
    assert "test_uses_fixture FAILED" in out
    assert "'setup' == 'x'" in out
    assert "'teardown' == 'y'" in out
    assert "test_after PASSED" in out


def test_long_lists_are_cut_short(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_many():
            for i in range(25):
                check.equal(i, -1)
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed: 19 == -1" in out
    assert "check failed: 20 == -1" not in out
    assert "... and 5 more" in out
    assert "25 failed checks" in out


def test_check_outside_a_test_is_an_ordinary_failure(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        check.equal(1, 2)

        def test_never():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed outside a test: 1 == 2" in out


def test_raises_needs_exception_classes():
    try:
        ok.check.raises("ValueError")
    except TypeError as e:
        assert "exception classes" in str(e)
    else:
        raise AssertionError("expected TypeError")


# Every helper, called so it passes and so it fails: (passing call, failing
# call, what the failure says).
HELPERS = [
    ("equal(1, 1)", "equal(1, 2)", "1 == 2"),
    ("not_equal(1, 2)", "not_equal(1, 1)", "1 != 1"),
    ("is_(None, None)", "is_(1, None)", "1 is None"),
    ("is_not(1, None)", "is_not(None, None)", "None is not None"),
    ("is_true([0])", "is_true([])", "bool([]) is True"),
    ("is_false('')", "is_false('x')", "bool('x') is False"),
    ("is_none(None)", "is_none(0)", "0 is None"),
    ("is_not_none(0)", "is_not_none(None)", "None is not None"),
    ("is_in(1, [1])", "is_in(3, [1])", "3 in [1]"),
    ("is_not_in(3, [1])", "is_not_in(1, [1])", "1 not in [1]"),
    ("is_instance(1, int)", "is_instance('a', int)", "isinstance('a', <class 'int'>)"),
    ("is_not_instance('a', int)", "is_not_instance(1, int)", "not isinstance(1, <class 'int'>)"),
    ("almost_equal(0.1 + 0.2, 0.3)", "almost_equal(1.0, 1.1)", "1.0 == 1.1 within rel=1e-06, abs=1e-12"),
    ("almost_equal(1.0, 1.05, rel=0.1)", "almost_equal(1.0, 1.5, abs=0.1)", "1.0 == 1.5 within rel=1e-06, abs=0.1"),
    ("not_almost_equal(1.0, 1.1)", "not_almost_equal(0.1 + 0.2, 0.3)", "0.30000000000000004 != 0.3 within"),
    ("greater(2, 1)", "greater(1, 1)", "1 > 1"),
    ("greater_equal(1, 1)", "greater_equal(0, 1)", "0 >= 1"),
    ("less(1, 2)", "less(1, 1)", "1 < 1"),
    ("less_equal(1, 1)", "less_equal(2, 1)", "2 <= 1"),
    ("between(2, 1, 3)", "between(1, 1, 3)", "1 < 1 < 3"),
    ("between(1, 1, 3, ge=True)", "between(3, 1, 3, ge=True)", "1 <= 3 < 3"),
    ("between(3, 1, 3, le=True)", "between(4, 1, 3, ge=True, le=True)", "1 <= 4 <= 3"),
]


def test_every_helper_passes_and_fails(tmp_path):
    lines = ["from ok import check\n"]
    for i, (good, bad, _) in enumerate(HELPERS):
        lines.append(f"def test_{i}():\n    assert check.{good} is True\n    assert check.{bad} is False\n")
    lines.append("def test_message():\n    check.equal(1, 2, 'why')\n")
    write(tmp_path, {"test_a.py": "\n".join(lines)})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert f"{len(HELPERS) + 1} failed" in out, out
    for i, (_, bad, said) in enumerate(HELPERS):
        assert f"check failed: {said}" in out, (bad, said)
    assert "check failed: 1 == 2: why" in out
