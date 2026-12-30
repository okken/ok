"""Time ok against pytest, and against an earlier ok, on generated suites.

Three jobs, all run from a checkout of ok:

    python bench/bench.py table             # speed table for docs/performance.md, printed
    python bench/bench.py table --write     # ...and written into docs/performance.md
    python bench/bench.py check             # fail if ok is slower than pytest
    python bench/bench.py check --against HEAD~3 --max-slowdown 10
                                            # ...or more than 10% slower than HEAD~3

ok is run from this checkout's ``src`` (and from a temporary git worktree of
``--against``), with this Python, so nothing needs installing except pytest
and pytest-xdist for the pytest side. Without them, pytest rows are skipped.

Runs are interleaved (one run of every command, then the next round) and the
median is used, so a machine that slows down partway affects every command
alike. Timings are wall time of the whole command, launch to exit.

Standard library only, on purpose: it has to run on any ok checkout.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SRC = os.path.join(REPO, "src")
TABLE_FILE = os.path.join(REPO, "docs", "performance.md")
TABLE_START = "<!-- bench:table:start -->"
TABLE_END = "<!-- bench:table:end -->"

# --- suites ----------------------------------------------------------------
#
# Every suite is written twice, once per flavor ("ok" and "pytest"), so each
# tool runs tests written for it. Only the fixture decorator differs.

FILE_NAMES = [f"test_{c}.py" for c in "abcdefghij"]


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _spread(root: str, dirs: int, per_file: int, body: str, header: str = "", stamp: bool = False) -> None:
    """``dirs`` directories, each with the same ten file names, ``per_file`` tests per file."""
    for d in range(dirs):
        for fi, name in enumerate(FILE_NAMES):
            lines = [header]
            if stamp and d == 0 and fi == 0:
                # The first test in sort order records when it started, for "first test starts".
                lines.append(
                    "import os, time\n"
                    "def test_000_first():\n"
                    "    with open(os.environ['OK_BENCH_STAMP'], 'w') as f:\n"
                    "        f.write(repr(time.time()))\n"
                )
            for t in range(per_file):
                lines.append(f"def test_{t}():\n    {body}\n")
            _write(os.path.join(root, f"d{d:02}", name), "\n".join(lines))


def _fixtures(root: str, flavor: str) -> None:
    """1,200 test cases in 60 files: module and function fixtures, parametrize, tmp_path."""
    mod = "ok" if flavor == "ok" else "pytest"
    param = "ok.parametrize" if flavor == "ok" else "pytest.mark.parametrize"
    for i in range(60):
        out = [
            f"import {mod}\n",
            f"@{mod}.fixture(scope='module')\ndef db():\n    return {{'rows': list(range(100))}}\n",
            f"@{mod}.fixture\ndef row(db):\n    return db['rows'][{i}]\n",
        ]
        for t in range(10):
            out.append(
                f"@{param}('x', [1, 2])\n"
                f"def test_{t}(row, x, tmp_path):\n"
                f"    (tmp_path / 'f').write_text(str(row * x))\n"
                f"    assert row >= 0\n"
            )
        _write(os.path.join(root, f"test_fix_{i:02}.py"), "\n".join(out))


_SPIN = """import time

def _spin():
    end = time.perf_counter() + {seconds!r}
    while time.perf_counter() < end:
        pass
