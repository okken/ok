import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2"]


@ok.parametrize("mode", MODES)
def test_raises_passes_and_gives_the_exception(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import re
        import ok

        def test_value():
            with ok.raises(ValueError) as r:
                int("x")
            assert isinstance(r.value, ValueError)

        def test_subclass_and_tuple():
            with ok.raises(LookupError):
                {}["k"]
            with ok.raises((KeyError, IndexError)):
                [][0]

        def test_match():
            with ok.raises(ValueError, match=r"inv.*lit"):
                int("x")
            with ok.raises(ValueError, match=re.compile("BAD", re.I)):
                raise ValueError("bad thing")
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 0, out
    assert "3 passed" in out


@ok.parametrize("mode", MODES)
def test_no_exception_fails_the_test_there(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        def test_quiet():
            x = 1
            with ok.raises(ValueError):
                x += 1
            print("not reached")
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "1 failed" in out
    assert "line 6, in test_quiet" in out
    assert "AssertionError: did not raise ValueError" in out
    assert "x = 2" in out
    assert "not reached" not in out


def test_no_exception_names_every_expected_class(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        def test_quiet():
            with ok.raises((KeyError, IndexError)):
                pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "did not raise KeyError or IndexError" in out


def test_a_different_exception_passes_through(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        def test_other():
            with ok.raises(KeyError):
                1 / 0
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "ZeroDivisionError: division by zero" in out
    assert "line 6, in test_other" in out


def test_match_that_misses_fails(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        def test_words():
            with ok.raises(ValueError, match="^nope"):
                raise ValueError("bad")
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "AssertionError: ValueError: 'bad' does not match '^nope'" in out


def test_raises_is_not_a_soft_check(tmp_path):
    # Inside a check block, ok.raises' failure is recorded as a failed check
    # like any other AssertionError; outside one, it ends the test.
    write(tmp_path, {"test_a.py": """
        import ok
        from ok import check

        def test_soft_then_hard():
            with check:
                with ok.raises(ValueError):
                    pass
            print("after the check block")
            with ok.raises(ValueError):
                pass
            print("not reached")
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "after the check block" in out
    assert "not reached" not in out


def test_bad_arguments():
    for bad in ("ValueError", (), (ValueError, "x"), 3):
        try:
            ok.raises(bad)
        except TypeError as e:
            assert "ok.raises() needs exception classes" in str(e)
        else:
            raise AssertionError(f"expected TypeError for {bad!r}")
    try:
        ok.raises(ValueError, match=3)
    except TypeError as e:
        assert "match=" in str(e)
    else:
        raise AssertionError("expected TypeError for match=3")


def test_raises_works_directly():
    with ok.raises(ZeroDivisionError) as r:
        1 / 0
    assert type(r.value) is ZeroDivisionError
    try:
        with ok.raises(ZeroDivisionError):
            pass
    except AssertionError as e:
        assert str(e) == "did not raise ZeroDivisionError"
    else:
        raise AssertionError("ok.raises let a quiet block pass")
