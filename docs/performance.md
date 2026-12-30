# Performance

How ok's speed compares to pytest's, on a made-up suite of tiny tests and on
real projects' suites. All timings are wall time. Nothing has been timed on
Windows yet.

pytest does a lot more than ok (plugins, hooks, assertion rewriting by
default), so this isn't a fair fight, but it shows the effect of not
collecting first.

## Tiny tests

<!-- bench:table:start -->
3,000 tests in 300 files (30 directories with the same ten file names), on a
4-core Linux, Python 3.13.18, pytest 9.2.0, pytest-xdist 3.9.0, pytest run with
`--import-mode=importlib` (needed for duplicate file names), December 24 2026.
Median of 3 runs; "first test starts" is from launch until the first
test's body runs. Made by `python bench/bench.py table --write`.

| | wall, trivial tests | first test starts | wall, 2ms tests |
|---|---|---|---|
| `ok -n 0` | 162ms | 46ms | 6.68s |
| `ok -n 4` | 132ms | 54ms | 1.77s |
| `pytest` | 1.40s | 459ms | 8.43s |
| `pytest -n 4` | 1.82s | 758ms | 3.15s |
<!-- bench:table:end -->

With tests this small, starting workers costs pytest more than it saves. ok
sends fast tests to its workers in small groups and reads their results in
bulk, so `-n 4` is the faster of its two here; with 30,000 trivial tests it
takes 0.57s against 0.69s for `-n 0`. A run of a single test still pays about
10ms to start the workers.

## Real projects' suites

These are run unchanged with [`ok --pytest-compat`](pytest-compat.md):

<!-- real-suites:table:start -->
8-core Darwin, Python 3.15.3, December 29 2026; median of 3 to 9 runs. Details and how to rerun: [ok vs pytest on real projects' suites](real-suites.md).

| suite | tests | same outcome | pytest | pytest -n 4 | ok -n 0 | ok -n 4 |
|---|---|---|---|---|---|---|
| Flask | 494 | 494 | 0.93s | 1.1s | 0.63s | 0.35s |
| httpx | 1,418 | 1,418 | 3.7s | can't (fixed port) | 2.4s | can't (fixed port) |
| FastAPI | 5,255 | 5,255 | 63s | 30s | 55s | 18s |
| Pydantic | 17,888 | 17,888 | 55s | can't (ids differ per worker) | 39s | 15s |
| Cards | 478 | 478 | 4.4s | 2.5s | 3.8s | 1.6s |
<!-- real-suites:table:end -->

On these suites most of the time is the tests themselves, so the gap is
smaller than on trivial tests. ok's first result comes well before
`pytest --collect-only` alone finishes.

## Listing tests (`--collect-only`)

An editor such as VS Code lists the tests again whenever it reloads them, so
you wait for this often, not only when you run tests. These are the same
suites on the same machine: `pytest --collect-only` against
`ok --pytest-compat --collect-only`. ok keeps each file's listing, so when
nothing has changed it doesn't import the files again. "First time" is with
that cache empty (`.pyc` files are kept, as they are for pytest).

<!-- real-suites:listing:start -->
| suite | tests | pytest | ok, first time | ok, nothing changed |
|---|---|---|---|---|
| Flask | 494 | 0.29s | 0.22s | 0.09s |
| httpx | 1,418 | 0.49s | 0.31s | 0.08s |
| FastAPI | 5,255 | 3.1s | 2.0s | 0.39s |
| Pydantic | 17,888 | 3.3s | 1.2s | 0.51s |
| Cards | 478 | 0.29s | 0.20s | 0.08s |
<!-- real-suites:listing:end -->

See [ok vs pytest on real projects' suites](real-suites.md) for the versions
behind each number, and how to rerun them.