"""

SUITES = {
    # name: (description, builder(root, flavor))
    "startup": ("1 trivial test", lambda r, f: _write(os.path.join(r, "test_one.py"), "def test_one():\n    pass\n")),
    "trivial": ("3,000 trivial tests, 300 files", lambda r, f: _spread(r, 30, 10, "pass", stamp=True)),
    "fixtures": ("1,200 tests with fixtures, parametrize, tmp_path", _fixtures),
    "waiting": (
        "400 tests that each wait 10ms, 40 files",
        lambda r, f: _spread(r, 4, 10, "time.sleep(0.01)", header="import time\n"),
    ),
    "work20": (
        "3,000 tests that each do 20µs of work, 300 files",
        lambda r, f: _spread(r, 30, 10, "_spin()", header=_SPIN.format(seconds=20e-6)),
    ),
    "slow2ms": (
        "3,000 tests that each take 2ms, 300 files",
        lambda r, f: _spread(r, 30, 10, "time.sleep(0.002)", header="import time\n"),
    ),
}


def build_suites(names: list[str], workdir: str) -> dict[tuple[str, str], str]:
    paths = {}
    for name in names:
        for flavor in ("ok", "pytest"):
            root = os.path.join(workdir, f"{name}-{flavor}")
            SUITES[name][1](root, flavor)
            paths[(name, flavor)] = root
    return paths


# --- commands --------------------------------------------------------------


@dataclass
class Command:
    label: str  # shown in tables, e.g. "ok -n 4" or "ok -n 4 (main)"
    tool: str  # "ok" or "pytest"; picks the suite flavor
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)


def ok_commands(src: str, workers: int, suffix: str = "") -> list[Command]:
    env = {"PYTHONPATH": src}
    return [
        Command(f"ok -n 0{suffix}", "ok", [sys.executable, "-m", "ok", "-n", "0"], env),
        Command(f"ok -n {workers}{suffix}", "ok", [sys.executable, "-m", "ok", "-n", str(workers)], env),
    ]


def pytest_commands(workers: int) -> list[Command]:
    if importlib.util.find_spec("pytest") is None:
        return []
    # importlib mode: the suites reuse file names across directories.
    base = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--import-mode=importlib"]
    cmds = [Command("pytest", "pytest", base)]
    if importlib.util.find_spec("xdist") is not None:
        cmds.append(Command(f"pytest -n {workers}", "pytest", base + ["-n", str(workers)]))
    return cmds


def run_once(cmd: Command, suite_dir: str, stamp: str) -> tuple[float, float | None]:
    """Wall seconds for one run, and seconds until the first test started (if the suite records it)."""
    env = dict(os.environ, NO_COLOR="1", OK_BENCH_STAMP=stamp, **cmd.env)
    with contextlib.suppress(FileNotFoundError):
        os.remove(stamp)
    start = time.time()
    t0 = time.perf_counter()
    proc = subprocess.run(cmd.argv, cwd=suite_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    wall = time.perf_counter() - t0
    if proc.returncode != 0:
        tail = proc.stdout.decode(errors="replace").strip().splitlines()[-5:]
        raise SystemExit(f"bench: '{cmd.label}' failed in {suite_dir}:\n  " + "\n  ".join(tail))
    first = None
    with contextlib.suppress(FileNotFoundError, ValueError):
        with open(stamp) as f:
            first = float(f.read()) - start
    return wall, first


def measure(commands: list[Command], suites: list[str], paths, runs: int, verbose: bool) -> dict:
    """{suite: {label: {"wall": median, "first": median or None}}}, runs interleaved."""
    stamp = os.path.join(tempfile.gettempdir(), f"ok-bench-stamp-{os.getpid()}")
    raw: dict = {s: {c.label: ([], []) for c in commands} for s in suites}
    for suite in suites:
        for c in commands:  # warm-up: file system cache, .pyc files
            run_once(c, paths[(suite, c.tool)], stamp)
        for r in range(runs):
            for c in commands:
                wall, first = run_once(c, paths[(suite, c.tool)], stamp)
                raw[suite][c.label][0].append(wall)
                if first is not None:
                    raw[suite][c.label][1].append(first)
            if verbose:
                print(f"  {suite}: round {r + 1}/{runs}", file=sys.stderr)
    return {
        s: {
            label: {
                "wall": statistics.median(w),
                "first": statistics.median(f) if f else None,
            }
            for label, (w, f) in per.items()
        }
        for s, per in raw.items()
    }


@contextlib.contextmanager
def worktree(ref: str):
    """A temporary checkout of ``ref``; yields its src directory."""
    d = tempfile.mkdtemp(prefix="ok-bench-ref-")
    subprocess.run(["git", "-C", REPO, "worktree", "add", "--detach", d, ref], check=True, capture_output=True)
    try:
        yield os.path.join(d, "src")
    finally:
        subprocess.run(["git", "-C", REPO, "worktree", "remove", "--force", d], capture_output=True)
        shutil.rmtree(d, ignore_errors=True)


# --- output ----------------------------------------------------------------


def fmt_s(x: float | None) -> str:
    if x is None:
        return "n/a"
    return f"{x * 1000:.0f}ms" if x < 1 else f"{x:.2f}s"


def machine() -> str:
    cpus = os.cpu_count() or 1
    return f"{cpus}-core {platform.system()}, Python {platform.python_version()}"


def tool_versions() -> str:
    parts = []
    for mod in ("pytest", "xdist"):
        if importlib.util.find_spec(mod) is not None:
            out = subprocess.run([sys.executable, "-c", f"import {mod}; print({mod}.__version__)"],
                                 capture_output=True, text=True).stdout.strip()
            parts.append(f"{'pytest-xdist' if mod == 'xdist' else mod} {out}")
    return ", ".join(parts) or "pytest not installed"


def readme_table(results: dict, labels: list[str], runs: int) -> str:
    rows = ["| | wall, trivial tests | first test starts | wall, 2ms tests |", "|---|---|---|---|"]
    for label in labels:
        t = results["trivial"][label]
        s = results["slow2ms"][label]
        rows.append(f"| `{label}` | {fmt_s(t['wall'])} | {fmt_s(t['first'])} | {fmt_s(s['wall'])} |")
    today = time.strftime("%B %-d %Y") if sys.platform != "win32" else time.strftime("%B %d %Y")
    intro = (
        f"3,000 tests in 300 files (30 directories with the same ten file names), on a\n"
        f"{machine()}, {tool_versions()}, pytest run with\n"
        f"`--import-mode=importlib` (needed for duplicate file names), {today}.\n"
        f"Median of {runs} runs; \"first test starts\" is from launch until the first\n"
        f"test's body runs. Made by `python bench/bench.py table --write`."
    )
    return intro + "\n\n" + "\n".join(rows)


def write_table(table: str) -> None:
    with open(TABLE_FILE) as f:
        text = f.read()
    pattern = re.compile(re.escape(TABLE_START) + r".*?" + re.escape(TABLE_END), re.S)
    if not pattern.search(text):
        raise SystemExit(f"bench: docs/performance.md has no {TABLE_START} ... {TABLE_END} markers")
    text = pattern.sub(lambda _: f"{TABLE_START}\n{table}\n{TABLE_END}", text)
    with open(TABLE_FILE, "w") as f:
        f.write(text)


# --- check -----------------------------------------------------------------


def compare(results: dict, pairs: list[tuple[str, str]], max_slowdown: float, floor: float, why: str) -> list[str]:
    """Problems where pair[0] is slower than pair[1] by more than max_slowdown % and floor seconds."""
    problems = []
    for suite, per in results.items():
        for mine, theirs in pairs:
            if mine not in per or theirs not in per:
                continue
            a, b = per[mine]["wall"], per[theirs]["wall"]
            if a > b * (1 + max_slowdown / 100) and a - b > floor:
                problems.append(
                    f"{suite}: `{mine}` took {fmt_s(a)}, {100 * (a / b - 1):.0f}% slower than `{theirs}` "
                    f"({fmt_s(b)}){why}"
                )
    return problems


#: Target 4 from the speed targets: workers may cost a small fixed start-up,
#: must win once tests do real work, and keep waiting tests fast.
WORKER_START_ALLOWANCE = 0.040  # seconds, on suites whose tests do no work
WAITING_BUDGET = 1.15  # seconds for the waiting suite on 4 workers


def target4(results: dict, workers: int) -> list[str]:
    """Problems with target 4, for this checkout's ok (``ok -n 0`` against ``ok -n <workers>``)."""
    serial, parallel = "ok -n 0", f"ok -n {workers}"
    problems = []
    for suite in ("startup", "trivial"):
        per = results.get(suite, {})
        if serial in per and parallel in per:
            a, b = per[parallel]["wall"], per[serial]["wall"]
            if a - b > WORKER_START_ALLOWANCE:
                problems.append(f"{suite}: `{parallel}` took {fmt_s(a)}, {fmt_s(a - b)} more than `{serial}` "
                                f"({fmt_s(b)}), target 4 allows {fmt_s(WORKER_START_ALLOWANCE)}")
    per = results.get("work20", {})
    if serial in per and parallel in per and per[parallel]["wall"] >= per[serial]["wall"]:
        problems.append(f"work20: `{parallel}` took {fmt_s(per[parallel]['wall'])}, not faster than "
                        f"`{serial}` ({fmt_s(per[serial]['wall'])}), as target 4 asks")
    per = results.get("waiting", {})
    if workers == 4 and parallel in per and per[parallel]["wall"] > WAITING_BUDGET:
        problems.append(f"waiting: `{parallel}` took {fmt_s(per[parallel]['wall'])}, target 4 allows "
                        f"{fmt_s(WAITING_BUDGET)}")
    return problems


