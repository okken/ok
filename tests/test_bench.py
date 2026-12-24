import os
import subprocess
import sys

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench", "bench.py")


def test_bench_check_runs_and_prints_a_table():
    proc = subprocess.run(
        [sys.executable, BENCH, "check", "--suites", "startup", "--runs", "1", "--no-pytest"],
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
