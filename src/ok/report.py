"""Terminal output: progress while tests stream in, then a short summary."""

from __future__ import annotations

import os
import sys

from ok.execute import DESELECTED, ERROR, FAILED, PASSED, SKIPPED, XFAILED, XPASSED

CHARS = {PASSED: ".", FAILED: "F", ERROR: "E", SKIPPED: "s", XFAILED: "x", XPASSED: "X"}
WORDS = {
    PASSED: "PASSED", FAILED: "FAILED", ERROR: "ERROR", SKIPPED: "SKIPPED", XFAILED: "XFAIL", XPASSED: "XPASS",
    DESELECTED: "DESELECTED",
}
COLORS = {PASSED: "32", FAILED: "31", ERROR: "31", SKIPPED: "33", XFAILED: "33", XPASSED: "33", DESELECTED: "33"}
NOTED = (SKIPPED, XFAILED, XPASSED, DESELECTED)  # outcomes shown with their reason under -v


def no_match_hint(keyword: str) -> str:
    """What to say when ``-k`` left nothing to run or list."""
    return (
        f"-k {keyword!r} matched no tests. It looks for that text in file paths and function names; "
        "case matters, and parametrized case ids are not searched."
    )


MAX_WARNINGS = 10


def warning_lines(ignored) -> str:
    """The warnings for what ok didn't use (``discover.Ignored``), or "" when there are none."""
    if not ignored.found:
        return ""
    lines = [f"  {path}:{line}: {message}" for path, line, message in ignored.found]
    if len(lines) > MAX_WARNINGS:
        lines[MAX_WARNINGS:] = [f"  ... and {len(lines) - MAX_WARNINGS} more"]
    lines.append("To run a pytest suite as it is, use ok --pytest-compat.")
    return "\n".join(["warnings:", *lines]) + "\n"


def warning_count(ignored) -> str:
    n = len(ignored.found)
    return f"{n} warning{'s' if n != 1 else ''}"


class Reporter:
    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.out = sys.stdout
        self.color = self.out.isatty() and "NO_COLOR" not in os.environ
        self.problems: list[dict] = []
        self.skips: list[dict] = []
        self.deselected: list[dict] = []  # kept only when tests were asked for by id
        self.show_deselected = False
        self.keyword: str | None = None
        self._column = 0

    def _c(self, text: str, outcome: str) -> str:
        return f"\x1b[{COLORS[outcome]}m{text}\x1b[0m" if self.color else text

    def write(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()

    def start(self, opts) -> None:
        # Someone who asked for a test by id should see why it didn't run, not just a count.
        self.show_deselected = bool(getattr(opts, "select", None)) and not self.verbose
        self.keyword = getattr(opts, "keyword", None)
        how = f"{opts.workers} workers" if opts.workers > 0 else "in process"
        self.write(f"ok: running tests in {' '.join(opts.paths)} ({how})\n")

    def result(self, r: dict) -> None:
        outcome = r["outcome"]
        if outcome in (FAILED, ERROR):
            self.problems.append(r)
        elif outcome in (SKIPPED, XFAILED, XPASSED):
            self.skips.append(r)
        if self.verbose:
            extra = f" ({r['longrepr']})" if outcome in NOTED and r["longrepr"] else ""
            self.write(f"{r['nodeid']} {self._c(WORDS[outcome], outcome)}{extra}\n")
        elif outcome == DESELECTED:
            if self.show_deselected:
                self.deselected.append(r)
            return  # no mark: deselected tests show only in the summary, as with pytest
        else:
            self.write(self._c(CHARS[outcome], outcome))
            self._column += 1
            if self._column >= 80:
                self.write("\n")
                self._column = 0

    def finish(self, summary) -> None:
        if not self.verbose and self._column:
            self.write("\n")
        for r in self.problems:
            title = f"{WORDS[r['outcome']]} {r['nodeid']}"
            self.write(f"\n{self._c('_' * 5, r['outcome'])} {title}\n{r['longrepr']}\n")
            if r["output"]:
                self.write(f"--- captured output ---\n{r['output'].rstrip()}\n")
        for err in summary.session_errors:
            self.write(f"\nERROR at end of session\n{err}\n")
        if self.deselected:
            self.write("\n")
            for r in self.deselected:
                self.write(f"{r['nodeid']} {self._c(WORDS[DESELECTED], DESELECTED)} ({r['longrepr']})\n")

        warnings = warning_lines(summary.ignored)
        if warnings:
            self.write("\n" + warnings)

        parts = []
        for outcome in (FAILED, ERROR, PASSED, SKIPPED, XFAILED, XPASSED, DESELECTED):
            n = summary.counts.get(outcome, 0)
            if n:
                word = "errors" if outcome == ERROR and n > 1 else outcome  # as pytest: "1 error", "2 errors"
                parts.append(self._c(f"{n} {word}", outcome))
        if not parts:
            parts.append("no tests ran")
        if warnings:
            parts.append(warning_count(summary.ignored))
        line = ", ".join(parts) + f" in {summary.duration:.2f}s"
        if summary.first_result_after is not None:
            line += f" (first result after {summary.first_result_after * 1000:.0f}ms)"
        if summary.interrupted:
            line = "interrupted: " + line
        self.write("\n" + line + "\n")
        if self.keyword and not (summary.total or summary.session_errors or summary.interrupted):
            self.write(no_match_hint(self.keyword) + "\n")
