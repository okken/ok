"""Stream test items from discovery into workers and stream results back.

    main process                         worker processes (N)
    ------------                         --------------------
    feeder thread: walk + parse  --->  tasks queue  --->  import, fixtures, run
    main thread:   report        <---  one pipe per worker <---

There is no collection phase. The feeder thread puts each test on the queue
as soon as it is found, and workers start on the first one right away.
``-n 0`` runs everything in this process, in discovery order.

Rust candidates: the queues and result handling are cheap already; the
feeder (walk + parse) is the part worth moving to Rust. Running tests stays
in Python by nature.
"""

from __future__ import annotations

import multiprocessing as mp
import multiprocessing.connection
import os
import sys
import threading
import time

from ok.discover import iter_items
from ok.execute import ERROR, FAILED, Executor


class Options:
    def __init__(
        self,
        paths: list[str],
        workers: int = 0,
        keyword: str | None = None,
        exitfirst: bool = False,
        capture: bool = True,
        root: str | None = None,
    ):
        self.paths = paths
        self.workers = workers
        self.keyword = keyword
        self.exitfirst = exitfirst
        self.capture = capture
        self.root = root or os.getcwd()


class Summary:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.first_result_after: float | None = None
        self.duration = 0.0
        self.session_errors: list[str] = []
        self.interrupted = False

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def exit_code(self) -> int:
        if self.interrupted:
            return 2
        if self.counts.get(FAILED) or self.counts.get(ERROR) or self.session_errors:
            return 1
        if self.total == 0:
            return 5
        return 0


def run(opts: Options, reporter) -> Summary:
    summary = Summary()
    t0 = time.perf_counter()

    def on_result(r: dict) -> bool:
        if summary.first_result_after is None:
            summary.first_result_after = time.perf_counter() - t0
        summary.counts[r["outcome"]] = summary.counts.get(r["outcome"], 0) + 1
        reporter.result(r)
        return opts.exitfirst and r["outcome"] in (FAILED, ERROR)

    reporter.start(opts)
    try:
        if opts.workers <= 0:
            _run_inline(opts, on_result, summary)
        else:
            _run_parallel(opts, on_result, summary)
    except KeyboardInterrupt:
        summary.interrupted = True
    summary.duration = time.perf_counter() - t0
    reporter.finish(summary)
    return summary


def _run_inline(opts: Options, on_result, summary: Summary) -> None:
    ex = Executor(opts.root, capture=opts.capture)
    try:
        for item in iter_items(opts.paths, opts.keyword, opts.root):
            stop = False
            for r in ex.run(item):
                stop = on_result(r) or stop
            if stop:
                break
    finally:
        summary.session_errors += ex.close()


def _worker_main(wid: int, root: str, capture: bool, tasks, conn, stop) -> None:
    # conn.send is synchronous, so "start" is delivered before the test runs.
    # That is how a crash gets pinned on the test that caused it.
    sys.path.insert(0, root)
    ex = Executor(root, capture=capture, worker=f"w{wid}")
    try:
        while not stop.is_set():
            item = tasks.get()
            if item is None:
                break
            conn.send(("start", item.nodeid))
            for r in ex.run(item):
                conn.send(("result", r))
    finally:
        conn.send(("done", ex.close()))
        conn.close()


class _Worker:
    def __init__(self, wid: int, proc, conn):
        self.wid = wid
        self.proc = proc
        self.conn = conn
        self.running: str | None = None  # nodeid of the test it is running


def _run_parallel(opts: Options, on_result, summary: Summary) -> None:
    ctx = mp.get_context(_start_method())
    tasks = ctx.Queue()
    stop = ctx.Event()
    workers: dict[int, _Worker] = {}
    fed_all = threading.Event()
    feed_error: list[BaseException] = []

    def start_worker() -> None:
        wid = len(workers)
        reader, writer = ctx.Pipe(duplex=False)
        p = ctx.Process(
            target=_worker_main,
            args=(wid, opts.root, opts.capture, tasks, writer, stop),
            name=f"ok-worker-{wid}",
            daemon=True,
        )
        p.start()
        writer.close()
        workers[wid] = _Worker(wid, p, reader)
        if fed_all.is_set():
            tasks.put(None)  # the feeder's sentinels are spoken for

    def feed() -> None:
        try:
            for item in iter_items(opts.paths, opts.keyword, opts.root):
                if stop.is_set():
                    break
                tasks.put(item)
        except BaseException as e:  # noqa: BLE001
            feed_error.append(e)
        finally:
            for _ in range(len(workers)):
                tasks.put(None)
            fed_all.set()

    # Start workers before the feeder thread exists, so fork happens single-threaded.
    for _ in range(opts.workers):
        start_worker()
    feeder = threading.Thread(target=feed, name="ok-feeder", daemon=True)
    feeder.start()

    live = dict(workers)
    try:
        while live:
            by_handle = {}
            for w in live.values():
                by_handle[w.conn] = w
                by_handle[w.proc.sentinel] = w
            for handle in mp.connection.wait(list(by_handle)):
                w = by_handle[handle]
                if w.wid not in live:
                    continue
                exited = False
                if handle is w.conn:
                    try:
                        kind, payload = w.conn.recv()
                    except EOFError:
                        exited = True  # pipe closed without "done": the worker died
                    else:
                        if kind == "start":
                            w.running = payload
                        elif kind == "result":
                            if on_result(payload):
                                stop.set()
                        elif kind == "done":
                            summary.session_errors += payload
                            del live[w.wid]
                else:
                    # Process exited. Read anything it sent first; crash only if nothing is left.
                    exited = not w.conn.poll()
                if exited:
                    del live[w.wid]
                    _report_crash(w, on_result, summary)
                    if not stop.is_set():
                        start_worker()  # keep the pool at strength so queued tests still run
                        live[len(workers) - 1] = workers[len(workers) - 1]
    except KeyboardInterrupt:
        stop.set()
        for w in workers.values():
            w.proc.terminate()
        raise
    finally:
        stop.set()
        for w in workers.values():
            w.proc.join(timeout=5)
            if w.proc.is_alive():
                w.proc.terminate()
    if feed_error:
        raise feed_error[0]


def _report_crash(w: _Worker, on_result, summary: Summary) -> None:
    w.proc.join(timeout=1)
    msg = f"worker {w.wid} died (exit code {w.proc.exitcode})"
    if w.running is None:
        summary.session_errors.append(f"[crash] {msg}")
        return
    on_result(
        {
            "nodeid": w.running,
            "path": w.running.split("::")[0],
            "lineno": 0,
            "outcome": ERROR,
            "duration": 0.0,
            "longrepr": f"[crash] {msg} while running this test",
            "output": "",
            "worker": f"w{w.wid}",
        }
    )


def _start_method() -> str:
    # fork starts workers ~7x faster than forkserver (10ms vs 70ms to first
    # result on Linux). Workers are started before any thread exists, which is
    # what makes fork safe here. macOS fork is unreliable; Windows lacks it.
    if sys.platform.startswith("linux"):
        return "fork"
    return "spawn" if sys.platform == "win32" else "forkserver"
