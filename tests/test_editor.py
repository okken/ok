"""Test ids, ``--collect-only`` and ``--json``: what an editor integration drives ok with."""

import json
import os
import subprocess
import sys
from unittest import mock

import ok
from ok.cli import _exit_now

from helpers import clean_env, run_ok, write

MODES = ["-n0", "-n2"]

SUITE = {
    "conftest.py": """
        import ok

        @ok.fixture
        @ok.parametrize("dialect", ["sqlite", "pg"])
        def db(dialect):
            return dialect
    """,
    "test_a.py": """
        import os
        import ok
        from ok import check

        def test_pass():
            print("hello")

        def test_fail():
            x = 3
            assert x == 4

        @ok.parametrize("n", [1, 2, ok.param(3, id="three", xfail="bug 3")])
        def test_n(db, n):
            assert n < 3

        @ok.only_if(lambda n: n > 1, reason="too small")
        @ok.parametrize("n", [1, 2])
        def test_cond(n):
            pass

        def test_checks():
            with check:
                assert 1 == 2, "soft"
            assert 0, "boom"
    """,
}


def ok_json(directory, *args):
    """(exit code, events, stderr) for ``ok --json ...``."""
    proc = subprocess.run(
        [sys.executable, "-m", "ok", "--json", *args],
        cwd=directory, capture_output=True, text=True, timeout=60,
        env=clean_env(),
    )
    events = [json.loads(line) for line in proc.stdout.splitlines()]
    return proc.returncode, events, proc.stderr


def by_event(events, name):
    return [e for e in events if e["event"] == name]


def test_split_nodeid():
    from ok.discover import split_nodeid

    assert split_nodeid("a/test_x.py") == ("a/test_x.py", None, None)
    assert split_nodeid("a/test_x.py::test_y") == ("a/test_x.py", "test_y", None)
    assert split_nodeid("a/test_x.py::test_y[1-b]") == ("a/test_x.py", "test_y", "1-b")
    assert split_nodeid("t.py::test_y[a::b[c]]") == ("t.py", "test_y", "a::b[c]")


def test_collect_only_text(tmp_path):
    write(tmp_path, SUITE)
    code, out = run_ok(tmp_path, "--collect-only")
    assert code == 0, out
    assert "test_a.py::test_n[pg-three] (xfail: bug 3)" in out
    assert "test_a.py::test_cond[1] (deselected: too small)" in out
    assert "11 tests collected" in out
    assert "hello" not in out  # nothing ran


def test_collect_json(tmp_path):
    write(tmp_path, SUITE)
    code, events, err = ok_json(tmp_path, "--co")
    assert code == 0, err
    assert events[0]["event"] == "start" and events[0]["mode"] == "collect"
    assert events[0]["format"] == 1 and os.path.realpath(events[0]["root"]) == os.path.realpath(tmp_path)
    tests = {e["id"]: e for e in by_event(events, "collected")}
    assert len(tests) == 11
    n = tests["test_a.py::test_n[sqlite-three]"]
    assert n["test"] == "test_a.py::test_n" and n["case"] == "sqlite-three" and n["name"] == "test_n"
    assert n["path"] == "test_a.py" and n["line"] == 14 and n["xfail"] == "bug 3"
    assert tests["test_a.py::test_pass"]["case"] is None
    assert tests["test_a.py::test_cond[1]"]["deselected"] == "too small"
    assert tests["test_a.py::test_cond[2]"]["deselected"] is None
    assert events[-1] == {**events[-1], "event": "finish", "collected": 11, "errors": 0, "exit_code": 0}


def test_collect_reports_files_that_fail_to_import(tmp_path):
    write(tmp_path, {
        "test_good.py": "def test_ok(): pass\n",
        "test_bad.py": "import nope_not_a_module\n\ndef test_x(): pass\n",
    })
    code, events, _ = ok_json(tmp_path, "--co")
    assert code == 1
    assert [e["id"] for e in by_event(events, "collected")] == ["test_good.py::test_ok"]
    (error,) = by_event(events, "error")
    assert error["id"] == "test_bad.py::test_x"
    assert "ModuleNotFoundError" in error["message"]
    assert events[-1]["errors"] == 1


