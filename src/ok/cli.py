"""Command line interface. Kept deliberately small."""

from __future__ import annotations

import argparse
import os
import sys

from ok import __version__
from ok.report import Reporter
from ok.runner import Options, run


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="ok", description="Run tests. ok?")
    p.add_argument("paths", nargs="*", default=["."], help="files or directories to search (default: .)")
    p.add_argument(
        "-n",
        "--workers",
        default="auto",
        help="number of worker processes; 0 runs tests in this process (default: auto = CPU count)",
    )
    p.add_argument("-k", dest="keyword", help="only run tests whose id contains this text")
    p.add_argument("-x", "--exitfirst", action="store_true", help="stop after the first failure")
    p.add_argument("-s", dest="capture", action="store_false", help="don't capture print output")
    p.add_argument("-v", "--verbose", action="store_true", help="one line per test")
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
    p.add_argument("--version", action="version", version=f"ok {__version__}")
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
    paths = args.paths
    if args.compat:
        from ok.compat import compat_paths

        paths = compat_paths(paths, os.getcwd())
    for path in paths:
        if not os.path.exists(path):
            print(f"ok: no such file or directory: {path}", file=sys.stderr)
            return 4
    opts = Options(
        paths=paths,
        workers=workers,
        keyword=args.keyword,
        exitfirst=args.exitfirst,
        capture=args.capture,
        compat=args.compat,
        rewrite=args.assert_mode == "rewrite" if args.assert_mode else args.compat,
    )
    return run(opts, Reporter(verbose=args.verbose)).exit_code


if __name__ == "__main__":
    raise SystemExit(main())
