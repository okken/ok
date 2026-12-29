# ok vs pytest on real projects' suites

`ok --pytest-compat` runs existing pytest suites unchanged. To check that it
gets the same results as pytest, and to see how much faster it is on tests
people actually write, we run four well-known projects' suites under both:
Flask, httpx, FastAPI and Pydantic. Their tests use most of what pytest
offers: `pytest.raises`, parametrize with `pytest.param` and ids, fixtures
with params and `request`, async tests through anyio, test classes,
`filterwarnings = error`, and plugins such as pytest-mock and hypothesis.

Everything below the "Results" heading is written by
`bench/real_suites.py` from the run it records, so the numbers, versions,
machine and date always belong together.

## Rerunning it

You need git, Python 3.11 or newer (the one you run the script with is the
one each project's environment uses), and a Rust toolchain for Pydantic,
which builds pydantic-core from source (`rustup`, or `brew install rust` on
macOS). uv 0.8 or newer is used when it's on your PATH; otherwise the
script uses `python -m venv` and pip. It works the same on macOS and Linux.

From a checkout of ok:

```
$ python3 bench/real_suites.py prepare            # clone and build the environments, no timing
$ python3 bench/real_suites.py run --write        # all four suites, then update the docs
$ python3 bench/real_suites.py run --suite flask --rounds 1 --warmup 0   # a quick look
$ python3 bench/real_suites.py write              # docs from bench/real_suites_results.json
```

`prepare` clones each project at the commit pinned in the script
(`--latest` takes each project's newest commit instead) and builds a
virtual environment per project in `~/.cache/ok-real-suites` (`--workdir`
or `OK_REAL_SUITES_DIR` to move it), with the project's own test
dependencies, ok from your checkout (editable, so later changes to ok need
no reinstall) and pytest-xdist. `run` does the same if it hasn't been done,
then checks and times the suites. An environment is rebuilt only when its
project's commit changes, or with `--rebuild`.

How long it takes, from the December 23 timings on a 4-core Linux machine:
building the four environments takes several minutes, most of it compiling
pydantic-core. A full `run` takes about 40 minutes, nearly all of it FastAPI
and Pydantic under serial pytest. `--suite flask --suite httpx` takes about
two minutes. Progress goes to stderr as each command finishes. Set
`OK_REAL_SUITES_MACHINE` to a few words about the machine (say, "M2 laptop
on power") to have them shown with the results.

For each suite it:

1. runs pytest with a small plugin that records each test's outcome by node
   id, and `ok --pytest-compat -n 0 -v`, and matches the two;
2. lists the tests with `pytest --collect-only -q` and
   `ok --pytest-compat --collect-only --json`, and matches the ids;
3. times `pytest`, `pytest -n 4`, `ok -n 0`, `ok -n 4` (all with
   `--pytest-compat` for ok), `pytest --collect-only`, and
   `ok --pytest-compat --collect-only` twice: once with ok's listing cache
   cleared first and once reading it. One untimed warm-up round, then
   interleaved rounds, and the median of each;
4. records the project's commit and the installed versions of the project,
   pytest and pytest-xdist, ok's version and commit, the machine, Python
   and the date, in `bench/real_suites_results.json`.

A run of one suite replaces that suite's entry and keeps the others.

## Results

<!-- real-suites:results:start -->
*These are the December 23 2026 results, measured before this script
existed, so they record less than a run of it does. `python
bench/real_suites.py run --write` replaces this section with a dated run.*

* **Machine:** Intel Xeon at 2.8 GHz, 4 cores, 15 GB RAM, Linux (a cloud container), Python 3.13.18
* **ok:** the restart branch with `--pytest-compat` (PR 5); the Pydantic outcomes with assert rewriting (PR 6)
* **Suites:** Flask 49943b5, httpx e347fb5, FastAPI 7cc661e (with its "all" extra), Pydantic fb76d3a (pydantic-core built from the repo)
* **pytest:** 9.2.0 for Flask and Pydantic, 9.1.1 for FastAPI, 8.4.1 for httpx (the versions those repos pin); pytest-xdist 3.9.0

| suite | tests | same outcome | pytest | pytest -n 4 | ok -n 0 | ok -n 4 | ok's first result | `pytest --collect-only` |
|---|---|---|---|---|---|---|---|---|
| Flask | 494 | 494 | 1.6s | 1.4s | 1.2s | 0.5s | 0.2s | 0.4s |
| httpx | 1,418 | 1,418 | 7.3s | can't (fixed port) | 5.3s | can't (fixed port) | 0.3s | 0.7s |
| FastAPI | 5,261 | 5,261 | 94s | 34s | 81s | 22s | 0.6s | 4.6s |
| Pydantic | 17,844 | 17,844 | 87s | can't (ids differ per worker) | 59s | 22s | 0.2s | 4.8s |

Wall time, median of 2 or 3 runs. 4 httpx tests that need the internet
failed under both runners. 27 Pydantic ids hold memory addresses or set
order; their counts per test function match.
<!-- real-suites:results:end -->

## Reading the numbers

**Where the time goes.** FastAPI and Pydantic spend most of their time
inside the tests themselves, building apps and schemas, so `ok -n 0` saves
less there than on Flask or httpx. The big gains come from running in
parallel and from starting tests without a collection phase first.

**Suites that can't run in parallel.** httpx's session fixture starts a
server on fixed port 8000, so a second worker waits for it forever, under
pytest-xdist and ok alike; it is timed in one process only. Pydantic's test
ids hold memory addresses, so pytest-xdist's workers collect "different"
tests and stop. ok's workers don't need to agree on a collection, so
`ok -n 4` runs it.

**Tests that can't overlap.** Some FastAPI tests share `./log.txt` and
`./static`, and mark themselves `xdist_group("workdir_lock")`. ok runs those
on one worker, one at a time; pytest-xdist does with `--dist loadgroup`. The
outcome check runs ok in one process.

**Network.** A few httpx tests reach the internet. On a machine whose only
way out is a proxy, they fail under both runners, because the suite's own
fixture removes the proxy settings.

**Skipped modules.** pytest reports a module skipped at import once, ok
reports each test in it. The outcome check leaves those tests out of both
counts.

**What compat mode doesn't do.** conftest hooks other than
`pytest_addoption` and `pytest_make_parametrize_id`, unittest classes and
doctests. See [Running an existing pytest
suite](../README.md#running-an-existing-pytest-suite).
