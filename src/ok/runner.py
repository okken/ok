"""Stream test items from discovery into workers and stream results back.

    main process                         worker processes (N)
    ------------                         --------------------
    feeder thread: walk + parse  --->  tasks queue  --->  import, fixtures, run
    main thread:   report        <---  one pipe per worker <---

There is no collection phase. The feeder thread puts each test on the queue
as soon as it is found, and workers start on the first one right away.
``-n 0`` runs everything in this process, in discovery order.

Tests that use a shared resource (a fixture declared with ``resource=``, or
``@ok.resource``) go on a second queue, the resource lane, instead. Only the
worker in slot 0 reads it, and it takes lane work before anything else, so
those tests run one at a time while the other workers keep going.

Rust candidates: the queues and result handling are cheap already; the
feeder (walk + parse) is the part worth moving to Rust. Running tests stays
in Python by nature.
"""

from __future__ import annotations

import multiprocessing as mp
import multiprocessing.connection
import os
import queue
import sys
import threading
import time

from ok.discover import iter_batches, iter_items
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
        compat: bool = False,
        rewrite: bool = False,
    ):
        self.paths = paths
        self.workers = workers
        self.keyword = keyword
        self.exitfirst = exitfirst
        self.capture = capture
        self.root = root or os.getcwd()
        self.compat = compat  # --pytest-compat: run pytest-style suites (see compat.py)
        self.rewrite = rewrite  # --assert=rewrite: explain failed asserts (see rewrite.py); on with --pytest-compat


def _executor(root: str, capture: bool, compat: bool, worker: str = "main", rewrite: bool = False) -> Executor:
    if compat:
        from ok.compat import CompatExecutor

        return CompatExecutor(root, capture=capture, worker=worker, rewrite=rewrite)
    return Executor(root, capture=capture, worker=worker, rewrite=rewrite)


def _batches(opts: Options):
    if opts.compat:
        from ok.compat import iter_compat_batches

        # compat mode has no ok.resource lane
        return ((work, False) for work in iter_compat_batches(opts.paths, opts.keyword, opts.root))
    return iter_batches(opts.paths, opts.keyword, opts.root)


def _items(opts: Options):
    if not opts.compat:
        return iter_items(opts.paths, opts.keyword, opts.root)
    return (i for work, _ in _batches(opts) for i in (work if isinstance(work, list) else [work]))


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
    ex = _executor(opts.root, opts.capture, opts.compat, rewrite=opts.rewrite)
    try:
        for item in _items(opts):
            stop = False
            for r in ex.run(item):
                stop = on_result(r) or stop
            if stop:
                break
    finally:
        summary.session_errors += ex.close()


class _SharedSource:
    """Work for every other worker: the shared queue only."""

    def __init__(self, tasks):
        self.tasks = tasks

    def get(self):
        return self.tasks.get(), False


class _LaneSource:
    """Work for the slot 0 worker: the resource lane first, then the shared queue.

    The other workers block in ``tasks.get()`` as before. This one checks the
    lane between tests, and while the lane is still open it waits on the shared
    queue for at most a couple of milliseconds at a time, so a resource test
    that gets queued is picked up quickly. Each queue ends with its own
    ``None``; the worker stops after both.
    """

    POLL = 0.002

    def __init__(self, tasks, lane):
        self.tasks = tasks
        self.lane = lane
        self.tasks_done = False
        self.lane_done = False

    def get(self):
        """Return ``(work, from_lane)``; ``(None, False)`` when both queues are done."""
        while not (self.lane_done and self.tasks_done):
            if not self.lane_done:
                try:
                    # Block only when nothing else can come.
                    work = self.lane.get() if self.tasks_done else self.lane.get_nowait()
                except queue.Empty:
                    pass
                else:
                    if work is None:
                        self.lane_done = True
                        continue
                    return work, True
            if not self.tasks_done:
                try:
                    work = self.tasks.get(timeout=None if self.lane_done else self.POLL)
                except queue.Empty:
                    continue
                if work is None:
                    self.tasks_done = True
                    continue
                return work, False
        return None, False


