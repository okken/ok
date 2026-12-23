import ok

from helpers import run_ok, write

MODES = ["-n0", "-n2"]


@ok.parametrize("mode", MODES)
def test_pass_fail_skip_and_exit_codes(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        def test_pass():
            pass

        def test_fail():
            x = 3
            assert x == 4

        def test_skip():
            ok.skip("later")
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1
    assert "1 failed, 1 passed, 1 skipped" in out
    assert "x = 3" in out  # locals of the failing test are shown


@ok.parametrize("mode", MODES)
def test_all_passing_exits_zero(tmp_path, mode):
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    code, out = run_ok(tmp_path, mode)
    assert code == 0, out


def test_no_tests_exits_five(tmp_path):
    code, out = run_ok(tmp_path)
    assert code == 5
    assert "no tests ran" in out


@ok.parametrize("mode", MODES)
def test_fixture_scopes_and_teardown(tmp_path, mode):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.fixture(scope="session")
            def log(tmp_path_factory=None):
                events = []
                yield events

            @ok.fixture
            def item(log):
                log.append("setup")
                yield "thing"
                log.append("teardown")
        """,
        "test_a.py": """
            def test_one(item, log):
                assert item == "thing"
                assert log[-1] == "setup"

            def test_two(item, log):
                assert log.count("teardown") == log.count("setup") - 1
        """,
    })
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out


def test_nested_conftest_overrides(tmp_path):
    write(tmp_path, {
        "conftest.py": "import ok\n\n@ok.fixture\ndef color():\n    return 'red'\n",
        "test_top.py": "def test_top(color):\n    assert color == 'red'\n",
        "inner/conftest.py": "import ok\n\n@ok.fixture\ndef color():\n    return 'blue'\n",
        "inner/test_inner.py": "def test_inner(color):\n    assert color == 'blue'\n",
    })
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out


def test_missing_fixture_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a(nope):\n    pass\n"})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "fixture 'nope' not found" in out


def test_scope_mismatch_is_an_error(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def small():
            return 1

        @ok.fixture(scope="session")
        def big(small):
            return small

        def test_a(big):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "session-scoped fixture 'big' cannot use function-scoped fixture 'small'" in out


def test_import_error_reported_per_test(tmp_path):
    write(tmp_path, {"test_a.py": "import not_a_module\n\ndef test_a(): pass\n\ndef test_b(): pass\n"})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "2 error" in out
    assert "ModuleNotFoundError" in out


def test_syntax_error_reported(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a(:\n"})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "SyntaxError" in out


@ok.parametrize("mode", MODES)
def test_parametrize_cross_product(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.parametrize("x", [1, 2])
        @ok.parametrize("y", ["a", "b"])
        def test_xy(x, y):
            pass
    """})
    code, out = run_ok(tmp_path, mode, "-v")
    assert code == 0, out
    for case in ["1-a", "1-b", "2-a", "2-b"]:
        assert f"test_xy[{case}] PASSED" in out


def test_exitfirst_stops_early(tmp_path):
    body = "def test_fail():\n    assert False\n" + "".join(f"def test_{i}(): pass\n" for i in range(50))
    write(tmp_path, {"test_a.py": body})
    code, out = run_ok(tmp_path, "-n0", "-x")
    assert code == 1
    assert "1 failed in" in out


def test_worker_crash_is_reported_and_run_continues(tmp_path):
    write(tmp_path, {"test_a.py": """
        import os

        def test_crash():
            os._exit(3)

        def test_after_1(): pass
        def test_after_2(): pass
        def test_after_3(): pass
    """})
    code, out = run_ok(tmp_path, "-n1")
    assert code == 1
    assert "died (exit code 3)" in out
    assert "3 passed" in out


def test_teardown_error_is_reported(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.fixture
        def broken():
            yield 1
            raise RuntimeError("teardown boom")

        def test_a(broken):
            pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1
    assert "teardown boom" in out


def test_module_fixture_runs_once_per_module_with_workers(tmp_path):
    fixture = (
        "import ok, os\n\n"
        "@ok.fixture(scope='module')\n"
        "def counted():\n"
        "    with open(os.path.join(os.path.dirname(__file__), 'count.txt'), 'a') as f:\n"
        "        f.write(os.path.basename(__file__) + '\\n')\n"
        "    return 1\n"
    )
    body = fixture + "".join(f"\ndef test_{i}(counted): pass\n" for i in range(20))
    write(tmp_path, {f"test_{m}.py": body for m in "abcd"})
    code, out = run_ok(tmp_path, "-n4")
    assert code == 0, out
    assert sorted((tmp_path / "count.txt").read_text().split()) == ["test_a.py", "test_b.py", "test_c.py", "test_d.py"]


def test_crash_inside_a_kept_together_file_runs_the_rest_of_it(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok, os

        @ok.fixture(scope="module")
        def thing():
            return 1

        def test_before(thing): pass

        def test_crash(thing):
            os._exit(3)

        def test_after_1(thing): pass
        def test_after_2(thing): pass
    """})
    code, out = run_ok(tmp_path, "-n1")
    assert code == 1
    assert "died (exit code 3)" in out
    assert "3 passed" in out