def check_table(results: dict, labels: list[str]) -> str:
    head = "| suite | " + " | ".join(f"`{l}`" for l in labels) + " |"
    rows = [head, "|---" * (len(labels) + 1) + "|"]
    for suite, per in results.items():
        rows.append(f"| {suite} | " + " | ".join(fmt_s(per[l]["wall"]) if l in per else "" for l in labels) + " |")
    return "\n".join(rows)


def save_json(path: str, results: dict, runs: int) -> None:
    with open(path, "w") as f:
        json.dump({"machine": machine(), "tools": tool_versions(), "runs": runs,
                   "date": time.strftime("%Y-%m-%d"), "results": results}, f, indent=2)


def table_job(args) -> int:
    suites = ["trivial", "slow2ms"]
    runs = args.runs or 3
    commands = ok_commands(SRC, args.workers) + pytest_commands(args.workers)
    with tempfile.TemporaryDirectory(prefix="ok-bench-") as workdir:
        results = measure(commands, suites, build_suites(suites, workdir), runs, args.verbose)
    if args.json:
        save_json(args.json, results, runs)
    if not any(c.tool == "pytest" for c in commands):
        print("bench: pytest isn't installed, so the table has ok rows only", file=sys.stderr)
    table = readme_table(results, [c.label for c in commands], runs)
    print(table)
    if args.write:
        write_table(table)
        print("\nbench: wrote the table into docs/performance.md", file=sys.stderr)
    return 0


