# How it works

This is about ok's insides. You don't need it to use ok.

```
main process (one thread)                  worker processes (N)
walk + ast-parse files, a few at a time --> task queue --> import, fixtures, run
print results, between discovery steps  <-- one pipe per worker <--
```

* `discover.py` walks directories with `os.scandir` and parses each test file
  with `ast` to find test functions *without importing it*. Each test is
  queued as soon as it is found.
* `execute.py` imports modules on demand inside each worker (cached), sets up
  fixtures, runs the test, and expands `parametrize` there, at run time.
* Tests that use a shared resource go on a second queue, the resource lane.
  Only worker 0 reads it, and it takes lane work before shared work.
* `runner.py` starts workers before discovery (fork on Linux: ~10ms to first
  result), then runs discovery a few tests at a time between reading results,
  in the one main thread. Once results show tests are fast, it queues
  consecutive tests from a file in groups of up to 16. Workers write each
  result to their pipe as soon as it exists, and the main process reads whole
  pipe-fulls at once. Before each test a worker writes the test's id to shared
  memory, so a crash (segfault, `os._exit`) is pinned on the test that caused
  it, and a replacement worker runs whatever was left of its group.

## Where Rust would help

Measured on 3,001 trivial tests in 300 files, most of ok's own time is
Python startup and importing test modules, which Rust can't remove. The parts
that would benefit, in order:

1. **Discovery** (`discover.py`): parallel directory walking (the `ignore`
   crate, which also understands `.gitignore`) and parsing test files with
   `ruff_python_parser` instead of `ast`. This matters for big trees and is
   self-contained: one function in, a stream of items out.
2. **Result handling and reporting**: pickling results and printing is cheap
   now, but becomes noticeable at tens of thousands of tests per second.
3. **Scheduling**: a Rust core could own the queue, worker pool and crash
   handling, leaving Python to import modules and call tests.

Running tests, fixtures and imports stay in Python.
