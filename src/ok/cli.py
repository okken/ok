"""Command line interface. Kept deliberately small."""

from __future__ import annotations

import argparse
import os
import sys

from ok.report import Reporter
from ok.runner import Options, run


class _Version(argparse.Action):
    """--version, looking the version up only when it's asked for."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, nargs=0,
                         help="show ok's version and exit")

    def __call__(self, parser, namespace, values, option_string=None):
        import ok

        print(f"ok {ok.__version__}")
        parser.exit()


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        """Exit with 4, as for ok's other usage errors; argparse's own 2 means "interrupted" here."""
        self.print_usage(sys.stderr)
        self.exit(4, f"{self.prog}: error: {message}\n")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = _Parser(
        prog="ok",
        description="Run tests. ok?",
        fromfile_prefix_chars="@",
        epilog="@FILE reads more arguments from FILE, one per line (handy for a long list of test ids).",
    )
    p.add_argument(
        "paths",
        nargs="*",
        help="files or directories to search, or test ids like tests/test_x.py::test_y[case] "
        "(default: tests if there is such a directory, else .)",
    )
    p.add_argument(
        "-n",
        "--workers",
        default="auto",
        help="number of worker processes; 0 runs tests in this process (default: auto = CPU count)",
    )
    p.add_argument("-k", dest="keyword", help="only run tests with this text in their file path or function name; "
                   "case matters, and parametrized case ids are not searched")
    p.add_argument("-x", "--exitfirst", action="store_true", help="stop after the first failure")
    p.add_argument("-s", dest="capture", action="store_false", help="don't capture print output")
    p.add_argument("-v", "--verbose", action="store_true", help="one line per test")
    p.add_argument(
        "--collect-only",
        "--co",
        dest="collect_only",
        action="store_true",
        help="list the tests and cases a run would run, without running them",
    )
    p.add_argument(
        "--no-startup",
        dest="startup",
        action="store_false",
        help="with --collect-only: don't run @ok.startup functions; only_if conditions that need "
        "their values are listed as unchecked",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="write JSON lines to stdout instead of the usual output, for editors "
        "(see docs/editor-integration.md)",
    )
    p.add_argument(
        "--pytest-compat",
        dest="compat",
        action="store_true",
        help="run an existing pytest suite: pytest fixtures, marks and classes (needs pytest installed)",
    )
    p.add_argument(
        "--assert",
        dest="assert_mode",
        choices=("rewrite", "plain"),
        default=None,
        help="rewrite: explain failed asserts in test files and conftest.py; plain: leave asserts alone "
        "(default: plain, or rewrite with --pytest-compat)",
    )
    p.add_argument("--version", action=_Version)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.workers == "auto":
        workers = os.cpu_count() or 1
    else:
        try:
            workers = int(args.workers)
        except ValueError:
            print(f"ok: -n expects a number or 'auto', got {args.workers!r}", file=sys.stderr)
            return 4
    paths, select = args.paths, None
    if any("::" in p for p in paths):
        if args.compat:
            print("ok: test ids (path::name) don't work with --pytest-compat yet; give files or use -k", file=sys.stderr)
            return 4
        paths, select = _split_ids(paths)
    if not args.startup and not args.collect_only:
        print("ok: --no-startup only works with --collect-only; a run needs its startup values", file=sys.stderr)
        return 4
    if args.compat:
        from ok.compat import compat_paths

        paths = compat_paths(paths, os.getcwd())
    if not paths:
        paths = ["tests"] if os.path.isdir("tests") else ["."]
    for path in paths:
        if not os.path.exists(path):
            print(f"ok: no such file or directory: {path}", file=sys.stderr)
            return 4
        if select and os.path.abspath(path) in select and not os.path.isfile(path):
            print(f"ok: {path} is not a file, so it can't have test ids", file=sys.stderr)
            return 4
    opts = Options(
        paths=paths,
        workers=workers,
        keyword=args.keyword,
        exitfirst=args.exitfirst,
        capture=args.capture,
        compat=args.compat,
        rewrite=args.assert_mode == "rewrite" if args.assert_mode else args.compat,
        select=select,
        report_starts=args.json and not args.collect_only,
    )
    if args.json:
        from ok.jsonreport import JsonReporter

        reporter = JsonReporter()
    if args.collect_only:
        from ok.collect import TextCollectReporter, collect

        code = collect(opts, reporter if args.json else TextCollectReporter(), startup=args.startup).exit_code
        if argv is None:  # run as a program, not called from Python
            _exit_now(code)
        return code
    return run(opts, reporter if args.json else Reporter(verbose=args.verbose)).exit_code


def _exit_now(code: int) -> None:
    """Exit without Python's own cleanup, which takes a noticeable part of a listing.

    Listing imports every test module and all they import; tearing those
    down at exit can take a third of a second and does nothing useful, as
    every result is already written. Output is flushed first. Runs don't use
    this: atexit handlers there (coverage, for one) have work to do.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(code)


def _split_ids(args: list[str]) -> tuple[list[str], dict]:
    """Paths to search, and the tests asked for by id in each file.

    ``a.py::test_x[1]`` and ``a.py::test_x[2]`` run those two cases of one
    test; ``a.py::test_x`` runs every case of it; ``a.py`` alone runs the
    whole file, whatever ids name it too.
    """
    from ok.discover import split_nodeid

    paths: list[str] = []
    select: dict[str, dict[str, set | None]] = {}
    whole: set[str] = set()
    for arg in args:
        path, name, case = split_nodeid(arg)
        key = os.path.abspath(path)
        if path not in paths:
            paths.append(path)
        if name is None:
            whole.add(key)
            continue
        tests = select.setdefault(key, {})
        if case is None:
            tests[name] = None
        elif name not in tests:
            tests[name] = {case}
        elif tests[name] is not None:
            tests[name].add(case)
    for key in whole:
        select.pop(key, None)
    return paths, select or None
