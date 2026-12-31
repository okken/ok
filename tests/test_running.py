import textwrap

import ok

from helpers import clean_env, run_ok, write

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
    assert "2 errors" in out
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
    # Each run of the fixture leaves its own marker file. Workers appending to
    # one shared file raced on Windows, where appends from several processes
    # can overwrite each other.
    fixture = (
        "import ok, os, tempfile\n\n"
        "@ok.fixture(scope='module')\n"
        "def counted():\n"
        "    fd, _ = tempfile.mkstemp(prefix=os.path.basename(__file__) + '.', suffix='.ran',\n"
        "                             dir=os.path.dirname(__file__))\n"
        "    os.close(fd)\n"
        "    return 1\n"
    )
    body = fixture + "".join(f"\ndef test_{i}(counted): pass\n" for i in range(20))
    write(tmp_path, {f"test_{m}.py": body for m in "abcd"})
    code, out = run_ok(tmp_path, "-n4")
    assert code == 0, out
    runs = sorted(p.name.split(".py.")[0] + ".py" for p in tmp_path.glob("*.ran"))
    assert runs == ["test_a.py", "test_b.py", "test_c.py", "test_d.py"]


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


RESOURCE_SUITE = {
    "conftest.py": """
        import ok, os, time

        def log(line):
            with open(os.path.join(os.path.dirname(__file__), "log.txt"), "a") as f:
                f.write(line + "\\n")

        @ok.fixture(scope="session", resource="instrument")
        def instrument():
            log(f"open {os.getpid()}")
            yield "scope"
            log(f"close {os.getpid()}")

        @ok.fixture
        def reading(instrument):  # uses the resource through another fixture
            return instrument
    """,
    "test_hw.py": textwrap.dedent("""
        import os, time
        from conftest import log

        def _use(name):
            log(f"start {name} {os.getpid()} {time.time()}")
            time.sleep(0.02)
            log(f"end {name} {os.getpid()} {time.time()}")
    """) + "".join(f"\ndef test_hw_{i}(reading):\n    _use('hw_{i}')\n" for i in range(12)),
    "test_files.py": textwrap.dedent("""
        import ok, os, time
        from conftest import log

        @ok.resource("instrument")
        def test_marked():
            log(f"start marked {os.getpid()} {time.time()}")
            time.sleep(0.02)
            log(f"end marked {os.getpid()} {time.time()}")
    """) + "".join(f"\ndef test_plain_{i}():\n    time.sleep(0.02)\n" for i in range(24)),
}


def _intervals(log):
    starts, spans = {}, []
    for line in log:
        kind, *rest = line.split()
        if kind == "start":
            starts[rest[0]] = (int(rest[1]), float(rest[2]))
        elif kind == "end":
            pid, t0 = starts.pop(rest[0])
            spans.append((t0, float(rest[2]), pid))
    return sorted(spans)


def test_resource_tests_run_one_at_a_time_on_one_worker(tmp_path):
    write(tmp_path, RESOURCE_SUITE)
    code, out = run_ok(tmp_path, "-n4")
    assert code == 0, out
    assert "37 passed" in out
    log = (tmp_path / "log.txt").read_text().splitlines()
    spans = _intervals(log)
    assert len(spans) == 13
    assert len({pid for _, _, pid in spans}) == 1  # all on one worker
    for (_, end, _), (start, _, _) in zip(spans, spans[1:]):
        assert end <= start  # never overlapping
    # The session fixture with the resource was set up and torn down once.
    assert sum(line.startswith("open") for line in log) == 1
    assert sum(line.startswith("close") for line in log) == 1


def test_crash_in_a_resource_test_hands_the_rest_to_a_new_resource_worker(tmp_path):
    write(tmp_path, {
        "conftest.py": "import ok\n\n@ok.fixture(resource='db')\ndef db():\n    return 1\n",
        "test_a.py": "import os\n\ndef test_crash(db):\n    os._exit(3)\n" + "".join(f"\ndef test_after_{i}(db): pass\n" for i in range(5)) + "".join(
            f"\ndef test_plain_{i}(): pass\n" for i in range(5)
        ),
    })
    code, out = run_ok(tmp_path, "-n2", "-v")
    assert code == 1
    assert "died (exit code 3)" in out
    assert "10 passed" in out


