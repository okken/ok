# ok documentation

ok is a small, fast test runner for Python. It's an early prototype, so
details may still change.

**New to ok?** Start with [Getting started](getting-started.md).

## Using ok

* [Getting started](getting-started.md): install ok, write a test, read a failure
* [Writing tests](writing-tests.md): what counts as a test, parametrize, skipping, async
* [Fixtures](fixtures.md): setup and cleanup, scopes, `conftest.py`, parametrized fixtures
* [Built-in fixtures](built-in-fixtures.md): `tmp_path` and `check`
* [Asserts, exceptions and soft checks](asserts.md): good failure messages, `ok.raises`, `with check:`
* [Expected failures](expected-failures.md): `@ok.xfail`
* [Shared resources](shared-resources.md): tests that can't run at the same time
* [Checking the setup before tests run](startup-checks.md): `@ok.startup` and `@ok.only_if`
* [Command line](command-line.md): every option, and the exit codes
* [Using ok with coding agents](coding-agents.md): lines for your `AGENTS.md`

## ok and pytest

* [ok compared to pytest](ok-vs-pytest.md): what's the same, what's different, and what's missing
* [Running an existing pytest suite](pytest-compat.md): `ok --pytest-compat`
* [Performance](performance.md): timings against pytest

## Under the hood

* [How it works](how-it-works.md): discovery, workers and scheduling
* [Driving ok from an editor](editor-integration.md): the `--json` output
* [ok vs pytest on real projects' suites](real-suites.md): how those timings are made
* [Contributing](https://github.com/okken/ok/blob/main/CONTRIBUTING.md): running ok's own tests and speed checks
