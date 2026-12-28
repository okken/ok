"""Target 6: crashes never stall a run.

Builds a suite with a test that segfaults and one that calls os._exit, runs
``ok -n 4`` on it again and again, and checks every run:

- it finishes within the time of the same suite without crashes plus 0.5s,
- both crashing tests are reported as crashes, by name,
- every other test still passes.

    python bench/crash_stress.py              # 100 runs, as the target asks
    python bench/crash_stress.py --runs 25    # quicker, as in CI

The crashes sit where a crash is hardest to recover from: the segfault in the
middle of a file of fast tests (which go to workers in groups) and the
os._exit in the middle of a file kept on one worker for its module fixture.
Slow tests in other files keep the other workers busy meanwhile.
"""

from __future__ import annotations

import argparse
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time

ALLOWANCE = 0.5  # seconds over the run without crashes
STALL = 30.0  # a run still going after this long has stalled

# On macOS, first unhook the crash reporter from this process, so the
# segfault doesn't pop up a "Python quit unexpectedly" dialog. The process
# still dies of SIGSEGV. The arguments: exception types 1-13, no port,
# EXCEPTION_DEFAULT, THREAD_STATE_NONE (5 on arm64, 13 on x86_64).
SEGFAULT = """import ctypes, platform, sys
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None)
        task = ctypes.c_uint.in_dll(libc, "mach_task_self_").value
        flavor = 5 if platform.machine() == "arm64" else 13
        libc.task_set_exception_ports(task, 0x3FFE, 0, 1, flavor)
    ctypes.string_at(0)
"""
EXIT = "import os\n    os._exit(3)\n"
PASS = "pass\n"


def build(root: str, crash: bool) -> int:
    """Write the suite; return the number of tests that should pass."""
    os.makedirs(root, exist_ok=True)
    fast = [f"def test_fast_{i}():\n    pass\n" for i in range(600)]
    fast.insert(300, "def test_segfault():\n    " + (SEGFAULT if crash else PASS))
    mod = [
        "import ok\n\n",
        "@ok.fixture(scope='module')\ndef conn():\n    return object()\n",
    ]
    mod += [f"def test_mod_{i}(conn):\n    pass\n" for i in range(20)]
    mod.insert(12, "def test_exit(conn):\n    " + (EXIT if crash else PASS))
    slow = ["import time\n"] + [f"def test_slow_{i}():\n    time.sleep(0.02)\n" for i in range(60)]
    files = {"test_fast.py": fast, "test_mod.py": mod, "test_slow.py": slow}
    for name, parts in files.items():
        with open(os.path.join(root, name), "w") as f:
            f.write("\n".join(parts))
    total = 601 + 21 + 60
    return total - 2 if crash else total


def run(root: str, workers: int) -> tuple[float, int, str]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "ok", f"-n{workers}", "."],
            cwd=root, capture_output=True, text=True, timeout=STALL,
            env={**os.environ, "NO_COLOR": "1"},
        )
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        return time.perf_counter() - t0, -1, out + f"\n[stalled: still running after {STALL:g}s]"
    return time.perf_counter() - t0, proc.returncode, proc.stdout + proc.stderr


def problems(took: float, code: int, out: str, passed: int, budget: float) -> list[str]:
    found = []
    if code == -1:
        return ["stalled"]
    if took > budget:
        found.append(f"took {took:.2f}s, over {budget:.2f}s")
    if code != 1:
        found.append(f"exit code {code}, expected 1")
    for name in ("test_fast.py::test_segfault", "test_mod.py::test_exit"):
        if not re.search(re.escape(name) + r".*\n?.*\[crash\]", out):
            found.append(f"{name} not reported as a crash")
    m = re.search(r"(\d+) passed", out)
    if not m or int(m.group(1)) != passed:
        found.append(f"{m.group(1) if m else 'no'} passed, expected {passed}")
    if "2 errors" not in out:
        found.append("expected 2 errors in the summary")
    return found


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--runs", type=int, default=100)
    p.add_argument("-n", "--workers", type=int, default=4)
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="ok-crash-") as tmp:
        clean, crashy = os.path.join(tmp, "clean"), os.path.join(tmp, "crashy")
        build(clean, crash=False)
        passed = build(crashy, crash=True)
        run(clean, args.workers)  # warm the import caches
        base = statistics.median(run(clean, args.workers)[0] for _ in range(5))
        budget = base + ALLOWANCE
        print(f"Without crashes the suite takes {base:.2f}s; each run may take {budget:.2f}s.")

        times, failed = [], 0
        for i in range(1, args.runs + 1):
            took, code, out = run(crashy, args.workers)
            times.append(took)
            found = problems(took, code, out, passed, budget)
            if found:
                failed += 1
                print(f"run {i}: " + "; ".join(found))
                if args.verbose:
                    print(out[-3000:])
            elif args.verbose:
                print(f"run {i}: ok in {took:.2f}s")

    text = (f"{args.runs - failed} of {args.runs} runs met target 6. "
            f"Times: median {statistics.median(times):.2f}s, slowest {max(times):.2f}s "
            f"(budget {budget:.2f}s).")
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(f"## Crash stress (target 6)\n\n{text}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