def problems_in(results: dict, args) -> list[str]:
    """Everything ``check`` fails for: slower than --against, slower than pytest, or off target 4."""
    parallel = f"ok -n {args.workers}"
    found = []
    if args.against:
        pairs = [(mine, f"{mine} ({args.against})") for mine in ("ok -n 0", parallel)]
        found += compare(results, pairs, args.max_slowdown, 0.010, f", limit {args.max_slowdown:g}%")
    found += compare(results, [("ok -n 0", "pytest"), (parallel, f"pytest -n {args.workers}")], 0.0, 0.0, "")
    if not args.no_targets:
        found += target4(results, args.workers)
    return found


def check_job(args) -> int:
    suites = [s.strip() for s in args.suites.split(",") if s.strip()]
    runs = args.runs or 5
    with tempfile.TemporaryDirectory(prefix="ok-bench-") as workdir, contextlib.ExitStack() as stack:
        commands = ok_commands(SRC, args.workers)
        if args.against:
            ref_src = stack.enter_context(worktree(args.against))
            commands += ok_commands(ref_src, args.workers, f" ({args.against})")
        if not args.no_pytest:
            commands += pytest_commands(args.workers)
        labels = [c.label for c in commands]
        paths = build_suites(suites, workdir)
        results = measure(commands, suites, paths, runs, args.verbose)
        if args.json:
            save_json(args.json, results, runs)
        report = [check_table(results, labels)]
        problems = problems_in(results, args)
        tries = 0
        while problems and tries < args.confirm:
            # Shared machines (CI runners above all) have slow moments. Time only
            # the failing suites again, with more runs, and keep what still fails.
            tries += 1
            failing = sorted({x.split(":", 1)[0] for x in problems}, key=suites.index)
            report.append(f"\nRe-timing {', '.join(failing)} with {runs * 2} runs: "
                          + "; ".join(problems))
            again = measure(commands, failing, paths, runs * 2, args.verbose)
            report.append(check_table(again, labels))
            problems = problems_in(again, args)

    if problems:
        report.append("\nSlower than allowed:\n" + "\n".join(f"- {x}" for x in problems))
    else:
        report.append("\nok is within limits.")
    text = "\n".join(report)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:  # shows the tables on the GitHub Actions run page
        with open(summary, "a") as f:
            f.write(f"## Speed check\n\n{machine()}, {tool_versions()}, median of {runs} runs.\n\n{text}\n")
    return 1 if problems else 0


# --- main ------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bench.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="job", required=True)

    t = sub.add_parser("table", help="time ok and pytest for the table in docs/performance.md")
    t.add_argument("--write", action="store_true", help="replace the table in docs/performance.md")

    c = sub.add_parser("check", help="fail if ok is slower than pytest, or than another ok")
    c.add_argument("--against", metavar="REF", help="also time ok at this git ref (a branch, tag or commit)")
    c.add_argument("--max-slowdown", type=float, default=10.0, metavar="PCT",
                   help="allowed slowdown against --against, in percent (default: 10)")
    c.add_argument("--suites", default="startup,trivial,fixtures,waiting,work20",
                   help=f"comma-separated, from: {', '.join(SUITES)} (default: %(default)s)")
    c.add_argument("--no-pytest", action="store_true", help="skip the comparison with pytest")
    c.add_argument("--no-targets", action="store_true", help="skip the target 4 rules (workers against none)")
    c.add_argument("--confirm", type=int, default=1, metavar="N",
                   help="before failing, time the failing suites again with twice the runs, up to N times; "
                   "fail only if they still fail (default: 1)")

    for sp in (t, c):
        sp.add_argument("-n", "--workers", type=int, default=4, help="workers for the parallel rows (default: 4)")
        sp.add_argument("--runs", type=int, default=None, help="timed runs per command (default: 3 for table, 5 for check)")
        sp.add_argument("--json", metavar="FILE", help="also save the medians as JSON")
        sp.add_argument("-v", "--verbose", action="store_true", help="show progress")
    args = p.parse_args(argv)
    if args.job == "check":
        unknown = [s for s in map(str.strip, args.suites.split(",")) if s and s not in SUITES]
        if unknown:
            p.error(f"unknown suite(s): {', '.join(unknown)}")
    return table_job(args) if args.job == "table" else check_job(args)


if __name__ == "__main__":
    raise SystemExit(main())
