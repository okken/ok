import os
import subprocess
import sys

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench", "bench.py")


def test_bench_check_runs_and_prints_a_table():
    proc = subprocess.run(
        # Timing rules can't hold while other tests run alongside; this only checks that check runs.
        [sys.executable, BENCH, "check", "--suites", "startup", "--runs", "1", "--no-pytest", "--no-targets"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "| startup |" in proc.stdout
    assert "within limits" in proc.stdout


def test_compare_flags_only_real_slowdowns():
    sys.path.insert(0, os.path.dirname(BENCH))
    try:
        import bench
    finally:
        sys.path.remove(os.path.dirname(BENCH))
    results = {
        "trivial": {
            "new": {"wall": 0.30, "first": None},
            "old": {"wall": 0.20, "first": None},
        },
        "startup": {
            "new": {"wall": 0.066, "first": None},
            "old": {"wall": 0.060, "first": None},
        },
    }
    problems = bench.compare(results, [("new", "old")], 10, 0.010, "")
    # trivial: 50% and 100ms slower is flagged; startup: 10% but only 6ms is noise.
    assert len(problems) == 1
    assert problems[0].startswith("trivial: `new` took 300ms, 50% slower")


def _bench_module():
    sys.path.insert(0, os.path.dirname(BENCH))
    try:
        import bench
    finally:
        sys.path.remove(os.path.dirname(BENCH))
    return bench


def _fake_check(timings):
    """Run `check` with measure() answering from `timings`, one list entry per call."""
    bench = _bench_module()
    calls = []

    def fake_measure(commands, suites, paths, runs, verbose):
        ok_s, pytest_s = timings[len(calls)]
        calls.append((list(suites), runs))
        return {s: {"ok -n 0": {"wall": ok_s, "first": None}, "pytest": {"wall": pytest_s, "first": None}}
                for s in suites}

    fakes = {
        "measure": fake_measure,
        "build_suites": lambda names, workdir: {},
        "pytest_commands": lambda workers: [bench.Command("pytest", "pytest", [])],
    }
    saved = {name: getattr(bench, name) for name in fakes}
    summary = os.environ.pop("GITHUB_STEP_SUMMARY", None)
    try:
        for name, fake in fakes.items():
            setattr(bench, name, fake)
        code = bench.main(["check", "--suites", "startup,trivial", "--runs", "3", "-n", "4"])
    finally:
        for name, real in saved.items():
            setattr(bench, name, real)
        if summary is not None:
            os.environ["GITHUB_STEP_SUMMARY"] = summary
    return code, calls


def test_check_retimes_a_failing_suite_before_failing():
    # First timing says ok is slower than pytest; the re-timing says it isn't.
    code, calls = _fake_check([(0.5, 0.4), (0.3, 0.4)])
    assert code == 0
    assert calls == [(["startup", "trivial"], 3), (["startup", "trivial"], 6)]


def test_check_fails_when_the_retiming_agrees():
    code, calls = _fake_check([(0.5, 0.4), (0.5, 0.4)])
    assert code == 1
    assert len(calls) == 2


def test_target4_allows_a_small_start_up_cost_and_wants_a_win_on_real_work():
    bench = _bench_module()

    def res(serial, parallel):
        return {"ok -n 0": {"wall": serial, "first": None}, "ok -n 4": {"wall": parallel, "first": None}}

    ok_results = {"startup": res(0.050, 0.062), "trivial": res(0.160, 0.170),
                  "work20": res(0.230, 0.160), "waiting": res(4.1, 1.10)}
    assert bench.target4(ok_results, 4) == []

    bad = {"startup": res(0.050, 0.095), "trivial": res(0.160, 0.170),
           "work20": res(0.230, 0.240), "waiting": res(4.1, 1.30)}
    problems = bench.target4(bad, 4)
    assert [p.split(":")[0] for p in problems] == ["startup", "work20", "waiting"]


CRASH = os.path.join(os.path.dirname(BENCH), "crash_stress.py")


def test_crash_stress_runs():
    proc = subprocess.run([sys.executable, CRASH, "--runs", "1", "-n", "2"],
                          capture_output=True, text=True, timeout=120)
    # Timing can't be judged while other tests run alongside; only that it runs and counts.
    assert "runs met target 6" in proc.stdout, proc.stdout + proc.stderr


def test_crash_stress_names_what_went_wrong():
    sys.path.insert(0, os.path.dirname(CRASH))
    try:
        import crash_stress as cs
    finally:
        sys.path.remove(os.path.dirname(CRASH))
    good = ("_____ ERROR test_mod.py::test_exit\n[crash] worker 1 died (exit code 3) while running this test\n"
            "_____ ERROR test_fast.py::test_segfault\n[crash] worker 2 died (exit code -11) while running this test\n"
            "2 errors, 680 passed in 0.39s\n")
    assert cs.problems(0.4, 1, good, 680, 0.9) == []
    assert cs.problems(31.0, -1, "", 680, 0.9) == ["stalled"]
    late = cs.problems(1.2, 1, good, 680, 0.9)
    assert late == ["took 1.20s, over 0.90s"]
    lost = good.replace("test_fast.py::test_segfault", "somewhere").replace("680 passed", "679 passed")
    assert cs.problems(0.4, 1, lost, 680, 0.9) == [
        "test_fast.py::test_segfault not reported as a crash", "679 passed, expected 680"]