def test_collect_runs_startup_for_conditions(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def scope():
                print("asking the instrument")
                return {"channels": 2}
        """,
        "test_ch.py": """
            import ok

            @ok.parametrize("ch", [1, 2, 3])
            @ok.only_if(lambda scope, ch: ch <= scope["channels"], reason="no such channel")
            def test_ch(ch, scope):
                pass
        """,
    })
    code, events, err = ok_json(tmp_path, "--co")
    assert code == 0, err
    got = {e["case"]: e["deselected"] for e in by_event(events, "collected")}
    assert got == {"1": None, "2": None, "3": "no such channel"}
    assert "asking the instrument" in err  # stdout of startup code goes to stderr, not the stream


@ok.parametrize("mode", MODES)
def test_run_json(tmp_path, mode):
    write(tmp_path, SUITE)
    code, events, err = ok_json(tmp_path, mode)
    assert code == 1, err
    assert events[0]["event"] == "start" and events[0]["mode"] == "run"
    results = {e["id"]: e for e in by_event(events, "result")}
    started = [e["id"] for e in by_event(events, "started")]
    assert set(results) == {e["id"] for e in ok_json(tmp_path, "--co")[1] if e["event"] == "collected"}
    # every test that ran was started first; a deselected case isn't started
    assert set(started) == set(results) - {"test_a.py::test_cond[1]"}
    for e in events:
        if e["event"] == "result" and e["id"] in started:
            assert events.index(e) > started.index(e["id"])

    passed = results["test_a.py::test_pass"]
    assert passed["outcome"] == "passed" and passed["output"] == "hello\n" and passed["failures"] == []
    assert passed["duration"] >= 0 and passed["worker"]

    failed = results["test_a.py::test_fail"]
    assert failed["outcome"] == "failed"
    assert failed["failures"] == [{"message": "AssertionError\nlocals:\n    x = 3", "path": "test_a.py", "line": 11}]
    assert "File" in failed["details"] and "File" not in failed["message"]

    checks = results["test_a.py::test_checks"]
    assert [(f["message"], f["line"]) for f in checks["failures"]] == [
        ("check failed: AssertionError: soft", 24), ("AssertionError: boom", 25),
    ]
    assert results["test_a.py::test_n[pg-three]"]["outcome"] == "xfailed"
    assert results["test_a.py::test_n[pg-three]"]["message"] == "bug 3"
    assert results["test_a.py::test_cond[1]"] == {
        **results["test_a.py::test_cond[1]"], "outcome": "deselected", "message": "too small", "case": "1",
    }
    finish = events[-1]
    assert finish["event"] == "finish" and finish["exit_code"] == 1
    assert finish["counts"] == {"passed": 6, "failed": 2, "xfailed": 2, "deselected": 1}


@ok.parametrize("mode", MODES)
def test_collected_ids_run_back_exactly(tmp_path, mode):
    write(tmp_path, SUITE)
    _, events, _ = ok_json(tmp_path, "--co")
    picked = ["test_a.py::test_n[pg-1]", "test_a.py::test_n[sqlite-three]", "test_a.py::test_pass"]
    assert set(picked) <= {e["id"] for e in events if e["event"] == "collected"}
    code, events, err = ok_json(tmp_path, mode, *picked)
    assert code == 0, err
    assert sorted(e["id"] for e in by_event(events, "result")) == sorted(picked)


@ok.parametrize("mode", MODES)
def test_ids_from_a_file(tmp_path, mode):
    write(tmp_path, SUITE)
    (tmp_path / "ids.txt").write_text("test_a.py::test_n[pg-2]\ntest_a.py::test_cond\n")
    code, out = run_ok(tmp_path, mode, "-v", "@ids.txt")
    assert code == 0, out
    assert "2 passed, 1 deselected" in out


@ok.parametrize("mode", MODES)
def test_ids_that_match_nothing_are_errors(tmp_path, mode):
    write(tmp_path, SUITE)
    code, out = run_ok(
        tmp_path, mode, "test_a.py::test_nope", "test_a.py::test_pass[1]", "test_a.py::test_n[sqlite-9]",
    )
    assert code == 1
    assert "3 errors" in out
    assert "test_a.py has no test named 'test_nope'" in out
    assert "isn't parametrized, so it has no case [1]" in out
    assert "has no case [sqlite-9]; its cases are: sqlite-1, sqlite-2, sqlite-three" in out


def test_a_plain_path_wins_over_ids_in_it(tmp_path):
    write(tmp_path, SUITE)
    code, out = run_ok(tmp_path, "-n0", "test_a.py::test_pass", "test_a.py")
    assert "2 failed, 6 passed" in out


def test_ids_in_a_file_with_module_fixtures(tmp_path):
    write(tmp_path, {"test_m.py": """
        import ok

        @ok.fixture(scope="module")
        def thing():
            return 1

        def test_a(thing): pass
        def test_b(thing): pass
        def test_c(thing): pass
    """})
    code, out = run_ok(tmp_path, "-n2", "-v", "test_m.py::test_a", "test_m.py::test_c")
    assert code == 0, out
    assert "test_a PASSED" in out and "test_c PASSED" in out and "test_b" not in out


@ok.parametrize("mode", MODES)
def test_json_stream_survives_raw_stdout(tmp_path, mode):
    write(tmp_path, {"test_raw.py": """
        import os
        import subprocess
        import sys

        def test_raw():
            os.write(1, b"raw bytes on fd 1\\n")
            subprocess.run([sys.executable, "-c", "print('from a subprocess')"])
            print("plain print, not captured with -s")
    """})
    code, events, err = ok_json(tmp_path, mode, "-s")
    assert code == 0, err
    assert [e["outcome"] for e in by_event(events, "result")] == ["passed"]
    assert "raw bytes on fd 1" in err and "from a subprocess" in err and "plain print" in err


def test_json_reports_startup_failures(tmp_path):
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.startup
            def instrument():
                raise RuntimeError("not plugged in")
        """,
        "test_x.py": "def test_x(): pass\n",
    })
    code, events, _ = ok_json(tmp_path)
    assert code == 1
    (error,) = by_event(events, "error")
    assert error["id"] is None and "not plugged in" in error["message"]
    assert by_event(events, "result") == []


