# Contributing

## Running the tests

ok tests itself:

```
$ ok tests
```

To run the tests on every supported Python (3.11 through 3.15, plus the
free-threaded 3.14t and 3.15t), use
[tox](https://tox.wiki). With [uv](https://docs.astral.sh/uv/) you don't
need to install anything first; tox-uv makes the environments fast to build:

```
$ uvx --with tox-uv tox -p auto      # all versions, in parallel
$ uvx --with tox-uv tox -e py312     # one version
$ uvx --with tox-uv tox -e py315t    # free-threaded 3.15
$ uvx --with tox-uv tox -e coverage  # coverage report, plus htmlcov/index.html
```

Some code only runs on one OS or Python version. To combine them, run
`tox -e coverage-run` on each, put all the `.coverage.*` files in one checkout
and run `tox -e coverage-report`. The `tests` workflow does this for Linux and
Windows and puts the combined report in the run's summary and in a comment on
the pull request. It fails if the combined total is below 100%, so cover new
lines with a test, or mark one that can't be tested with `# pragma: no cover`
and the reason. A run on one machine shows less than 100%, as it can't reach
the other OS's lines. Runs on `main` update the coverage badge in the README.

Versions that aren't installed are skipped. The `tests` GitHub workflow runs
the same tox environments: all of them on Linux, and 3.11, 3.15 and 3.15t on
Windows. macOS is off there for now, so run tox on a Mac.

## Documentation

The pages in `docs/` are published at [okken.github.io/ok](https://okken.github.io/ok/)
when a change to them reaches `main`. People read them on GitHub too, so use
Markdown that works in both places, and indent anything nested in a list by
four spaces. A new page also needs a line in `nav` in `zensical.toml` and
one in `docs/llms.txt`, the list of pages for coding agents.

```
$ uvx --with tox-uv tox -e docs            # build into site/, failing on broken links
$ uvx --with tox-uv tox -e docs -- serve   # show it at http://localhost:8000
```

## Speed checks

`bench/bench.py` builds sample suites in a temporary directory and times ok
from this checkout against pytest, and against ok at any git ref. It needs
only Python; install `pytest` and `pytest-xdist` to get the pytest columns.

```
$ python bench/bench.py check                       # fail if ok is slower than pytest
$ python bench/bench.py check --against HEAD~3       # ...or more than 10% slower than 3 commits ago
$ python bench/bench.py check --against v0.2.0 --max-slowdown 5
$ python bench/bench.py table --write               # refresh the table in docs/performance.md
```

`check` runs five suites (one test, 3,000 trivial tests, 1,200 fixture
tests, 400 tests that each wait 10ms, 3,000 tests that each do 20µs of work)
and takes about 2 minutes with `--against`. It also checks target 4 from the
speed targets: with 4 workers, the suites whose tests do no work may take at
most 40ms longer than with none (the cost of starting workers), the 20µs
suite must be faster with workers, and the waiting suite must finish in 1.15s. Both copies of ok run on the same machine in the same run, with
runs interleaved, so the comparison holds up on a busy laptop. Differences
under 10ms are ignored. `--suites startup,trivial --runs 3` makes it quicker.
`table` takes a few minutes, mostly pytest on the 2ms tests.

Every pull request runs the same check on GitHub Actions
(`.github/workflows/speed.yml`), after ok's own tests: against the branch the
pull request targets, allowing 10%, and against pytest. Shared runners have
slow moments, so a suite that fails is timed again with twice the runs (up to
twice) and the job fails only if it still fails. The job doesn't check the
absolute budgets from the speed targets, because a runner's speed differs
from the machine they were set on.

`--against` takes any branch, tag or commit whose `src/ok` is this restarted
ok (not the older pytest fork). `--json FILE` saves the
medians, for keeping a record.

## Crash stress

`bench/crash_stress.py` checks target 6, that crashes never stall a run. It
runs `ok -n 4` on a suite with a test that segfaults and one that calls
`os._exit`, 100 times by default, and fails a run that takes more than 0.5s
longer than the same suite without crashes, misses either crash by name, or
loses any other test. `--runs 25` makes it quicker, and the pull request job
runs it that way after the speed check.

```
$ python bench/crash_stress.py
Without crashes the suite takes 0.42s; each run may take 0.92s.
100 of 100 runs met target 6. Times: median 0.43s, slowest 0.46s (budget 0.92s).
```
