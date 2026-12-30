"""Run real projects' test suites under pytest and ``ok --pytest-compat``.

For each project this checks that every test gets the same outcome under
both runners and that both list the same tests with ``--collect-only``,
then times both, and records what was run: the project's commit and
version, ok's version and commit, pytest's version, the machine and the
date.

    python bench/real_suites.py run                    # all the suites
    python bench/real_suites.py run --suite flask      # just one (repeatable)
    python bench/real_suites.py run --write            # ...and update the docs
    python bench/real_suites.py write                  # docs from the saved results
    python bench/real_suites.py prepare                # clone and install only

``run`` clones each project at the commit pinned in SUITES below (or
``--latest`` for its newest commit), builds a virtual environment for it in
the work directory (default ``~/.cache/ok-real-suites``) with the project's
own test dependencies, ok from this checkout and pytest-xdist, and reuses it
on later runs. It uses uv when it's on PATH and pip otherwise. Pydantic
builds pydantic-core from source, so it needs a Rust toolchain.

Results go to ``bench/real_suites_results.json``, one entry per suite, so a
run of one suite keeps the others. ``--write`` (or ``write``) renders them
into docs/real-suites.md, the short table into README.md and
docs/ok-vs-pytest.md, and the listing table into docs/ok-vs-pytest.md, between ``<!-- real-suites:...:start/end -->`` markers.

Timing runs are interleaved (one run of every command, then the next round)
after one untimed warm-up round, and the median is used. Times are wall time
of the whole command, launch to exit.

Standard library only, like bench.py.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
RESULTS = os.path.join(HERE, "real_suites_results.json")
DOC = os.path.join(REPO, "docs", "real-suites.md")
SHORT_TABLE_FILES = [os.path.join(REPO, "README.md"), os.path.join(REPO, "docs", "ok-vs-pytest.md")]
DEFAULT_WORKDIR = os.path.join(os.path.expanduser("~"), ".cache", "ok-real-suites")

# --- the suites --------------------------------------------------------------
#
# install: arguments for one ``pip install`` (uv pip or pip), run in the
# project's checkout. Each project's own test dependencies, as its CI
# installs them. ok (from this checkout) and pytest-xdist are added to every
# environment.
#
# parallel: False when the suite can't run with more than one worker under
# either runner. xdist: False when pytest-xdist can't run it but ok -n 4 can.

SUITES = {
    "flask": {
        "title": "Flask",
        "url": "https://github.com/pallets/flask",
        "commit": "49943b5a94413a530761350f04e896f76e8d620e",
        "packages": ["flask"],
        "install": ["-e", ".", "--group", "tests"],
        "tests": "tests",
        "parallel": True,
        "xdist": True,
    },
    "httpx": {
        "title": "httpx",
        "url": "https://github.com/encode/httpx",
        "commit": "e347fb5e93b91f7cf63a575f595f33db8d90fe20",
        "packages": ["httpx"],
        "install": ["-r", "requirements.txt"],
        "tests": "tests",
        # A session fixture starts a server on fixed port 8000, so a second
        # worker waits for it forever, under pytest-xdist and ok alike.
        "parallel": False,
        "parallel_why": "fixed port",
        "xdist": False,
    },
    "fastapi": {
        "title": "FastAPI",
        "url": "https://github.com/fastapi/fastapi",
        "commit": "7cc661ea2f63568045e62e654fb1f5dc7beabc71",
        "packages": ["fastapi"],
        # The "all" extra, as FastAPI's CI installs it.
        "install": ["-e", ".[all]", "--group", "tests"],
        "tests": "tests",
        "parallel": True,
        "xdist": True,
    },
    "pydantic": {
        "title": "Pydantic",
        "url": "https://github.com/pydantic/pydantic",
        "commit": "fb76d3a1accd9ecd7ba8782362b4844cec228d8c",
        "packages": ["pydantic", "pydantic-core"],
        # pydantic-core lives in the same repo and is built from it.
        "install": [
            "-e", "./pydantic-core", "-e", ".",
            "--group", "dev", "--group", "testing-extra",
            "--group", "pydantic-core/pyproject.toml:testing-extra",
        ],
        "tests": "tests",
        "parallel": True,
        # Some test ids hold memory addresses, so xdist's workers collect
        # "different" tests and stop. ok's workers don't need to agree.
        "xdist": False,
        "xdist_why": "ids differ per worker",
    },
    "cards": {
        "title": "Cards",
        "url": "https://github.com/okken/cards",
        "commit": "6b483d06468c936f4190e524174fa50997f07256",
        "packages": ["cards"],
        "install": ["-e", ".[test]"],
        "tests": "tests",
        "parallel": True,
        "xdist": True,
    },
}

MODES = ["pytest", "pytest -n 4", "ok -n 0", "ok -n 4"]

# --- running things ----------------------------------------------------------


def sh(cmd: list[str], cwd: str | None = None, env: dict | None = None, timeout: float | None = None,
       check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise SystemExit(f"failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout[-3000:]}{proc.stderr[-3000:]}")
    return proc


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def checkout(name: str, spec: dict, workdir: str, latest: bool) -> str:
    """Clone the project if needed and check out its pinned (or newest) commit."""
    path = os.path.join(workdir, "suites", name)
    if not os.path.isdir(os.path.join(path, ".git")):
        log(f"{name}: cloning {spec['url']}")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        sh(["git", "clone", "-q", "--filter=blob:none", spec["url"], path], timeout=1800)
    if latest:
        sh(["git", "fetch", "-q", "origin"], cwd=path, timeout=600)
        target = sh(["git", "rev-parse", "origin/HEAD"], cwd=path).stdout.strip()
    else:
        target = spec["commit"]
        if sh(["git", "cat-file", "-e", f"{target}^{{commit}}"], cwd=path, check=False).returncode != 0:
            sh(["git", "fetch", "-q", "origin"], cwd=path, timeout=600)
    sh(["git", "checkout", "-q", "--detach", target], cwd=path)
    return path


def venv_python(venv: str) -> str:
    return os.path.join(venv, "Scripts" if os.name == "nt" else "bin", "python")


def usable_uv() -> str | None:
    """uv, if it's new enough for ``uv pip install --group FILE:GROUP``; otherwise pip is used."""
    uv = shutil.which("uv")
    if not uv:
        return None
    m = re.search(r"(\d+)\.(\d+)", sh([uv, "--version"], check=False).stdout)
    return uv if m and (int(m.group(1)), int(m.group(2))) >= (0, 8) else None


