import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2"]


@ok.parametrize("mode", MODES)
def test_failed_checks_keep_the_test_running(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_many():
            a = 1
            with check:
                assert a > 2, "too small"
            with check("three"):
                assert a == 3
            with check:
                assert a in [2, 4]
            print("reached the end")

        def test_all_pass():
            with check:
                assert 1 == 1
            with check("in range"):
                assert 1 < 2 < 3
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "1 failed, 1 passed" in out
    assert "check failed: AssertionError: too small" in out
    assert "check failed: AssertionError: three" in out
    assert 'test_a.py:7 in test_many -> assert a > 2, "too small"' in out
    assert "test_a.py:9 in test_many -> assert a == 3" in out
    assert "test_a.py:11 in test_many -> assert a in [2, 4]" in out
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
            with check:
                assert 1 == 2, "soft"
            y = 5
            assert y == 6
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed: AssertionError: soft" in out
    assert "assert y == 6" in out
    assert out.index("1 failed check") < out.index("assert y == 6")


def test_check_fixture_is_the_same_object(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check as imported

        def test_fixture(check):
            assert check is imported
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 0, out
    assert "test_fixture PASSED" in out


def test_check_block_around_ok_raises(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        def test_raises():
            with check, ok.raises(ValueError) as r:
                raise ValueError("bad")
            assert str(r.value) == "bad"
            with check, ok.raises(KeyError):
                pass
            with check("wrong one"), ok.raises(KeyError):
                1 / 0
            print("reached the end")
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed: AssertionError: did not raise KeyError" in out
    assert "check failed: ZeroDivisionError: division by zero: wrong one" in out
    assert "2 failed checks" in out
    assert "reached the end" in out


def test_skip_passes_through_a_check_block(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        def test_skip_inside():
            with check:
                ok.skip("not here")
            with check:
                assert False, "never reached"

        def test_failed_then_skipped():
            with check:
                assert False, "broken"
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

        def compare():
            with check("from a thread"):
                assert 1 == 2

        def test_thread():
            t = threading.Thread(target=compare)
            t.start()
            t.join()

        async def test_async():
            with check("from async"):
                assert "a" == "b"
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "2 failed" in out
    assert "check failed: AssertionError: from a thread" in out
    assert "check failed: AssertionError: from async" in out


def test_checks_in_fixtures_count_and_dont_leak(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        @ok.fixture
        def thing():
            with check("in setup"):
                assert False
            yield 1
            with check("in teardown"):
                assert False

        def test_uses_fixture(thing):
            pass

        def test_after():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert code == 1
    assert "test_uses_fixture FAILED" in out
    assert "check failed: AssertionError: in setup" in out
    assert "check failed: AssertionError: in teardown" in out
    assert "2 failed checks" in out
    assert "test_after PASSED" in out


def test_long_lists_are_cut_short(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def test_many():
            for i in range(25):
                with check:
                    assert i == -1, f"number {i}"
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed: AssertionError: number 19\n" in out
    assert "number 20" not in out
    assert "... and 5 more" in out
    assert "25 failed checks" in out


def test_check_outside_a_test_is_an_ordinary_failure(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        with check:
            assert 1 == 2, "at import"

        def test_never():
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "check failed outside a test: AssertionError: at import" in out


def test_check_inside_a_hidden_helper_points_at_the_test(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        def positive(n):
            __tracebackhide__ = True
            with check("must be positive"):
                assert n > 0

        def test_values():
            positive(-1)
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "test_a.py:10 in test_values -> positive(-1)" in out, out


def test_a_local_whose_repr_fails_is_still_reported(tmp_path):
    write(tmp_path, {"test_a.py": """
        from ok import check

        class Broken:
            def __repr__(self):
                raise RuntimeError("no repr")

        def test_broken():
            thing = Broken()
            with check:
                assert thing is None
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "thing = <repr failed: RuntimeError('no repr')>" in out, out