def test_a_resource_ok_could_not_see_is_reported_not_run_in_parallel(tmp_path):
    write(tmp_path, {
        "helpers_db.py": "import ok\n\n@ok.fixture(resource='db')\ndef db():\n    return 1\n",
        "conftest.py": "from helpers_db import db  # imported: discovery can't see it\n",
        "test_a.py": "def test_db(db): pass\ndef test_plain(): pass\n",
    })
    code, out = run_ok(tmp_path, "-n2")
    assert code == 1
    assert "resource 'db': fixture 'db'" in out
    assert "1 error, 1 passed" in out or "1 passed, 1 error" in out
    code, out = run_ok(tmp_path, "-n0")
    assert code == 0, out


def test_exitfirst_with_queued_resource_tests_stops(tmp_path):
    write(tmp_path, {
        "conftest.py": "import ok\n\n@ok.fixture(resource='db')\ndef db():\n    return 1\n",
        "test_a.py": "def test_fail(db):\n    assert False\n" + "".join(f"\ndef test_{i}(db): pass\n" for i in range(3000)),
    })
    code, out = run_ok(tmp_path, "-n2", "-x")
    assert code == 1
    assert "1 failed" in out


def test_resource_names_are_checked():
    import ok

    for bad in ("", 3):
        try:
            ok.fixture(resource=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"resource={bad!r} was accepted")


def test_crash_inside_a_group_of_fast_tests_runs_the_rest(tmp_path):
    # Fast tests are queued in groups once the first results are in. A crash
    # partway through a group must still run the tests after it, and report
    # every test before it.
    body = "import os\n"
    body += "".join(f"def test_a{i}(): pass\n" for i in range(200))
    body += "def test_crash():\n    os._exit(3)\n"
    body += "".join(f"def test_b{i}(): pass\n" for i in range(40))
    write(tmp_path, {"test_a.py": body})
    code, out = run_ok(tmp_path, "-n1")
    assert code == 1
    assert "died (exit code 3)" in out
    assert "240 passed" in out


def test_many_fast_tests_on_workers_all_report(tmp_path):
    write(tmp_path, {f"d{d}/test_{f}.py": "".join(f"def test_{t}(): pass\n" for t in range(20))
                     for d in range(5) for f in "abcd"})
    code, out = run_ok(tmp_path, "-n3")
    assert code == 0, out
    assert "400 passed" in out


def test_messages_bigger_than_a_pipe_full_still_reach_workers():
    # The main process never blocks on the task pipe; what it can't take waits
    # until the pipe has room. Read everything back in one process, flushing
    # as a worker's reads make room.
    import os

    from ok.runner import _PipeQueue

    if os.name == "nt":
        ok.skip("forked workers are Linux and macOS only")
    q = _PipeQueue(shared=True)
    sent = [("x" * 5000, i) for i in range(100)]  # ~500KB, many pipe-fulls
    for obj in sent:
        q.put(obj)
    assert q.out  # some had to wait
    got = []
    while len(got) < len(sent):
        q.flush()
        got.append(q.get(timeout=1))
    assert got == sent
    assert not q.flush()
    q.put(None)
    assert q.get(timeout=1) is None
    try:
        q.get(timeout=0.01)
    except q.Empty:
        pass
    else:
        raise AssertionError("expected an empty queue")


def test_worker_takes_its_turn_even_if_select_never_wakes_it():
    # With several workers waiting on one pipe, macOS sometimes never wakes one
    # of them from select(), though there is something to read. That left a
    # worker, and so the whole run, waiting forever. Here select() never sees anything.
    import os
    import select

    from ok.runner import _PipeQueue

    if os.name == "nt":
        ok.skip("forked workers are Linux and macOS only")

    def never_ready(r, w, x, timeout=None):
        assert timeout is not None, "would wait forever"
        return [], [], []

    q = _PipeQueue(shared=True)
    q.put("work")
    real, select.select = select.select, never_ready
    try:
        got = q.get()
    finally:
        select.select = real
    assert got == "work"


def test_multiprocessing_workers_still_work_when_asked_for(tmp_path):
    # Windows always uses them; OK_WORKERS=multiprocessing picks them elsewhere.
    write(tmp_path, {
        "conftest.py": """
            import ok

            @ok.fixture(resource="db")
            def db():
                return 1
        """,
        "test_a.py": "import os\n\ndef test_crash():\n    os._exit(3)\n"
                     + "".join(f"\ndef test_db_{i}(db): pass\n" for i in range(5))
                     + "".join(f"\ndef test_{i}(): pass\n" for i in range(50)),
    })
    code, out = run_ok(tmp_path, "-n2", env={"OK_WORKERS": "multiprocessing"})
    assert code == 1, out
    assert "died (exit code 3)" in out
    assert "55 passed" in out