def test_message_drops_frames_and_carets():
    from ok.jsonreport import _message

    text = "\n".join([
        "[call]",
        '  File "/x/test_a.py", line 3, in test_a',
        "    assert f(1) == 2",
        "           ~^^^",
        "AssertionError: assert 1 == 2",
        " +  where 1 = f(1)",
    ])
    assert _message(text) == "AssertionError: assert 1 == 2\n +  where 1 = f(1)"


def test_ids_refused_in_compat_mode(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    code, out = run_ok(tmp_path, "--pytest-compat", "test_a.py::test_a")
    assert code == 4 and "don't work with --pytest-compat" in out


STARTUP_SUITE = {
    "conftest.py": """
        import ok

        @ok.startup
        def scope():
            print("asking the instrument")
            return {"channels": 2}

        @ok.fixture
        @ok.only_if(lambda scope: scope["channels"] > 3, reason="needs 4 channels")
        def wide(scope):
            return scope
    """,
    "test_ch.py": """
        import ok

        @ok.parametrize("ch", [1, 2, 3])
        @ok.only_if(lambda scope, ch: ch <= scope["channels"], reason="no such channel")
        def test_ch(ch, scope):
            pass

        @ok.parametrize("n", [1, 2])
        @ok.only_if(lambda n: n > 1, reason="too small")
        def test_small(n):
            pass

        def test_wide(wide):
            pass
    """,
}


def test_collect_without_startup(tmp_path):
    write(tmp_path, STARTUP_SUITE)
    code, events, err = ok_json(tmp_path, "--co", "--no-startup")
    assert code == 0, err
    assert "asking the instrument" not in err
    got = {e["id"]: (e["deselected"], e["unchecked"]) for e in by_event(events, "collected")}
    assert got == {
        "test_ch.py::test_ch[1]": (None, ["no such channel"]),
        "test_ch.py::test_ch[2]": (None, ["no such channel"]),
        "test_ch.py::test_ch[3]": (None, ["no such channel"]),
        "test_ch.py::test_small[1]": ("too small", []),  # takes only a parametrize value: still checked
        "test_ch.py::test_small[2]": (None, []),
        "test_ch.py::test_wide": (None, ["fixture wide: needs 4 channels"]),
    }
    code, out = run_ok(tmp_path, "--co", "--no-startup")
    assert "test_ch.py::test_ch[3] (only_if not checked: no such channel)" in out


def test_no_startup_is_only_for_listing(tmp_path):
    write(tmp_path, STARTUP_SUITE)
    code, out = run_ok(tmp_path, "--no-startup")
    assert code == 4 and "--no-startup only works with --collect-only" in out


@ok.parametrize("mode", MODES)
def test_running_ids_that_get_deselected(tmp_path, mode):
    """An editor lists without startup, then runs ids that startup turns out to rule out."""
    write(tmp_path, STARTUP_SUITE)
    ids = ["test_ch.py::test_ch[3]", "test_ch.py::test_wide", "test_ch.py::test_small[1]"]
    code, out = run_ok(tmp_path, mode, *ids)
    assert code == 0, out
    assert "3 deselected" in out
    assert "test_ch.py::test_ch[3] DESELECTED (no such channel)" in out
    assert "test_ch.py::test_wide DESELECTED (fixture wide: needs 4 channels)" in out
    assert "test_ch.py::test_small[1] DESELECTED (too small)" in out

    code, events, err = ok_json(tmp_path, mode, *ids)
    assert code == 0, err
    results = {e["id"]: (e["outcome"], e["message"]) for e in by_event(events, "result")}
    assert results == {
        "test_ch.py::test_ch[3]": ("deselected", "no such channel"),
        "test_ch.py::test_wide": ("deselected", "fixture wide: needs 4 channels"),
        "test_ch.py::test_small[1]": ("deselected", "too small"),
    }
    assert by_event(events, "started") == [] and by_event(events, "error") == []
    assert events[-1]["exit_code"] == 0

    # mixed with a test that runs, the run passes and both are reported
    code, out = run_ok(tmp_path, mode, "test_ch.py::test_ch[1]", "test_ch.py::test_ch[3]")
    assert code == 0 and "1 passed, 1 deselected" in out


def test_a_plain_run_where_everything_is_deselected_still_exits_five(tmp_path):
    write(tmp_path, {"test_x.py": """
        import ok

        @ok.only_if(lambda: False, reason="never")
        def test_x():
            pass
    """})
    code, out = run_ok(tmp_path)
    assert code == 5, out
    code, out = run_ok(tmp_path, "test_x.py::test_x")
    assert code == 0, out


# --- the listing cache ------------------------------------------------------

CACHED_SUITE = {
    "helpers.py": "VALUES = [1, 2]\n",
    "conftest.py": """
        import ok

        @ok.fixture
        def thing():
            return 1
    """,
    "test_c.py": """
        import os
        import ok
        from helpers import VALUES

        with open(os.path.join(os.path.dirname(__file__), "imports.log"), "a") as f:
            f.write("test_c\\n")

        @ok.parametrize("n", VALUES)
        def test_n(n, thing):
            pass

        def test_plain():
            pass
    """,
}


def imports(tmp_path):
    log = tmp_path / "imports.log"
    return log.read_text().count("test_c") if log.exists() else 0


def listed(tmp_path, *args):
    code, events, err = ok_json(tmp_path, "--co", "--no-startup", *args)
    assert by_event(events, "finish"), err
    return code, events


def test_listing_cache_skips_unchanged_files(tmp_path):
    write(tmp_path, CACHED_SUITE)
    first = [e for e in listed(tmp_path)[1] if e["event"] == "collected"]
    assert imports(tmp_path) == 1
    assert list((tmp_path / "__pycache__").glob("test_c.ok-list*.json"))
    again = [e for e in listed(tmp_path)[1] if e["event"] == "collected"]
    assert imports(tmp_path) == 1  # read from the cache, not imported
    assert again == first
    # plain --collect-only (no startup functions here) uses it too
    code, out = run_ok(tmp_path, "--co")
    assert code == 0 and "3 tests collected" in out and imports(tmp_path) == 1


def test_listing_cache_notices_changes(tmp_path):
    write(tmp_path, CACHED_SUITE)
    listed(tmp_path)
    # the test file itself
    path = tmp_path / "test_c.py"
    path.write_text(path.read_text() + "\ndef test_new():\n    pass\n")
    ids = [e["id"] for e in listed(tmp_path)[1] if e["event"] == "collected"]
    assert "test_c.py::test_new" in ids and imports(tmp_path) == 2
    # a helper module the test file imports
    (tmp_path / "helpers.py").write_text("VALUES = [1, 2, 3]\n")
    ids = [e["id"] for e in listed(tmp_path)[1] if e["event"] == "collected"]
    assert "test_c.py::test_n[3]" in ids and imports(tmp_path) == 3
    # a conftest.py above it
    (tmp_path / "conftest.py").write_text("import ok\n\n@ok.fixture\ndef thing():\n    return 2\n")
    listed(tmp_path)
    assert imports(tmp_path) == 4
    listed(tmp_path)
    assert imports(tmp_path) == 4


def test_ids_and_keyword_work_from_the_cache(tmp_path):
    write(tmp_path, CACHED_SUITE)
    listed(tmp_path)
    code, events = listed(
        tmp_path, "test_c.py::test_n[2]", "test_c.py::test_n[9]", "test_c.py::test_gone",
    )
    assert imports(tmp_path) == 1
    assert [e["id"] for e in by_event(events, "collected")] == ["test_c.py::test_n[2]"]
    errors = {e["id"]: e["message"] for e in by_event(events, "error")}
    assert "has no case [9]; its cases are: 1, 2" in errors["test_c.py::test_n[9]"]
    assert "has no test named 'test_gone'" in errors["test_c.py::test_gone"]
    code, events = listed(tmp_path, "-k", "plain")
    assert [e["id"] for e in by_event(events, "collected")] == ["test_c.py::test_plain"]


def test_files_with_errors_are_not_cached(tmp_path):
    write(tmp_path, {"test_bad.py": "import not_yet_written\n\ndef test_x():\n    pass\n"})
    code, events = listed(tmp_path)
    assert code == 1 and by_event(events, "error")
    write(tmp_path, {"not_yet_written.py": ""})
    code, events = listed(tmp_path)
    assert code == 0 and [e["id"] for e in by_event(events, "collected")] == ["test_bad.py::test_x"]


def test_no_cache_when_startup_values_are_in_play(tmp_path):
    write(tmp_path, {**CACHED_SUITE, "conftest.py": """
        import ok

        @ok.startup
        def channels():
            return 2

        @ok.fixture
        def thing():
            return 1
    """})
    listed(tmp_path)
    listed(tmp_path)
    assert imports(tmp_path) == 1  # --no-startup: cached
    run_ok(tmp_path, "--co")
    run_ok(tmp_path, "--co")
    assert imports(tmp_path) == 3  # startup ran: imported each time


def test_no_cache_files_with_dont_write_bytecode(tmp_path):
    write(tmp_path, CACHED_SUITE)
    proc = subprocess.run(
        [sys.executable, "-m", "ok", "--co", "--no-startup"], cwd=tmp_path, capture_output=True, text=True,
        timeout=60, env=clean_env(PYTHONDONTWRITEBYTECODE="1"),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not list(tmp_path.rglob("*.ok-list*.json"))


def test_listing_a_file_that_exits(tmp_path):
    write(tmp_path, {"test_a.py": "import sys\nsys.exit(0)\ndef test_a(): pass\n", "test_b.py": "def test_b(): pass\n"})
    code, out = run_ok(tmp_path, "--collect-only")
    assert code == 1, out
    assert "SystemExit: 0" in out
    assert "test_b.py::test_b" in out


def test_listing_a_file_that_is_interrupted(tmp_path):
    write(tmp_path, {"test_a.py": "raise KeyboardInterrupt\ndef test_a(): pass\n"})
    code, out = run_ok(tmp_path, "--collect-only")
    assert code != 0, out
    assert "KeyboardInterrupt" in out


def test_ids_with_the_whole_test_or_one_case(tmp_path):
    write(tmp_path, SUITE)
    # A test asked for whole stays whole, whatever case ids name it too.
    ids = ["test_a.py::test_n", "test_a.py::test_n[pg-1]", "test_a.py::test_pass"]
    code, events, err = ok_json(tmp_path, "--co", *ids)
    assert code == 0, err
    names = [e["id"] for e in by_event(events, "collected")]
    assert len([n for n in names if n.startswith("test_a.py::test_n[")]) == 6, names
    code, events, err = ok_json(tmp_path, "--co", "-k", "pass", *ids)
    assert [e["id"] for e in by_event(events, "collected")] == ["test_a.py::test_pass"]


def test_listing_a_condition_that_fails(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.only_if(lambda: 1 / 0)
        def test_a(): pass
    """})
    code, events, err = ok_json(tmp_path, "--co")
    assert code == 1, err
    (error,) = by_event(events, "error")
    assert error["id"] == "test_a.py::test_a" and "ZeroDivisionError" in error["message"]


def test_listing_json_reports_a_failed_startup(tmp_path):
    write(tmp_path, {
        "conftest.py": "import ok\n\n@ok.startup\ndef broken():\n    raise ValueError('no instrument')\n",
        "test_a.py": "def test_a(): pass\n",
    })
    code, events, err = ok_json(tmp_path, "--co")
    assert code == 1, err
    (error,) = by_event(events, "error")
    assert error["id"] is None and "no instrument" in error["message"]


def test_json_says_where_checks_and_errors_are(tmp_path):
    write(tmp_path, {
        "helper.py": "def boom():\n    raise ValueError('in a helper')\n",
        "test_a.py": """
            import ok
            from helper import boom

            def test_only_checks():
                with ok.check("soft"):
                    assert 1 == 2

            def test_in_a_helper():
                boom()

            def test_missing_fixture(nope):
                pass
        """,
        "conftest.py": "import ok\nfrom helper import boom\n\n@ok.fixture\ndef broken():\n    boom()\n",
        "test_b.py": "def test_in_a_fixture(broken): pass\n",
    })
    code, events, err = ok_json(tmp_path, "-n0")
    assert code == 1, err
    failures = {e["name"]: e["failures"] for e in by_event(events, "result")}
    assert len(failures["test_only_checks"]) == 1  # no second entry for an exception there wasn't
    # The deepest frame in the test's own file, else the deepest one there is.
    assert [(f["path"], f["line"]) for f in failures["test_in_a_helper"]] == [("test_a.py", 10)]
    assert [(f["path"], f["line"]) for f in failures["test_in_a_fixture"]] == [("helper.py", 2)]
    assert [(f["path"], f["line"]) for f in failures["test_missing_fixture"]] == [(None, None)]


def test_listing_works_where_the_cache_cannot_be_written(tmp_path):
    write(tmp_path, CACHED_SUITE)
    (tmp_path / "__pycache__").write_text("a file, so no cache can go in it")
    code, events = listed(tmp_path)
    assert code == 0 and len(by_event(events, "collected")) == 3


def test_a_cache_entry_outlives_a_deleted_helper(tmp_path):
    write(tmp_path, CACHED_SUITE)
    listed(tmp_path)
    (tmp_path / "helpers.py").unlink()
    code, events = listed(tmp_path)
    assert code == 1 and by_event(events, "error")  # stale: imported again, which now fails


def test_listing_when_called_from_python(tmp_path):
    # As a program ok leaves early with os._exit; called from Python it returns the code.
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    program = "from ok.cli import main\ncode = main(['--collect-only'])\nprint('returned', code)"
    proc = subprocess.run(
        [sys.executable, "-c", program], cwd=tmp_path, capture_output=True, text=True, timeout=60, env=clean_env(),
    )
    assert "returned 0" in proc.stdout, proc.stdout + proc.stderr


def test_leaving_early_with_stdout_gone():
    # What is left when the reader of a pipe (head, say) has closed it.
    gone = mock.Mock()
    gone.flush.side_effect = BrokenPipeError
    with mock.patch("sys.stdout", gone), mock.patch("os._exit") as leave:
        _exit_now(3)
    leave.assert_called_once_with(3)