def _worker_main(
    wid: int, root: str, capture: bool, compat: bool, tasks, conn, stop, first=None, lane=None, rewrite: bool = False
) -> None:
    # conn.send is synchronous, so "start" is delivered before the test runs.
    # That is how a crash gets pinned on the test that caused it.
    # ``first`` is (work, from_lane): what was left of a crashed worker's file.
    sys.path.insert(0, root)
    ex = _executor(root, capture, compat, worker=f"w{wid}", rewrite=rewrite)
    source = _LaneSource(tasks, lane) if lane is not None else _SharedSource(tasks)
    try:
        while not stop.is_set():
            (work, from_lane), first = (first, None) if first else (source.get(), None)
            if work is None:
                break
            # Work from the shared queue may still run alongside other resource
            # tests, so a resource that discovery missed is reported there.
            ex.resource_check = not from_lane
            if not isinstance(work, list):
                _run_one(work, ex, conn)
                continue
            # A whole file, kept on this worker so its module fixtures run once.
            conn.send(("took", (work, from_lane)))  # so a crash can hand on the rest of the file
            for item in work:
                if stop.is_set():
                    break
                _run_one(item, ex, conn)
    finally:
        conn.send(("done", ex.close()))
        conn.close()


def _run_one(item, ex: Executor, conn) -> None:
    conn.send(("start", item.nodeid))
    for r in ex.run(item):
        conn.send(("result", r))


class _Worker:
    def __init__(self, wid: int, proc, conn, slot: int):
        self.wid = wid
        self.slot = slot  # a replacement takes the slot of the worker it replaces
        self.proc = proc
        self.conn = conn
        self.running: str | None = None  # nodeid of the test it is running
        self.batch: list = []  # the last whole file it took, to hand on if it crashes
        self.batch_from_lane = False


def _run_parallel(opts: Options, on_result, summary: Summary) -> None:
    ctx = mp.get_context(_start_method())
    tasks = ctx.Queue()
    lane = ctx.Queue()  # tests that use a shared resource; only slot 0 reads it
    stop = ctx.Event()
    workers: dict[int, _Worker] = {}
    fed_all = threading.Event()
    # Held while the feeder ends the queues and while a worker is added, so a
    # replacement either gets the feeder's end markers or its own, never neither.
    ending = threading.Lock()
    feed_error: list[BaseException] = []

    def start_worker(slot: int, first=None) -> None:
        wid = len(workers)
        reader, writer = ctx.Pipe(duplex=False)
        p = ctx.Process(
            target=_worker_main,
            args=(wid, opts.root, opts.capture, opts.compat, tasks, writer, stop, first, lane if slot == 0 else None, opts.rewrite),
            name=f"ok-worker-{wid}",
            daemon=True,
        )
        p.start()
        writer.close()
        with ending:
            workers[wid] = _Worker(wid, p, reader, slot)
            if fed_all.is_set():
                tasks.put(None)  # the feeder's sentinels are spoken for
                if slot == 0:
                    lane.put(None)  # in case the worker it replaces already took the lane's

    def feed() -> None:
        try:
            for work, uses_resource in _batches(opts):
                if stop.is_set():
                    break
                (lane if uses_resource else tasks).put(work)
        except BaseException as e:  # noqa: BLE001
            feed_error.append(e)
        finally:
            with ending:
                lane.put(None)
                for _ in range(len(workers)):
                    tasks.put(None)
                fed_all.set()

    # Start workers before the feeder thread exists, so fork happens single-threaded.
    for slot in range(opts.workers):
        start_worker(slot)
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
                        elif kind == "took":
                            (w.batch, w.batch_from_lane), w.running = payload, None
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
                        # Keep the pool at strength so queued tests still run. The
                        # replacement first runs what was left of the crashed batch.
                        rest = _left_over(w)
                        start_worker(w.slot, (rest, w.batch_from_lane) if rest else None)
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
        # Work left on the queues after -x or Ctrl-C will never be read; don't
        # let their feeder threads hold up exit trying to write it.
        tasks.cancel_join_thread()
        lane.cancel_join_thread()
    if feed_error:
        raise feed_error[0]


def _left_over(w: _Worker) -> list:
    """Tests of a crashed worker's file that never started."""
    if w.running is None:
        return w.batch  # died after taking the file, before its first test
    ids = [i.nodeid for i in w.batch]
    return w.batch[ids.index(w.running) + 1 :] if w.running in ids else []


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