def test_windows_pipe_end_after_last_message_is_eof():
    # On Windows a worker's closed pipe makes recv() raise EOFError but poll()
    # raise BrokenPipeError. Either way the messages already read are kept and
    # the worker counts as gone, instead of ok itself crashing.
    from ok.runner import _Inbox

    class Conn:
        def __init__(self, msgs, poll_error):
            self.msgs, self.poll_error = list(msgs), poll_error

        def fileno(self):
            return -1

        def recv(self):
            if not self.msgs:
                raise EOFError
            return self.msgs.pop(0)

        def poll(self):
            if self.msgs:
                return True
            raise self.poll_error

    inbox = _Inbox(Conn([("result", 1), ("done", [])], BrokenPipeError(109, "The pipe has been ended")))
    assert inbox._read_connection() == [("result", 1), ("done", [])]
    assert inbox.eof
    inbox = _Inbox(Conn([], BrokenPipeError()))
    assert inbox._read_connection() == []
    assert inbox.eof


# -- a test that tries to leave must not take other tests, or the exit code, with it --


@ok.parametrize("mode", MODES)
def test_sys_exit_in_a_test_is_a_failure(tmp_path, mode):
    # On a worker this used to lose the test and those after it, and exit 0.
    write(tmp_path, {"test_a.py": """
        import sys

        def test_before(): pass

        def test_exit():
            sys.exit(0)

        def test_after(): pass
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 1, out
    assert "SystemExit: 0" in out
    assert "1 failed, 2 passed" in out


@ok.parametrize("mode", MODES)
def test_keyboard_interrupt_in_a_test_stops_the_run(tmp_path, mode):
    write(tmp_path, {"test_a.py": """
        def test_stop():
            raise KeyboardInterrupt
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 2, out
    assert "interrupted: no tests ran" in out


INTERRUPTED = {
    "import": """
        def test_a(): pass
        raise KeyboardInterrupt
    """,
    "setup": """
        import ok

        @ok.fixture
        def slow():
            raise KeyboardInterrupt

        def test_a(slow): pass
    """,
    "teardown": """
        import ok

        @ok.fixture
        def slow():
            yield
            raise KeyboardInterrupt

        def test_a(slow): pass
    """,
}


@ok.parametrize("mode", MODES)
@ok.parametrize("where", INTERRUPTED)
def test_keyboard_interrupt_around_a_test_stops_the_run(tmp_path, where, mode):
    write(tmp_path, {"test_a.py": INTERRUPTED[where], "test_b.py": """
        import pathlib

        def test_after():
            pathlib.Path(__file__).with_name("carried-on").touch()
    """})
    code, out = run_ok(tmp_path, mode)
    assert code == 2, out
    assert "interrupted: " in out
    if mode != "-n2":  # another worker may already have run it
        assert not (tmp_path / "carried-on").exists()


def test_an_interrupted_teardown_still_tears_down_the_other_fixtures(tmp_path):
    write(tmp_path, {"test_a.py": """
        import pathlib
        import ok

        @ok.fixture
        def first():
            yield
            pathlib.Path(__file__).with_name("torn-down").touch()

        @ok.fixture
        def second(first):
            yield
            raise KeyboardInterrupt

        def test_a(second): pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 2, out
    assert (tmp_path / "torn-down").exists()


def test_keyboard_interrupt_in_a_condition_stops_the_run(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        def stop():
            raise KeyboardInterrupt

        @ok.only_if(stop)
        def test_a(): pass
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 2, out


def test_an_error_in_ok_on_a_worker_is_not_a_clean_run(tmp_path):
    # Stands in for a bug in ok: a test's result can't be made.
    write(tmp_path, {
        "conftest.py": """
            from ok.execute import Executor

            def broken(*args, **kwargs):
                raise RuntimeError("a bug in ok")

            Executor._result = broken
        """,
        "test_a.py": "def test_a(): pass\n",
    })
    code, out = run_ok(tmp_path, "-n1")
    assert code == 1, out
    assert "[worker] ok itself failed" in out
    assert "RuntimeError: a bug in ok" in out


def test_workers_start_with_stdin_closed(tmp_path):
    # As under some daemons. Every worker died at once and was replaced, forever.
    import os
    import subprocess
    import sys

    if os.name == "nt":
        ok.skip("forked workers are Linux and macOS only")
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    close_and_run = "import os, sys; os.close(0); os.execv(sys.executable, [sys.executable, '-m', 'ok', '-n2'])"
    proc = subprocess.run(
        [sys.executable, "-c", close_and_run], cwd=tmp_path, capture_output=True, text=True, timeout=30, env=clean_env(),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


def test_an_interrupted_run_does_not_wait_for_a_long_test(tmp_path):
    import time

    write(tmp_path, {"test_a.py": """
        import pathlib
        import time

        started = pathlib.Path(__file__).with_name("started")

        def test_long():
            started.touch()
            time.sleep(50)

        def test_stop():
            while not started.exists():
                time.sleep(0.01)
            raise KeyboardInterrupt
    """})
    t0 = time.monotonic()
    code, out = run_ok(tmp_path, "-n2")
    assert code == 2, out
    assert time.monotonic() - t0 < 30


def test_an_interrupted_run_tears_down_on_the_workers(tmp_path):
    write(tmp_path, {"test_a.py": """
        import pathlib
        import ok

        @ok.fixture(scope="session")
        def server():
            yield
            pathlib.Path(__file__).with_name("stopped").touch()

        def test_stop(server):
            raise KeyboardInterrupt
    """})
    code, out = run_ok(tmp_path, "-n2")
    assert code == 2, out
    assert (tmp_path / "stopped").exists()


def test_exitfirst_stops_inside_a_kept_together_file(tmp_path):
    write(tmp_path, {"test_a.py": """
        import pathlib
        import time
        import ok

        @ok.fixture(scope="module")
        def shared(): pass

        def test_fails(shared): assert False

        def test_slow(shared): time.sleep(1)  # long enough for the main process to say stop

        def test_never(shared): pathlib.Path(__file__).with_name("ran").touch()
    """})
    code, out = run_ok(tmp_path, "-n2", "-x")
    assert code == 1, out
    assert not (tmp_path / "ran").exists()


def test_exitfirst_stops_after_a_crash(tmp_path):
    write(tmp_path, {"test_a.py": "import os\n\ndef test_crash(): os._exit(3)\n\ndef test_after(): pass\n"})
    code, out = run_ok(tmp_path, "-n1", "-x")
    assert code == 1, out
    assert "\n1 error in" in out


def test_a_message_that_arrives_in_pieces():
    import os

    from ok.runner import _Fd, _Inbox, _Sender

    if os.name == "nt":
        ok.skip("forked workers are Linux and macOS only")
    r, w = os.pipe()
    _Sender(_Fd(w)).send(("result", "x" * 100))
    whole = os.read(r, 1000)
    inbox = _Inbox(_Fd(r))
    os.write(w, whole[:50])
    assert inbox.read() == []
    os.write(w, whole[50:])
    assert inbox.read() == [("result", "x" * 100)]


def test_watching_for_room_in_a_full_queue():
    import os

    from ok.runner import _PipeQueue, _Waiter

    if os.name == "nt":
        ok.skip("forked workers are Linux and macOS only")
    q, waiter = _PipeQueue(shared=False), _Waiter()
    waiter.want_write(q, "flush")
    assert waiter.wait(0) == ["flush"]
    waiter.want_write(q, "flush")  # already watching
    assert waiter.wait(0) == ["flush"]
    waiter.want_write(q, None)
    assert waiter.wait(0) == []
    waiter.close()


# -- what a failure and a dropped test say --


def test_a_local_whose_repr_fails(tmp_path):
    write(tmp_path, {"test_a.py": """
        class Broken:
            def __repr__(self):
                raise ValueError("no repr")

        def test_a():
            thing = Broken()
            assert not thing
    """})
    code, out = run_ok(tmp_path, "-n0")
    assert code == 1, out
    assert "thing = <repr failed: ValueError('no repr')>" in out


def test_a_condition_without_source(tmp_path):
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.only_if(eval("lambda: False"))
        def test_a(): pass
    """})
    code, out = run_ok(tmp_path, "-n0", "-v")
    assert "test_a DESELECTED (its condition is false)" in out


@ok.parametrize("line, text", [
    ("@ok.only_if(lambda x: x > 1)", "lambda x: x > 1"),
    ("@ok.only_if(lambda a, b: f(a, b), reason='no')", "lambda a, b: f(a, b)"),
    ("enough = lambda n: n > 1\n", "lambda n: n > 1"),
    ("@ok.only_if(enough)", ""),
])
def test_the_lambda_in_a_line(line, text):
    from ok.execute import _lambda_text

    assert _lambda_text(line) == text


# -- when ok's own parts fail --


def run_patched(directory, patch, *args):
    """Run ok in a new process after ``patch``, code that stands in for something going wrong."""
    import subprocess
    import sys

    program = f"from ok import runner\n{textwrap.dedent(patch)}\nfrom ok.cli import main\nraise SystemExit(main())"
    proc = subprocess.run(
        [sys.executable, "-c", program, *args], cwd=directory, capture_output=True, text=True, timeout=30, env=clean_env(),
    )
    return proc.returncode, proc.stdout + proc.stderr


def test_workers_that_die_at_startup_are_not_replaced_forever(tmp_path):
    import os

    if os.name == "nt":
        ok.skip("spawned workers don't inherit the patch")
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    code, out = run_patched(tmp_path, """
        def broken(*args, **kwargs):
            raise RuntimeError("no worker today")

        runner._executor = broken
    """, "-n2")
    assert code == 1, out
    assert out.count("died (exit code 1) before it ran a test") == 2, out
    assert "RuntimeError: no worker today" in out  # the workers' own tracebacks


def test_an_error_in_discovery_is_raised_once_the_workers_stop(tmp_path):
    write(tmp_path, {"test_a.py": "def test_a(): pass\n"})
    code, out = run_patched(tmp_path, """
        def broken(opts, ignored):
            raise RuntimeError("lost the map")
            yield

        runner._batches = broken
    """, "-n2")
    assert code == 1, out
    assert "RuntimeError: lost the map" in out


@ok.parametrize("args", [["-n0"], ["-n2"], ["--collect-only"], ["--pytest-compat", "-n0"]])
def test_a_test_file_that_cannot_be_read(tmp_path, args):
    import importlib.util
    import os

    if "--pytest-compat" in args and importlib.util.find_spec("pytest") is None:
        ok.skip("pytest is not installed")
    write(tmp_path, {"test_a.py": "def test_a(): pass\n", "test_b.py": "def test_b(): pass\n"})
    (tmp_path / "test_a.py").chmod(0)
    if os.access(tmp_path / "test_a.py", os.R_OK):
        ok.skip("nothing is unreadable here (Windows, or running as root)")
    code, out = run_ok(tmp_path, *args)
    assert code == 1, out
    assert "PermissionError" in out and "1 error" in out
    assert "1 passed" in out or "1 test collected" in out  # test_b


def test_a_worker_stops_when_the_main_process_is_gone():
    import os

    from ok.runner import _PipeQueue

    if os.name == "nt":
        ok.skip("forked workers are Linux and macOS only")
    q = _PipeQueue(shared=True)
    q.put("work")
    os.write(q.w, b"\xff\x00\x00\x00half a mess")  # it died while writing
    os.close(q.w)
    assert q.get() == "work"
    assert q.get() is None
    assert q.get() is None  # nothing left at all


def test_thousands_of_cases_by_id(tmp_path):
    # Their ids travel in one message, too big for the queue's pipe to take at once.
    write(tmp_path, {"test_a.py": """
        import ok

        @ok.parametrize("n", range(4000))
        def test_n(n): pass
    """})
    ids = [f"test_a.py::test_n[{n}]" for n in range(0, 4000, 2)]
    long_ids = [f"test_a.py::test_n[{'x' * 90}{n}]" for n in range(1000)]  # no such cases
    (tmp_path / "ids.txt").write_text("\n".join(ids + long_ids))
    code, out = run_ok(tmp_path, "-n2", "@ids.txt")
    assert code == 1, out[-500:]
    assert "1000 errors, 2000 passed" in out, out[-500:]


KEYWORD_SUITE = {"test_a.py": """
    import ok

    @ok.parametrize("name", ["sqlite", "postgres"])
    def test_db(name): pass
"""}


@ok.parametrize("args", [["-n0"], ["-n2"], ["--collect-only"]], ids=["n0", "n2", "listing"])
def test_keyword_that_matches_nothing_says_what_it_looks_at(tmp_path, args):
    write(tmp_path, KEYWORD_SUITE)
    code, out = run_ok(tmp_path, "-k", "sqlite", *args)
    assert code == 5, out
    assert "-k 'sqlite' matched no tests" in out, out
    assert "case ids are not searched" in out, out


@ok.parametrize("args", [["-n0"], ["--collect-only"]], ids=["run", "listing"])
def test_keyword_that_matches_has_no_hint(tmp_path, args):
    write(tmp_path, KEYWORD_SUITE)
    code, out = run_ok(tmp_path, "-k", "db", *args)
    assert code == 0, out
    assert "matched no tests" not in out, out