def check_tools(names: list[str]) -> None:
    """Say up front what's missing, rather than failing partway through a long run."""
    missing = []
    if not shutil.which("git"):
        missing.append("git")
    if "pydantic" in names and not shutil.which("cargo"):
        missing.append("a Rust toolchain (cargo), to build pydantic-core: see https://rustup.rs")
    if not usable_uv():
        try:
            import ensurepip  # noqa: F401  (python -m venv needs it to install pip)
        except ImportError:
            missing.append("uv, or a Python with ensurepip for `python -m venv`")
    if missing:
        raise SystemExit("needs " + "; ".join(missing))


def build_env(name: str, spec: dict, path: str, workdir: str, rebuild: bool) -> str:
    """A virtual environment with the project's test deps, ok from this checkout and pytest-xdist."""
    venv = os.path.join(workdir, "venvs", name)
    commit = sh(["git", "rev-parse", "HEAD"], cwd=path).stdout.strip()
    stamp = os.path.join(venv, "ok-real-suites-commit")
    if not rebuild and os.path.exists(stamp) and open(stamp).read().strip() == commit:
        # ok itself is installed editable, so this checkout's changes need no reinstall.
        return venv
    shutil.rmtree(venv, ignore_errors=True)
    log(f"{name}: building environment (this can take a while)")
    uv = usable_uv()
    extra = ["-e", REPO, "pytest-xdist"]
    if uv:
        # --no-config: the projects pin uv versions and settings for their own CI.
        sh([uv, "venv", "--no-config", "-q", "--python", sys.executable, venv], timeout=600)
        sh([uv, "pip", "install", "--no-config", "-q", "--python", venv_python(venv), *spec["install"], *extra],
           cwd=path, timeout=3600)
    else:
        sh([sys.executable, "-m", "venv", venv], timeout=600)
        # pip 25.1 is the first to install dependency groups (--group).
        sh([venv_python(venv), "-m", "pip", "install", "-q", "--upgrade", "pip>=25.1"], timeout=600)
        sh([venv_python(venv), "-m", "pip", "install", "-q", *spec["install"], *extra], cwd=path, timeout=3600)
    with open(stamp, "w") as f:
        f.write(commit + "\n")
    return venv


def run_env() -> dict:
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("FORCE_COLOR", None)
    # Without .pyc files and ok's listing cache, the timings would be of something else.
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    # Cards' own settings would point its tests at the developer's real cards.
    for name in [n for n in env if n.startswith("CARDS_")]:
        del env[name]
    return env


# --- outcomes ----------------------------------------------------------------

