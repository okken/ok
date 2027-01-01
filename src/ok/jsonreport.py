"""``ok --json``: a stream of JSON objects, one per line, for editors and other tools.

The format is described in docs/editor-integration.md. Keep the two in step,
and raise ``FORMAT`` when a change could break a reader (adding a key doesn't).

The stream goes to what was stdout when ok started. File descriptor 1 is then
pointed at stderr for the rest of the run, workers included, so output a test
writes to stdout outside ok's capture (with ``-s``, from a subprocess, or from
C code) can't break the stream.
"""

from __future__ import annotations

import json
import os
import re
import sys

from ok.discover import split_nodeid
from ok.execute import ERROR, FAILED

FORMAT = 1

_FRAME = re.compile(r'^  File "(.+)", line (\d+), in ')
_HEADER = re.compile(r"^\[[^\]\n]*\]$")  # "[call]", "[setup]": which phase failed


def _protected_stdout():
    """A line-buffered text file on the original stdout; fd 1 now goes to stderr."""
    sys.stdout.flush()
    fd = os.dup(1)
    os.dup2(2, 1)
    return os.fdopen(fd, "w", encoding="utf-8", buffering=1, newline="\n")


class JsonReporter:
    def __init__(self, stream=None):
        self.out = stream if stream is not None else _protected_stdout()
        self.root = os.getcwd()

    def emit(self, event: str, **fields) -> None:
        fields = {"event": event, **fields}
        self.out.write(json.dumps(fields, separators=(",", ":")) + "\n")

    # --- paths -----------------------------------------------------------

    def _rel(self, path: str) -> str:
        """A path relative to the root when it is under the root, else absolute."""
        if not os.path.isabs(path):
            return path.replace(os.sep, "/")
        rel = os.path.relpath(path, self.root) if path.startswith(self.root) else path
        return rel.replace(os.sep, "/")

    def _test_fields(self, nodeid: str, path: str, lineno: int) -> dict:
        _, name, case = split_nodeid(nodeid)
        test = nodeid[: nodeid.index("[", nodeid.index("::"))] if case is not None else nodeid
        return {
            "id": nodeid,
            "test": test,
            "case": case,
            "name": name,
            "path": self._rel(path),
            "line": lineno or None,
        }

    def _warnings(self, ignored) -> None:
        for path, line, message in ignored.found:
            self.emit("warning", path=self._rel(path), line=line, message=message)

    def _start(self, opts, mode: str) -> None:
        self.root = opts.root
        workers = opts.workers if mode == "run" else 0  # collecting runs in this process
        self.emit("start", format=FORMAT, mode=mode, root=opts.root, workers=workers, pid=os.getpid())

    # --- collect ---------------------------------------------------------

    def collect_start(self, opts) -> None:
        self._start(opts, "collect")

    def collected(self, r: dict) -> None:
        self.emit("collected", **self._test_fields(r["nodeid"], r["path"], r["lineno"]),
                  xfail=r["xfail"], deselected=r["deselected"], unchecked=r["unchecked"])

    def collect_error(self, r: dict) -> None:
        self.emit("error", **self._test_fields(r["nodeid"], r["path"], r["lineno"]),
                  message=_message(r["longrepr"]), details=r["longrepr"])

    def collect_finish(self, c) -> None:
        for err in c.session_errors:
            self.emit("error", id=None, message=_message(err), details=err)
        self._warnings(c.ignored)
        self.emit("finish", mode="collect", collected=c.count, skipped=c.skipped, errors=c.errors + len(c.session_errors),
                  duration=round(c.duration, 6), exit_code=c.exit_code)
        self.out.flush()

    # --- run -------------------------------------------------------------

    def start(self, opts) -> None:
        self._start(opts, "run")

    def started(self, nodeid: str) -> None:
        self.emit("started", id=nodeid)

    def result(self, r: dict) -> None:
        outcome = r["outcome"]
        longrepr = r["longrepr"]
        fields = self._test_fields(r["nodeid"], r["path"], r["lineno"])
        failures = []
        if outcome in (FAILED, ERROR):
            failures = self._failures(r, fields["path"])
        self.emit(
            "result", **fields,
            outcome=outcome,
            duration=round(r["duration"], 6),
            message=_message(longrepr) if outcome in (FAILED, ERROR) else longrepr,
            details=longrepr,
            failures=failures,
            output=r.get("output", ""),
            worker=r.get("worker"),
        )

    def finish(self, summary) -> None:
        for err in summary.session_errors:
            self.emit("error", id=None, message=_message(err), details=err)
        self._warnings(summary.ignored)
        self.emit("finish", mode="run", counts=summary.counts, duration=round(summary.duration, 6),
                  interrupted=summary.interrupted, exit_code=summary.exit_code)

    def _failures(self, r: dict, test_path: str) -> list[dict]:
        """Where it went wrong: one entry per failed check, then one for the exception, if any."""
        found = []
        for c in r.get("checks") or ():
            found.append({
                "message": f"check failed: {c['message']}",
                "path": self._rel(c["path"]) if c["path"] else None,
                "line": c["lineno"] or None,
            })
        text = r["longrepr"]
        rest = text.split("\n")
        if found:
            # The checks' own lines come first in the text; what follows "N failed checks" is the exception.
            count = next(i for i, line in enumerate(rest) if re.match(r"^\d+ failed checks?$", line))
            rest = rest[count + 1:]
        if any(line.strip() for line in rest):
            body = "\n".join(rest)
            path, line = self._location(body, test_path)
            found.append({"message": _message(body), "path": path, "line": line})
        return found

    def _location(self, text: str, test_path: str) -> tuple[str | None, int | None]:
        """The deepest traceback frame in the test's own file, else the deepest frame at all."""
        frames = [(self._rel(m.group(1)), int(m.group(2)))
                  for m in map(_FRAME.match, text.split("\n")) if m]
        for path, line in reversed(frames):
            if path == test_path:
                return path, line
        return frames[-1] if frames else (None, None)


def _message(text: str) -> str:
    """The text without phase headers and traceback frames: what went wrong, and the locals if shown."""
    lines = text.split("\n")
    out = []
    skip_source = False
    for line in lines:
        if _FRAME.match(line):
            skip_source = True  # the frame's source line follows, indented four spaces
            continue
        if skip_source and line.startswith("    "):
            skip_source = False
            continue
        skip_source = False
        if _HEADER.match(line) or (line.strip() and not line.strip("^~ ")):  # headers, and carets under source
            continue
        out.append(line)
    return "\n".join(out).strip("\n") or text
