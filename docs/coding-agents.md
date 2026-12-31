# Using ok with coding agents

Coding agents such as Claude Code, Codex and Cursor know pytest well and ok
hardly at all, so they tend to write pytest tests and run them with ok. A
few lines in your project's `AGENTS.md` (or `CLAUDE.md`) put them right.

## Lines for your AGENTS.md

Copy this, and change the paths to match your project:

````markdown
## Tests

Tests run with [ok](https://okken.github.io/ok/), which is not pytest.

- Run all tests with `ok`, one file with `ok tests/test_x.py`, one test with
  `ok tests/test_x.py::test_name`. Options: `-k TEXT` (plain text, no
  `and`/`or`), `-x`, `-v`, `-s`, `-n 0` (one process, in file order). There is
  no `-q`, `-m`, `--lf` or `--tb`.
- Write tests as top-level functions named `test_*`. ok doesn't run test classes.
- `import ok`, not pytest: `@ok.fixture`, `@ok.parametrize("a, b", [...])`,
  `ok.raises(Error, match=...)`, `ok.skip("reason")`, `@ok.xfail("reason")`.
  pytest's own decorators do nothing.
- The only built-in fixtures are `tmp_path` and `check`. There is no
  `monkeypatch`, `capsys`, `caplog`, `request` or autouse; use `unittest.mock`
  and `contextlib.redirect_stdout`.
- Give asserts a message with the actual value, as ok doesn't add one:
  `assert total == 6, f"{total=}"`.
- Tests run in parallel, in any order. Don't share files or state between
  them. If they must share something, use `@ok.fixture(resource="name")`.
- Exit codes: 0 passed, 1 failures or errors, 2 interrupted, 4 bad options or
  paths, 5 no tests ran.
- Fix anything ok lists under `warnings:`. It means tests or decorators were
  ignored, and the exit code can still be 0.

Full docs, as Markdown: https://okken.github.io/ok/llms.txt
````

If your tests are written for pytest and you run them with
`ok --pytest-compat`, don't use these lines: classes, marks and pytest's
fixtures work there. See [Running an existing pytest suite](pytest-compat.md).

## Warnings

A test that never ran looks the same as one that passed, so ok
[warns](command-line.md#warnings) about test classes and pytest decorators it
ignored:

```
$ ok
ok: running tests in tests (8 workers)
.

warnings:
  tests/test_users.py:8: test class TestLogin was not run: ok runs only top-level test functions
To run a pytest suite as it is, use ok --pytest-compat.

1 passed, 1 warning in 0.02s (first result after 12ms)
```

## Output for programs

The normal output is short and works well for agents. A script or tool that
needs results as data can use `ok --json`, which writes one JSON object per
line; see [Driving ok from an editor](editor-integration.md).

## The docs as Markdown

[llms.txt](https://okken.github.io/ok/llms.txt) lists every page of this
documentation, with links to the Markdown.