# A pytest plugin that writes {nodeid: outcome} to $OK_REAL_SUITES_OUT.
PLUGIN = '''
import json, os
_res = {}

def pytest_collectreport(report):
    if report.failed:
        _res[report.nodeid or "<collect>"] = "error"
    elif report.skipped and report.nodeid.endswith(".py"):
        _res[report.nodeid + "::<module>"] = "skipped"

def pytest_runtest_logreport(report):
    nid, when, xf = report.nodeid, report.when, hasattr(report, "wasxfail")
    if when == "setup":
        if report.failed:
            _res[nid] = "error"
        elif report.skipped:
            _res[nid] = "xfailed" if xf else "skipped"
    elif when == "call":
        if report.passed:
            _res[nid] = "xpassed" if xf else "passed"
        elif report.failed:
            _res[nid] = "failed"
        elif report.skipped:
            _res[nid] = "xfailed" if xf else "skipped"
    elif when == "teardown" and report.failed:
        _res[nid] = "error"

def pytest_sessionfinish(session):
    out = os.environ.get("OK_REAL_SUITES_OUT")
    if out and not hasattr(session.config, "workerinput"):
        with open(out, "w") as f:
            json.dump(_res, f, indent=0)
'''

OK_WORDS = {"PASSED": "passed", "FAILED": "failed", "ERROR": "error", "SKIPPED": "skipped",
            "XFAIL": "xfailed", "XPASS": "xpassed"}
OK_LINE = re.compile(r"^(\S.*?) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: \(.*)?$")
ADDRESS = re.compile(r"0x[0-9a-f]+")


def read_ok_outcomes(text: str) -> dict[str, str]:
    res = {}
    for line in text.splitlines():
        m = OK_LINE.match(line)
        if m and "::" in m.group(1) and not line.startswith("_____"):
            res[m.group(1)] = OK_WORDS[m.group(2)]
    return res


def compare_outcomes(pt: dict[str, str], ok: dict[str, str]) -> dict:
    """Match outcomes by node id.

    Ids with memory addresses differ between any two runs, and so can ids
    built from set reprs; those are matched by counting outcomes per test
    function instead. pytest reports a skipped module once, ok reports each
    test in it; those are left out of both sides.
    """
    pt = {ADDRESS.sub("0x?", k): v for k, v in pt.items()}
    ok = {ADDRESS.sub("0x?", k): v for k, v in ok.items()}
    skipped_files = {k.split("::")[0] for k, v in pt.items() if k.endswith("::<module>") and v == "skipped"}
    pt = {k: v for k, v in pt.items() if not k.endswith("::<module>")}
    module_skips = {k for k, v in ok.items() if v == "skipped" and k.split("::")[0] in skipped_files}
    ok = {k: v for k, v in ok.items() if k not in module_skips}
    both = set(pt) & set(ok)
    differ = sorted(k for k in both if pt[k] != ok[k])

    def per_function(d):
        c = collections.Counter()
        for k, v in d.items():
            c[(k.split("[")[0], v)] += 1
        return c

    only_pt = {k: pt[k] for k in set(pt) - set(ok)}
    only_ok = {k: ok[k] for k in set(ok) - set(pt)}
    fp, fo = per_function(only_pt), per_function(only_ok)
    by_function = sum(min(n, fo.get(key, 0)) for key, n in fp.items())
    unmatched = sorted(f"{fn} {outcome}: pytest {fp.get((fn, outcome), 0)}, ok {fo.get((fn, outcome), 0)}"
                       for fn, outcome in set(fp) | set(fo) if fp.get((fn, outcome), 0) != fo.get((fn, outcome), 0))
    same = len(both) - len(differ) + by_function
    return {
        "pytest": dict(collections.Counter(pt.values())),
        "ok": dict(collections.Counter(ok.values())),
        "tests": len(pt),
        "same": same,
        "different": len(pt) - same,
        "ids_matched_by_function": by_function,
        "module_skip_files": len(skipped_files),
        "differences": [f"{pt[k]} -> {ok[k]}: {k}" for k in differ][:50],
        "unmatched": unmatched[:50],
    }


