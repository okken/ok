# ok vs pytest on real projects' suites

`ok --pytest-compat` runs existing pytest suites unchanged. To check that it
gets the same results as pytest, and to see how much faster it is on tests
people actually write, we run five projects' suites under both:
Flask, httpx, FastAPI, Pydantic and [Cards](https://github.com/okken/cards)
(a to-do list app by ok's author). Their tests use most of what pytest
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
$ python3 bench/real_suites.py run --write        # all the suites, then update the docs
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

How long it takes, from the December 29 run on an 8-core M2 laptop:
building the five environments takes several minutes, much of it compiling
pydantic-core. A full `run` then takes about half an hour, nearly all of it
FastAPI and Pydantic. `--suite flask --suite httpx` takes about a minute.
Progress goes to stderr as each command finishes. Set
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
### This run

* **Machine:** Apple M2, 8 cores, 8 GB RAM, Darwin 25.6.0, Python 3.15.3 (M2 laptop on power)
* **ok:** 0.3.2, commit 634fe9e

| suite | commit | date | versions |
|---|---|---|---|
| Flask | [49943b5](https://github.com/pallets/flask/commit/49943b5a94413a530761350f04e896f76e8d620e) | 2026-12-29 22:29 UTC | flask 3.2.0.dev0, pytest 9.2.0, pytest-xdist 3.9.0 |
| httpx | [e347fb5](https://github.com/encode/httpx/commit/e347fb5e93b91f7cf63a575f595f33db8d90fe20) | 2026-12-29 22:30 UTC | httpx 0.29.0, pytest 8.4.1, pytest-xdist 3.9.0 |
| FastAPI | [7cc661e](https://github.com/fastapi/fastapi/commit/7cc661ea2f63568045e62e654fb1f5dc7beabc71) | 2026-12-29 22:30 UTC | fastapi 0.168.4, pytest 9.1.1, pytest-xdist 3.9.0 |
| Pydantic | [fb76d3a](https://github.com/pydantic/pydantic/commit/fb76d3a1accd9ecd7ba8782362b4844cec228d8c) | 2026-12-29 22:44 UTC | pydantic 2.15.0a0+dev, pydantic-core 2.50.0, pytest 9.2.0, pytest-xdist 3.9.0 |
| Cards | [6b483d0](https://github.com/okken/cards/commit/6b483d06468c936f4190e524174fa50997f07256) | 2026-12-29 22:55 UTC | cards 3.5.0, pytest 9.2.0, pytest-xdist 3.9.0 |

### Outcomes

Each test's outcome under pytest, matched by node id with its outcome under `ok --pytest-compat -n 0`.

| suite | tests | same outcome | different | pytest | ok |
|---|---|---|---|---|---|
| Flask | 494 | 494 | 0 | 494 passed | 494 passed |
| httpx | 1,418 | 1,418 | 0 | 1,417 passed, 1 skipped | 1,417 passed, 1 skipped |
| FastAPI | 5,255 | 5,255 | 0 | 5,245 passed, 10 skipped | 5,245 passed, 10 skipped |
| Pydantic | 17,888 | 17,888 | 0 | 17,323 passed, 4 failed, 525 skipped, 36 xfailed | 17,323 passed, 4 failed, 525 skipped, 36 xfailed |
| Cards | 478 | 478 | 0 | 478 passed | 478 passed |

* FastAPI: 11 files are skipped at module level; pytest reports each such file once and ok each test in it, so those are left out of both counts.
* Pydantic: 28 ids hold memory addresses or set order, which change from run to run; they are matched by counting outcomes per test function.

### Timings

Wall time of the whole command, median of 3 to 9 runs after a warm-up run.

| suite | pytest | pytest -n 4 | ok -n 0 | ok -n 4 | fastest ok vs pytest |
|---|---|---|---|---|---|
| Flask | 0.93s | 1.1s | 0.63s | 0.35s | 2.7x faster (`ok -n 4`) |
| httpx | 3.7s | can't (fixed port) | 2.4s | can't (fixed port) | 1.5x faster (`ok -n 0`) |
| FastAPI | 63s | 30s | 55s | 18s | 3.6x faster (`ok -n 4`) |
| Pydantic | 55s | can't (ids differ per worker) | 39s | 15s | 3.7x faster (`ok -n 4`) |
| Cards | 4.4s | 2.5s | 3.8s | 1.6s | 2.7x faster (`ok -n 4`) |

Time to the first test result:

| suite | `pytest --collect-only` | ok's first result (`ok -n 0`) |
|---|---|---|
| Flask | 0.29s | 0.12s |
| httpx | 0.49s | 0.20s |
| FastAPI | 3.1s | 0.35s |
| Pydantic | 3.3s | 0.16s |
| Cards | 0.29s | 0.08s |

### Listing tests

`pytest --collect-only -q` and `ok --pytest-compat --collect-only`. Same ids counts the tests both list, matched by node id. `ok --collect-only` is timed with ok's listing cache cleared first (`.pyc` files are kept, as they are for pytest); cached is the next listing, with nothing changed.

| suite | pytest lists | ok lists | same ids | `pytest --collect-only` | `ok --collect-only` | `ok --collect-only, cached` |
|---|---|---|---|---|---|---|
| Flask | 494 | 494 | 494 | 0.29s | 0.22s | 0.09s |
| httpx | 1,418 | 1,418 | 1,418 | 0.49s | 0.31s | 0.08s |
| FastAPI | 5,255 | 5,255 | 5,255 | 3.1s | 2.0s | 0.39s |
| Pydantic | 17,888 | 17,888 | 17,888 | 3.3s | 1.2s | 0.51s |
| Cards | 478 | 478 | 478 | 0.29s | 0.20s | 0.08s |

* Pydantic: 22 ids hold memory addresses or set order; they are matched by counting ids per test function.
<!-- real-suites:results:end -->

## Reading the numbers

**Where the time goes.** FastAPI and Pydantic spend most of their time
inside the tests themselves, building apps and schemas, so `ok -n 0` saves
less there than on Flask or httpx (on FastAPI least of all). The big gains come from running in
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