def outcomes(name: str, spec: dict, path: str, venv: str, workdir: str, timeout: float) -> dict:
    tools = os.path.join(workdir, "tools")
    os.makedirs(tools, exist_ok=True)
    with open(os.path.join(tools, "ok_real_suites_plugin.py"), "w") as f:
        f.write(PLUGIN)
    out = os.path.join(workdir, "results", f"{name}-pytest-outcomes.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    env = run_env()
    env["OK_REAL_SUITES_OUT"] = out
    env["PYTHONPATH"] = tools + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    log(f"{name}: outcomes under pytest")
    sh([venv_python(venv), "-m", "pytest", "-p", "ok_real_suites_plugin", "-p", "no:cacheprovider", "-q", spec["tests"]],
       cwd=path, env=env, timeout=timeout, check=False)
    log(f"{name}: outcomes under ok")
    proc = sh([venv_python(venv), "-m", "ok", "--pytest-compat", "-n", "0", "-v", spec["tests"]],
              cwd=path, env=run_env(), timeout=timeout, check=False)
    with open(os.path.join(workdir, "results", f"{name}-ok-run.txt"), "w") as f:
        f.write(proc.stdout + proc.stderr)
    return compare_outcomes(json.load(open(out)), read_ok_outcomes(proc.stdout))


# --- listing ------------------------------------------------------------------


def read_pytest_ids(text: str) -> list[str]:
    """Node ids from ``pytest --collect-only -q``: one per line, before the summary."""
    return [ln for ln in text.splitlines() if "::" in ln and not ln.startswith((" ", "ERROR", "_", "=", "!"))]


def read_ok_listing(text: str) -> tuple[list[str], int]:
    """(ids, errors) from ``ok --collect-only --json``."""
    ids, errors = [], 0
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("event") == "collected":
            ids.append(event["id"])
        elif event.get("event") == "error":
            errors += 1
    return ids, errors


def compare_listings(pt: list[str], ok: list[str]) -> dict:
    """Match the ids both runners list, by id and then (for ids that change per run) by count per test."""
    pt_set = collections.Counter(ADDRESS.sub("0x?", k) for k in pt)
    ok_set = collections.Counter(ADDRESS.sub("0x?", k) for k in ok)
    both = sum((pt_set & ok_set).values())
    only_pt, only_ok = pt_set - ok_set, ok_set - pt_set

    def per_function(c):
        out = collections.Counter()
        for k, n in c.items():
            out[k.split("[")[0]] += n
        return out

    fp, fo = per_function(only_pt), per_function(only_ok)
    by_function = sum(min(n, fo.get(fn, 0)) for fn, n in fp.items())
    unmatched = sorted(f"{fn}: pytest {fp.get(fn, 0)}, ok {fo.get(fn, 0)}"
                       for fn in set(fp) | set(fo) if fp.get(fn, 0) != fo.get(fn, 0))
    return {
        "pytest": len(pt),
        "ok": len(ok),
        "same": both + by_function,
        "ids_matched_by_function": by_function,
        "unmatched": unmatched[:50],
    }


def listing(name: str, spec: dict, path: str, venv: str, workdir: str, timeout: float) -> dict:
    """Check that ``ok --pytest-compat --collect-only`` lists the tests ``pytest --collect-only`` does."""
    results = os.path.join(workdir, "results")
    os.makedirs(results, exist_ok=True)
    log(f"{name}: listing under pytest and ok")
    # pytest stops listing at a collection error unless told to go on; ok always goes on.
    pt = sh([venv_python(venv), "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
             "--continue-on-collection-errors", spec["tests"]],
            cwd=path, env=run_env(), timeout=timeout, check=False)
    clear_listing_cache(path, spec)
    ok = sh([venv_python(venv), "-m", "ok", "--pytest-compat", "--collect-only", "--json", spec["tests"]],
            cwd=path, env=run_env(), timeout=timeout, check=False)
    for tool, proc in (("pytest", pt), ("ok", ok)):
        with open(os.path.join(results, f"{name}-{tool}-collect.txt"), "w") as f:
            f.write(proc.stdout + proc.stderr)
    ok_ids, errors = read_ok_listing(ok.stdout)
    out = compare_listings(read_pytest_ids(pt.stdout), ok_ids)
    out["ok_errors"] = errors
    return out


def clear_listing_cache(path: str, spec: dict) -> None:
    """Remove ok's cached --pytest-compat listings, so the next listing imports every file."""
    for directory, _, files in os.walk(os.path.join(path, spec["tests"])):
        if os.path.basename(directory) == "__pycache__":
            for f in files:
                if ".ok-list" in f and f.endswith("-compat.json"):
                    os.remove(os.path.join(directory, f))


# --- timings -----------------------------------------------------------------


def commands(spec: dict, venv: str) -> dict[str, list[str]]:
    py, tests = venv_python(venv), spec["tests"]
    pytest, ok = [py, "-m", "pytest"], [py, "-m", "ok"]
    cmds = {
        "pytest": [*pytest, "-q", "-p", "no:cacheprovider", tests],
        "pytest -n 4": [*pytest, "-q", "-p", "no:cacheprovider", "-n", "4", tests],
        "ok -n 0": [*ok, "--pytest-compat", "-n", "0", tests],
        "ok -n 4": [*ok, "--pytest-compat", "-n", "4", tests],
        "pytest --collect-only": [*pytest, "-q", "-p", "no:cacheprovider", "--collect-only", tests],
        # Run in this order in each round: the first clears ok's listing cache
        # (see NO_LISTING_CACHE) and fills it again, so the second reads it.
        "ok --collect-only": [*ok, "--pytest-compat", "--collect-only", tests],
        "ok --collect-only, cached": [*ok, "--pytest-compat", "--collect-only", tests],
    }
    if not spec["parallel"]:
        del cmds["pytest -n 4"], cmds["ok -n 4"]
    elif not spec["xdist"]:
        del cmds["pytest -n 4"]
    return cmds


NO_LISTING_CACHE = {"ok --collect-only"}  # timed with ok's listing cache cleared first
LISTING_MODES = ["pytest --collect-only", "ok --collect-only", "ok --collect-only, cached"]

FIRST = re.compile(r"first result after (\d+)ms")
COLOR = re.compile(r"\x1b\[[0-9;]*m")  # for suites whose settings force color, like Cards'
SUMMARY = re.compile(r"\d+ (passed|failed|skipped|xfailed|error|errors|tests? collected)")


def timings(name: str, spec: dict, path: str, venv: str, rounds: int, warmup: int, timeout: float) -> dict:
    cmds = commands(spec, venv)
    walls: dict[str, list[float]] = {label: [] for label in cmds}
    firsts: dict[str, list[float]] = {label: [] for label in cmds}
    summaries: dict[str, str] = {}
    for r in range(warmup + rounds):
        for label, cmd in cmds.items():
            if label in NO_LISTING_CACHE:
                clear_listing_cache(path, spec)
            start = time.perf_counter()
            try:
                proc = subprocess.run(cmd, cwd=path, env=run_env(), capture_output=True, text=True, timeout=timeout)
                text = proc.stdout + proc.stderr
            except subprocess.TimeoutExpired:
                text = "timed out"
            wall = time.perf_counter() - start
            text = COLOR.sub("", text)
            lines = [ln.strip(" =") for ln in text.splitlines() if SUMMARY.search(ln)]
            summary = lines[-1] if lines else (text.strip().splitlines() or ["?"])[-1]
            what = "warm-up" if r < warmup else f"round {r - warmup + 1}"
            log(f"{name}: {what}: {label}: {wall:.2f}s | {summary}")
            if r < warmup:
                continue
            walls[label].append(wall)
            m = FIRST.search(text)
            if m:
                firsts[label].append(int(m.group(1)) / 1000)
            summaries[label] = summary
    return {
        label: {
            "median": statistics.median(walls[label]),
            "runs": [round(w, 3) for w in walls[label]],
            "first_result": statistics.median(firsts[label]) if firsts[label] else None,
            "summary": summaries.get(label, ""),
        }
        for label in cmds
    }


# --- what was run ------------------------------------------------------------


def versions(venv: str, packages: list[str]) -> dict[str, str]:
    names = [*packages, "pytest", "pytest-xdist"]
    code = ("import importlib.metadata as m, json, sys\n"
            "out = {}\n"
            "for n in sys.argv[1:]:\n"
            "    try: out[n] = m.version(n)\n"
            "    except m.PackageNotFoundError: out[n] = None\n"
            "print(json.dumps(out))")
    return json.loads(sh([venv_python(venv), "-c", code, *names]).stdout)


def ok_info() -> dict:
    # From pyproject.toml: the Python running this script needn't have ok installed.
    with open(os.path.join(REPO, "pyproject.toml"), encoding="utf-8") as f:
        version = re.search(r'^version = "([^"]+)"', f.read(), re.M).group(1)
    info = {"version": version, "commit": None, "dirty": None}
    git = sh(["git", "rev-parse", "HEAD"], cwd=REPO, check=False)
    if git.returncode == 0:
        info["commit"] = git.stdout.strip()
        status = sh(["git", "status", "--porcelain", "--untracked-files=no", "--", "src"], cwd=REPO, check=False)
        info["dirty"] = bool(status.stdout.strip())
    return info


def machine_info() -> dict:
    cpu, ram = platform.processor() or platform.machine(), None
    if sys.platform.startswith("linux"):
        try:
            for line in open("/proc/cpuinfo"):
                if line.startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
            for line in open("/proc/meminfo"):
                if line.startswith("MemTotal"):
                    ram = round(int(line.split()[1]) / 1024 / 1024)
                    break
        except OSError:
            pass
    elif sys.platform == "darwin":
        cpu = sh(["sysctl", "-n", "machdep.cpu.brand_string"], check=False).stdout.strip() or cpu
        mem = sh(["sysctl", "-n", "hw.memsize"], check=False).stdout.strip()
        ram = round(int(mem) / 1024 ** 3) if mem.isdigit() else None
    return {
        "os": f"{platform.system()} {platform.release()}",
        "cpu": cpu,
        "cores": os.cpu_count(),
        "ram_gb": ram,
        "python": platform.python_version(),
        "note": os.environ.get("OK_REAL_SUITES_MACHINE", ""),
    }


# --- writing the docs --------------------------------------------------------


def secs(s: float | None) -> str:
    if s is None:
        return "-"
    if s < 1:
        return f"{s:.2f}s"
    return f"{s:.1f}s" if s < 10 else f"{s:.0f}s"


def faster(base: float, new: float) -> str:
    return f"{base / new:.1f}x"


def mode_cell(suite: dict, label: str) -> str:
    t = suite["timings"].get(label)
    if t:
        return secs(t["median"])
    if not suite["timings"]:
        return "-"
    spec = SUITES.get(suite["name"], {})
    why = spec.get("parallel_why") if not spec.get("parallel", True) else spec.get("xdist_why")
    return f"can't ({why})" if why else "-"


def speedup(suite: dict) -> str:
    t = suite["timings"]
    if "pytest" not in t:
        return "-"
    label = min((m for m in ("ok -n 0", "ok -n 4") if m in t), key=lambda m: t[m]["median"])
    return f"{faster(t['pytest']['median'], t[label]['median'])} faster (`{label}`)"


def short_table(results: dict) -> str:
    rows = ["| suite | tests | same outcome | pytest | pytest -n 4 | ok -n 0 | ok -n 4 |",
            "|---|---|---|---|---|---|---|"]
    for name in SUITES:
        s = results["suites"].get(name)
        if not s:
            continue
        o = s["outcomes"]
        rows.append(f"| {s['title']} | {o['tests']:,} | {o['same']:,} | "
                    + " | ".join(mode_cell(s, m) for m in MODES) + " |")
    dates = sorted({s["date"][:10] for s in results["suites"].values()})
    m = next(iter(results["suites"].values()))["machine"]
    when = _date(dates[0]) if len(dates) == 1 else f"{_date(dates[0])} to {_date(dates[-1])}"
    return (f"{m['cores']}-core {m['os'].split()[0]}, Python {m['python']}, {when}; median of "
            f"{_rounds(results)} runs. Details and how to rerun: "
            f"[ok vs pytest on real projects' suites]({{doc}}).\n\n" + "\n".join(rows))


def short_listing_table(results: dict) -> str:
    """How long listing takes: what an editor waits for each time it reloads the tests."""
    rows = ["| suite | tests | pytest | ok, first time | ok, nothing changed |", "|---|---|---|---|---|"]
    for name in SUITES:
        s = results["suites"].get(name)
        if not s or "listing" not in s:
            continue
        t = s["timings"]
        cells = [secs(t[m]["median"]) if m in t else "-" for m in LISTING_MODES]
        rows.append(f"| {s['title']} | {s['listing']['ok']:,} | " + " | ".join(cells) + " |")
    return "\n".join(rows)


def _date(iso: str) -> str:
    d = datetime.date.fromisoformat(iso[:10])
    return f"{d:%B} {d.day} {d.year}"


def _rounds(results: dict) -> str:
    counts = sorted({len(t["runs"]) for s in results["suites"].values() for t in s["timings"].values()}) or [0]
    return str(counts[0]) if len(counts) == 1 else f"{counts[0]} to {counts[-1]}"


def _counts(c: dict) -> str:
    order = ["passed", "failed", "error", "skipped", "xfailed", "xpassed"]
    return ", ".join(f"{c[k]:,} {k}" for k in order if c.get(k))


def full_block(results: dict) -> str:
    out = []
    machines = {json.dumps(s["machine"], sort_keys=True) for s in results["suites"].values()}
    m = next(iter(results["suites"].values()))["machine"]
    oks = {(s["ok"]["version"], s["ok"]["commit"], s["ok"]["dirty"]) for s in results["suites"].values()}
    out.append("### This run\n")
    machine = (f"{m['cpu']}, {m['cores']} cores, {m['ram_gb']} GB RAM, {m['os']}, Python {m['python']}"
               + (f" ({m['note']})" if m.get("note") else ""))
    out.append(f"* **Machine:** {machine}" + ("" if len(machines) == 1 else " (suites were run on different machines; this is the first)"))
    for version, commit, dirty in sorted(oks, key=str):
        out.append(f"* **ok:** {version}, commit {commit[:7] if commit else 'unknown'}"
                   + (" with uncommitted changes" if dirty else ""))
    out.append("")
    out.append("| suite | commit | date | versions |")
    out.append("|---|---|---|---|")
    for name in SUITES:
        s = results["suites"].get(name)
        if not s:
            continue
        vs = ", ".join(f"{k} {v}" for k, v in s["versions"].items() if v)
        url = f"{s['url']}/commit/{s['commit']}"
        out.append(f"| {s['title']} | [{s['commit'][:7]}]({url}) | {s['date'][:16].replace('T', ' ')} UTC | {vs} |")

    out.append("\n### Outcomes\n")
    out.append("Each test's outcome under pytest, matched by node id with its outcome under `ok --pytest-compat -n 0`.\n")
    out.append("| suite | tests | same outcome | different | pytest | ok |")
    out.append("|---|---|---|---|---|---|")
    for name in SUITES:
        s = results["suites"].get(name)
        if not s:
            continue
        o = s["outcomes"]
        out.append(f"| {s['title']} | {o['tests']:,} | {o['same']:,} | {o['different']:,} | "
                   f"{_counts(o['pytest'])} | {_counts(o['ok'])} |")
    notes = []
    for name in SUITES:
        s = results["suites"].get(name)
        if not s:
            continue
        o = s["outcomes"]
        if o["ids_matched_by_function"]:
            notes.append(f"* {s['title']}: {o['ids_matched_by_function']} ids hold memory addresses or set order, "
                         "which change from run to run; they are matched by counting outcomes per test function.")
        if o["module_skip_files"]:
            notes.append(f"* {s['title']}: {o['module_skip_files']} files are skipped at module level; pytest "
                         "reports each such file once and ok each test in it, so those are left out of both counts.")
        for d in o["differences"][:10] + o["unmatched"][:10]:
            notes.append(f"* {s['title']} differs: `{d}`")
    if notes:
        out.append("")
        out.extend(notes)

    out.append("\n### Timings\n")
    out.append(f"Wall time of the whole command, median of {_rounds(results)} runs after a warm-up run.\n")
    out.append("| suite | " + " | ".join(MODES) + " | fastest ok vs pytest |")
    out.append("|---|" + "---|" * (len(MODES) + 1))
    for name in SUITES:
        s = results["suites"].get(name)
        if not s:
            continue
        out.append(f"| {s['title']} | " + " | ".join(mode_cell(s, m) for m in MODES) + f" | {speedup(s)} |")
    out.append("\nTime to the first test result:\n")
    out.append("| suite | `pytest --collect-only` | ok's first result (`ok -n 0`) |")
    out.append("|---|---|---|")
    for name in SUITES:
        s = results["suites"].get(name)
        if not s:
            continue
        t = s["timings"]
        collect, first = t.get("pytest --collect-only"), t.get("ok -n 0")
        out.append(f"| {s['title']} | {secs(collect['median'] if collect else None)} | "
                   f"{secs(first['first_result'] if first else None)} |")
    block = listing_block(results)
    if block:
        out.append(block)
    return "\n".join(out)


def listing_block(results: dict) -> str:
    """Listing tests: the same ids under both runners, and how long each takes."""
    suites = [results["suites"][n] for n in SUITES if n in results["suites"]]
    if not any("listing" in s for s in suites):
        return ""  # results from before the script checked listing
    out = ["\n### Listing tests\n",
           "`pytest --collect-only -q` and `ok --pytest-compat --collect-only`. Same ids counts the "
           "tests both list, matched by node id. `ok --collect-only` is timed with ok's listing cache "
           "cleared first (`.pyc` files are kept, as they are for pytest); cached is the next listing, "
           "with nothing changed.\n",
           "| suite | pytest lists | ok lists | same ids | " + " | ".join(f"`{m}`" for m in LISTING_MODES) + " |",
           "|---|---|---|---|" + "---|" * len(LISTING_MODES)]
    notes = []
    for s in suites:
        li = s.get("listing")
        if not li:
            continue
        t = s["timings"]
        cells = [secs(t[m]["median"]) if m in t else "-" for m in LISTING_MODES]
        out.append(f"| {s['title']} | {li['pytest']:,} | {li['ok']:,} | {li['same']:,} | " + " | ".join(cells) + " |")
        if li["ids_matched_by_function"]:
            notes.append(f"* {s['title']}: {li['ids_matched_by_function']} ids hold memory addresses or set order; "
                         "they are matched by counting ids per test function.")
        if li.get("ok_errors"):
            notes.append(f"* {s['title']}: ok reported {li['ok_errors']} tests it couldn't list.")
        for d in li["unmatched"][:10]:
            notes.append(f"* {s['title']} lists differently: `{d}`")
    if notes:
        out.append("")
        out.extend(notes)
    return "\n".join(out)


def replace_block(path: str, name: str, body: str) -> bool:
    start, end = f"<!-- real-suites:{name}:start -->", f"<!-- real-suites:{name}:end -->"
    text = open(path).read()
    if start not in text or end not in text:
        return False
    head, rest = text.split(start, 1)
    _, tail = rest.split(end, 1)
    with open(path, "w") as f:
        f.write(f"{head}{start}\n{body}\n{end}{tail}")
    return True


def write_docs(results: dict) -> None:
    if not results["suites"]:
        raise SystemExit("no results yet: run `python bench/real_suites.py run` first")
    if not replace_block(DOC, "results", full_block(results)):
        raise SystemExit(f"no real-suites:results markers in {DOC}")
    log(f"wrote {os.path.relpath(DOC, REPO)}")
    for path in SHORT_TABLE_FILES:
        doc = os.path.relpath(DOC, os.path.dirname(path)).replace(os.sep, "/")
        if replace_block(path, "table", short_table(results).replace("{doc}", doc)):
            log(f"wrote {os.path.relpath(path, REPO)}")
        replace_block(path, "listing", short_listing_table(results))


def load_results(path: str) -> dict:
    if os.path.exists(path):
        return json.load(open(path))
    return {"suites": {}}


# --- main --------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("command", choices=["run", "write", "prepare"])
    p.add_argument("--suite", action="append", choices=list(SUITES), help="run only this suite (repeatable)")
    p.add_argument("--workdir", default=os.environ.get("OK_REAL_SUITES_DIR", DEFAULT_WORKDIR),
                   help=f"where checkouts and environments go (default {DEFAULT_WORKDIR})")
    p.add_argument("--latest", action="store_true", help="each project's newest commit instead of the pinned one")
    p.add_argument("--rebuild", action="store_true", help="rebuild the environments")
    p.add_argument("--rounds", type=int, default=3, help="timed runs of each command (default 3)")
    p.add_argument("--warmup", type=int, default=1, help="untimed runs first (default 1)")
    p.add_argument("--no-timings", action="store_true", help="check outcomes only")
    p.add_argument("--timeout", type=float, default=1800, help="seconds allowed per command")
    p.add_argument("--json", default=RESULTS, help="results file (default bench/real_suites_results.json)")
    p.add_argument("--write", action="store_true", help="update the docs after running")
    args = p.parse_args(argv)

    if args.command == "write":
        write_docs(load_results(args.json))
        return 0

    results = load_results(args.json)
    names = args.suite or list(SUITES)
    check_tools(names)
    info, mach = ok_info(), machine_info()
    for name in names:
        spec = SUITES[name]
        path = checkout(name, spec, args.workdir, args.latest)
        venv = build_env(name, spec, path, args.workdir, args.rebuild)
        if args.command == "prepare":
            continue
        entry = {
            "name": name,
            "title": spec["title"],
            "url": spec["url"],
            "commit": sh(["git", "rev-parse", "HEAD"], cwd=path).stdout.strip(),
            "commit_date": sh(["git", "log", "-1", "--format=%cs"], cwd=path).stdout.strip(),
            "date": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "versions": versions(venv, spec["packages"]),
            "ok": info,
            "machine": mach,
            "outcomes": outcomes(name, spec, path, venv, args.workdir, args.timeout),
        }
        entry["listing"] = listing(name, spec, path, venv, args.workdir, args.timeout)
        o, li = entry["outcomes"], entry["listing"]
        log(f"{name}: {o['same']:,} of {o['tests']:,} tests have the same outcome")
        log(f"{name}: pytest lists {li['pytest']:,} tests, ok {li['ok']:,}; {li['same']:,} the same")
        entry["timings"] = ({} if args.no_timings
                            else timings(name, spec, path, venv, args.rounds, args.warmup, args.timeout))
        results["suites"][name] = entry
        with open(args.json, "w") as f:
            json.dump(results, f, indent=1, sort_keys=True)
            f.write("\n")
        print(json.dumps({name: {"outcomes": {k: o[k] for k in ("tests", "same", "different")},
                                 "listing": {k: li[k] for k in ("pytest", "ok", "same", "ok_errors")},
                                 "timings": {k: round(v["median"], 2) for k, v in entry["timings"].items()}}}))
    if args.write and args.command == "run":
        write_docs(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
