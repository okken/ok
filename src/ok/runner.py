"""Stream test items from discovery into workers and stream results back.

    main process (one thread)                worker processes (N)
    -------------------------                --------------------
    discovery, a step at a time  --->  tasks queue  --->  import, fixtures, run
    read results, report         <---  one pipe per worker <---

There is no collection phase. The main loop alternates between a step of
discovery (see ``_Feeder``) and reading whatever results have arrived, so each
test is queued soon after it is found and workers start on the first one
right away. Fast tests are queued in small groups; workers write every result
to their pipe as soon as it exists (see ``_Sender`` and ``_Inbox``).
``-n 0`` runs everything in this process, in discovery order.

Tests that use a shared resource (a fixture declared with ``resource=``, or
``@ok.resource``, or in compat mode ``pytest.mark.xdist_group``) go on a
second queue, the resource lane, instead. Only the worker in slot 0 reads it,
and it takes lane work before anything else, so those tests run one at a time
while the other workers keep going.

On Linux and macOS workers are started with a plain ``os.fork`` and talk over
pipes (see ``_ForkPool``): importing multiprocessing alone took ~30ms, more
than the whole of a small run. Windows has no fork, so there workers come from
multiprocessing as before.

Rust candidates: the queues and result handling are cheap already; the
feeder (walk + parse) is the part worth moving to Rust. Running tests stays
in Python by nature.
"""

from __future__ import annotations

import contextlib
import os
import struct
import sys
import time

# selectors and pickle (and multiprocessing and queue on Windows) cost time to
# import and only parallel runs use them, so they're imported where they're
# first needed and a -n 0 run doesn't pay for them.

from ok.discover import Ignored, iter_batches, iter_items
from ok.execute import DESELECTED, ERROR, FAILED, Executor, _format_exc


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
        select: dict | None = None,
        report_starts: bool = False,
    ):
        self.paths = paths
        self.workers = workers
        self.keyword = keyword
        self.exitfirst = exitfirst
        self.capture = capture
        self.root = root or os.getcwd()
        self.compat = compat  # --pytest-compat: run pytest-style suites (see compat.py)
        self.rewrite = rewrite  # --assert=rewrite: explain failed asserts (see rewrite.py); on with --pytest-compat
        self.startup: dict = {}  # values of @ok.startup functions, set by run() (see _startup.py)
        # Tests asked for by id: {absolute file path: {test name: set of case ids, or None for all}}.
        self.select = select
        # Tell the reporter when each test starts (reporter.started), not just when it ends.
        # Off unless something reads it (ok --json), since workers then send a message per test.
        self.report_starts = report_starts


def _executor(opts: Options, worker: str = "main") -> Executor:
    if opts.compat:
        from ok.compat import CompatExecutor

        return CompatExecutor(opts.root, capture=opts.capture, worker=worker, rewrite=opts.rewrite)
    ex = Executor(opts.root, capture=opts.capture, worker=worker, rewrite=opts.rewrite)
    ex.fixtures.startup_values = opts.startup
    return ex


def _batches(opts: Options, ignored: Ignored | None = None):
    if opts.compat:
        from ok.compat import iter_compat_batches

        return iter_compat_batches(opts.paths, opts.keyword, opts.root)
    return iter_batches(opts.paths, opts.keyword, opts.root, opts.select, ignored)


def _items(opts: Options, ignored: Ignored | None = None):
    if not opts.compat:
        return iter_items(opts.paths, opts.keyword, opts.root, opts.select, ignored)
    return (i for work, _ in _batches(opts) for i in (work if isinstance(work, list) else [work]))


class Summary:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.first_result_after: float | None = None
        self.duration = 0.0
        self.session_errors: list[str] = []
        self.ignored = Ignored()  # shown as warnings; they don't change the exit code
        self.interrupted = False
        # Tests were asked for by id: an @ok.only_if condition dropping them is an answer, not "no tests".
        self.by_id = False

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def exit_code(self) -> int:
        if self.interrupted:
            return 2
        if self.counts.get(FAILED) or self.counts.get(ERROR) or self.session_errors:
            return 1
        if self.total == 0 or (self.total == self.counts.get(DESELECTED, 0) and not self.by_id):
            return 5
        return 0


def run(opts: Options, reporter) -> Summary:
    summary = Summary()
    summary.by_id = bool(opts.select)
    t0 = time.perf_counter()

    def on_result(r: dict) -> bool:
        if summary.first_result_after is None:
            summary.first_result_after = time.perf_counter() - t0
        summary.counts[r["outcome"]] = summary.counts.get(r["outcome"], 0) + 1
        reporter.result(r)
        return opts.exitfirst and r["outcome"] in (FAILED, ERROR)

    reporter.start(opts)
    started = None
    failed_start = False
    try:
        if not opts.compat:
            from ok._startup import StartupFailed, begin

            try:
                started = begin(opts.root, opts.paths, opts.rewrite)
            except StartupFailed as e:
                summary.session_errors.append(str(e))
                failed_start = True  # run nothing
            if started is not None:
                opts.startup = started.values
        if not failed_start:
            on_started = reporter.started if opts.report_starts else None
            if opts.workers <= 0:
                _run_inline(opts, on_result, summary, on_started)
            else:
                _ParallelRun(opts, on_result, summary, on_started).run()
    except KeyboardInterrupt:  # Ctrl-C, or a test that raised it
        summary.interrupted = True
    finally:
        if started is not None:
            summary.session_errors += started.finish()
    summary.duration = time.perf_counter() - t0
    reporter.finish(summary)
    return summary


def _run_inline(opts: Options, on_result, summary: Summary, on_started=None) -> None:
    ex = _executor(opts)
    ex.on_start = on_started
    try:
        for item in _items(opts, summary.ignored):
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
        self.empty = getattr(tasks, "Empty", None) or _queue_empty()

    def get(self):
        """Return ``(work, from_lane)``; ``(None, False)`` when both queues are done."""
        while True:
            if not self.lane_done:
                try:
                    # Block only when nothing else can come.
                    work = self.lane.get() if self.tasks_done else self.lane.get_nowait()
                except self.empty:
                    pass
                else:
                    if work is None:
                        self.lane_done = True
                        continue
                    return work, True
            elif self.tasks_done:
                return None, False
            try:
                work = self.tasks.get(timeout=None if self.lane_done else self.POLL)
            except self.empty:
                continue
            if work is None:
                self.tasks_done = True
                continue
            return work, False


#: Bytes kept for the id of the test a worker is running.
RUNNING_SIZE = 2048


def _queue_empty():
    import queue

    return queue.Empty


_HEADER = struct.Struct("!I")
_WINDOWS = sys.platform == "win32"


class _Waiter:
    """Wait for any of the workers' pipes or exits; one selector kept for the whole run.

    Windows pipes can't go in a selector, so there it falls back to
    ``multiprocessing.connection.wait``.
    """

    def __init__(self):
        self.keys: dict = {}  # handle -> data
        import selectors

        self.EVENT_READ = selectors.EVENT_READ
        self.EVENT_WRITE = selectors.EVENT_WRITE
        self.sel = None if _WINDOWS else selectors.DefaultSelector()

    def add(self, handle, data) -> None:
        self.keys[handle] = data
        if self.sel is not None:
            self.sel.register(handle, self.EVENT_READ, data)

    def remove(self, handle) -> None:
        if self.keys.pop(handle, None) is not None and self.sel is not None:
            self.sel.unregister(handle)

    def want_write(self, handle, data) -> None:
        """Also wake when ``handle`` can take more (data), or stop watching that (None)."""
        if self.sel is None or self.keys.get(handle, None) == data:
            return
        if self.keys.pop(handle, None) is not None:
            self.sel.unregister(handle)
        if data is not None:
            self.keys[handle] = data
            self.sel.register(handle, self.EVENT_WRITE, data)

    def wait(self, timeout):
        """The data of every handle that is ready."""
        if self.sel is not None:
            return [key.data for key, _ in self.sel.select(timeout)]
        import multiprocessing.connection

        return [self.keys[h] for h in multiprocessing.connection.wait(list(self.keys), timeout)]

    def close(self) -> None:
        if self.sel is not None:
            self.sel.close()


class _Sender:
    """Worker side of the result pipe: one length-prefixed pickle per message.

    The main process reads whole pipe-fulls at a time and splits them itself
    (see ``_Inbox``), instead of two reads per message as
    ``Connection.recv`` does. With fast tests that reading was most of the
    main process's time. Every result is still written as soon as it exists,
    so a worker that crashes loses nothing it already reported.
    """

    def __init__(self, conn):
        import pickle

        self.conn = conn  # kept open for the worker's life
        self.fd = conn.fileno()
        self.dumps = pickle.dumps
        self.protocol = pickle.HIGHEST_PROTOCOL

    def send(self, msg) -> None:
        if _WINDOWS:  # pipe handles there aren't file descriptors
            self.conn.send(msg)
            return
        data = self.dumps(msg, self.protocol)
        view = memoryview(_HEADER.pack(len(data)) + data)
        while view:
            view = view[os.write(self.fd, view) :]

    def close(self) -> None:
        self.conn.close()


class _Inbox:
    """Main side of one worker's result pipe: read what's there, yield whole messages."""

    def __init__(self, conn):
        import pickle

        self.loads = pickle.loads
        self.conn = conn
        self.fd = conn.fileno()
        self.buf = bytearray()
        self.eof = False

    def read(self) -> list:
        """One read: the messages it completes. Sets ``eof`` when the worker's end is closed."""
        if _WINDOWS:
            return self._read_connection()
        chunk = os.read(self.fd, 1 << 16)
        if not chunk:
            self.eof = True
            return []
        self.buf += chunk
        return self._split()

    def drain(self) -> list:
        """Read until the worker's end is closed (only once the worker has exited)."""
        msgs = []
        while not self.eof:
            msgs += self.read()
        return msgs

    def _read_connection(self) -> list:
        # Windows: once the worker's end is closed, recv() raises EOFError but
        # poll() raises BrokenPipeError (an OSError). Both mean the worker is
        # gone, whether it finished or crashed; keep what it sent before that.
        msgs = []
        try:
            msgs.append(self.conn.recv())
            while self.conn.poll():
                msgs.append(self.conn.recv())
        except (EOFError, OSError):
            self.eof = True
        return msgs

    def _split(self) -> list:
        msgs, buf, pos, size = [], self.buf, 0, len(self.buf)
        while size - pos >= 4:
            (n,) = _HEADER.unpack_from(buf, pos)
            if size - pos - 4 < n:
                break
            msgs.append(self.loads(buf[pos + 4 : pos + 4 + n]))
            pos += 4 + n
        del buf[:pos]
        return msgs


def _set_running(slot, nodeid: str) -> None:
    """Write the id of the test about to run into shared memory the main process can read."""
    data = nodeid.encode("utf-8", "replace")[: RUNNING_SIZE - 1] + b"\0"
    slot[: len(data)] = data


def _read_running(slot) -> str | None:
    return bytes(slot[:RUNNING_SIZE]).split(b"\0", 1)[0].decode("utf-8", "replace") or None


def _worker_main(opts: Options, wid: int, conn, running, tasks, stop, lane=None, first=None) -> None:
    """What a worker process does: take work, run it and send back every result.

    Before each test it writes the test's id into ``running``, shared memory
    the main process reads only if the worker dies. That is how a crash gets
    pinned on the test that caused it, without a message per test.

    ``lane`` is the resource lane, for the one worker that reads it. ``first``
    is (work, from_lane): what was left of a crashed worker's file.
    """
    sys.path.insert(0, opts.root)
    conn = _Sender(conn)
    ex = _executor(opts, worker=f"w{wid}")
    if opts.report_starts:
        ex.on_start = lambda nodeid: conn.send(("started", nodeid))
    source = _LaneSource(tasks, lane) if lane is not None else _SharedSource(tasks)
    errors = []
    try:
        while not stop.is_set():
            (work, from_lane), first = (first, None) if first else (source.get(), None)
            if work is None:
                break
            # Work from the shared queue may still run alongside other resource
            # tests, so a resource that discovery missed is reported there.
            ex.resource_check = not from_lane
            if not isinstance(work, list):
                _run_one(work, ex, conn, running)
                continue
            # Several tests: a whole file kept on this worker so its module
            # fixtures run once, or a run of fast tests sent together.
            running[0:1] = b"\0"  # none of them has started
            conn.send(("took", (work, from_lane)))  # so a crash can hand on the rest
            for item in work:
                if stop.is_set():
                    break
                _run_one(item, ex, conn, running)
    except KeyboardInterrupt:  # Ctrl-C, or a test that raised it: the whole run stops
        conn.send(("interrupted", None))
    except BaseException as e:  # noqa: BLE001 - tests are lost, so the run must not look clean
        errors.append("[worker] ok itself failed, so some tests didn't run\n" + _format_exc(e, "worker"))
    finally:
        conn.send(("done", errors + ex.close()))
        conn.close()


def _run_one(item, ex: Executor, conn, running) -> None:
    _set_running(running, item.nodeid)
    for r in ex.run(item):
        conn.send(("result", r))


class _Worker:
    def __init__(self, wid: int, slot: int, proc, conn, running):
        self.wid = wid
        self.slot = slot  # a replacement takes the slot of the worker it replaces
        self.proc = proc
        self.conn = conn
        self.inbox = _Inbox(conn)
        self.running_buf = running  # shared memory: id of the test it is running
        self.running: str | None = None  # read from running_buf when it dies
        self.batch: list = []  # the last list of tests it took, to hand on if it crashes
        self.batch_from_lane = False


class _Feeder:
    """Discovery, run a little at a time by the main loop between reading results.

    Discovery used to run in its own thread. With fast tests that thread, the
    main thread reading results and the queue's own thread all wanted the GIL,
    and discovery ended up the slowest part of a parallel run. Now the main
    loop calls ``step`` whenever it has nothing to read, so there is one
    thread doing both jobs, as in ``-n 0``.

    Each message on the queue also costs a little, which matters only when
    tests take microseconds. ``step`` groups consecutive tests from one file
    into a list of up to ``chunk()`` tests, aiming at about 2ms of work per
    list, from the durations of the results so far. Until the first results
    are in, and whenever tests take 2ms or more, tests go one at a time, so
    slow tests still spread over every worker. It also holds back while more
    than ``limit`` tests are queued and not yet reported, so the queue can't
    fill with single tests before the first results show how fast they are.
    """

    TARGET = 0.002  # seconds of work per list
    MAX = 16
    STEP_ITEMS = 64  # tests discovered per step, between reads of results

    def __init__(self, opts: Options, tasks, lane, ignored: Ignored | None = None):
        self.work = iter(_batches(opts, ignored))
        self.tasks = tasks
        self.lane = lane
        self.pending: list = []  # consecutive single tests from one file, sent together
        self.avg: float | None = None
        self.sent = 0
        self.reported = 0
        self.limit = 32 * max(1, opts.workers)
        self.done = False
        self.error: BaseException | None = None
        self.waiting_since: float | None = None

    def chunk(self) -> int:
        if self.avg is None:
            return 1
        return max(1, min(self.MAX, int(self.TARGET / max(self.avg, 1e-6))))

    def result(self, duration: float) -> None:
        self.avg = duration if self.avg is None else 0.9 * self.avg + 0.1 * duration
        self.reported += 1

    def has_room(self) -> bool:
        if self.sent - self.reported <= self.limit:
            self.waiting_since = None
            return True
        # No results for a while: slow tests, or tests that report nothing
        # (an empty parametrize). Holding back longer can't help.
        now = time.perf_counter()
        if self.waiting_since is None:
            self.waiting_since = now
        return now - self.waiting_since > 0.1

    def step(self, stop) -> bool:
        """Discover and queue up to STEP_ITEMS tests; False if it is holding back for results.

        Sets ``done`` at the end (or on error or stop).
        """
        try:
            for _ in range(self.STEP_ITEMS):
                if stop.is_set():
                    self.done = True
                    return True
                if not self.has_room():
                    return False
                try:
                    work, uses_resource = next(self.work)
                except StopIteration:
                    self._send_pending()
                    self.done = True
                    return True
                if uses_resource or isinstance(work, list):
                    self._send_pending()
                    (self.lane if uses_resource else self.tasks).put(work)
                    self.sent += len(work) if isinstance(work, list) else 1
                    continue
                if self.pending and (self.pending[0].path != work.path or len(self.pending) >= self.chunk()):
                    self._send_pending()
                self.pending.append(work)
                if self.chunk() == 1:
                    self._send_pending()
        except BaseException as e:  # noqa: BLE001 - raised again once the workers are stopped
            self.error = e
            self.done = True
        return True

    def _send_pending(self) -> None:
        items, self.pending = self.pending, []  # a new list: the queue pickles the old one later
        if items:
            self.tasks.put(items[0] if len(items) == 1 else items)
            self.sent += len(items)


class _ParallelRun:
    """The main process's side of a run with workers: queue tests, read results, replace crashed workers."""

    def __init__(self, opts: Options, on_result, summary: Summary, on_started=None):
        self.opts = opts
        self.on_result = on_result
        self.on_started = on_started
        self.summary = summary
        self.pool = _MpPool() if _use_multiprocessing() else _ForkPool()
        self.workers: list[_Worker] = []  # every worker started, by id
        self.live: dict[int, _Worker] = {}  # those still running
        self.fed_all = False  # end markers are on the queues
        # Start every worker before any thread exists (the queues start theirs on
        # first use), so fork happens single-threaded.
        for slot in range(opts.workers):
            self._start_worker(slot)
        self.feeder = _Feeder(opts, self.pool.tasks, self.pool.lane, summary.ignored)
        self.waiter = _Waiter()
        for w in self.workers:
            self._watch(w)

    def run(self) -> None:
        patience = 5  # seconds the workers get to tear down and leave, before they are stopped
        try:
            while self.live:
                timeout = self._discover()
                for q, waiting in self.pool.flush():
                    # What a pipe couldn't take yet: wake when it can take more.
                    self.waiter.want_write(q, (None, "flush") if waiting else None)
                for w, what in self.waiter.wait(timeout):
                    # No worker: a queue has room (flushed above). Not live: a late event from a gone worker.
                    if w is not None and w.wid in self.live:
                        self._read(w, exited=what == "exit")
        except KeyboardInterrupt:  # Ctrl-C, or a test that raised it
            self.pool.stop.set()
            self._end_queues()  # wakes the workers with nothing to do
            patience = 1
            raise
        finally:
            self.waiter.close()
            self.pool.stop.set()
            deadline = time.monotonic() + patience
            for w in self.workers:
                w.proc.join(timeout=max(0.0, deadline - time.monotonic()))
                if w.proc.is_alive():
                    w.proc.terminate()
            self.pool.close()
        if self.feeder.error is not None:
            raise self.feeder.error  # a bug in ok: discovery itself failed

    # --- workers ----------------------------------------------------------

    def _start_worker(self, slot: int, first=None) -> _Worker:
        w = _Worker(len(self.workers), slot, *self.pool.start(self.opts, len(self.workers), slot == 0, first))
        self.workers.append(w)
        if self.fed_all:
            self.pool.tasks.put(None)  # the end markers already sent are spoken for
            self.pool.lane.put(None)  # in case the worker it replaces already took the lane's
        return w

    def _watch(self, w: _Worker) -> None:
        self.live[w.wid] = w
        self.waiter.add(w.conn, (w, "conn"))
        if w.proc.sentinel is not None:  # forked workers: their pipe's end is the exit
            self.waiter.add(w.proc.sentinel, (w, "exit"))

    def _unwatch(self, w: _Worker) -> None:
        del self.live[w.wid]
        self.waiter.remove(w.conn)
        if w.proc.sentinel is not None:
            self.waiter.remove(w.proc.sentinel)

    # --- tests out, results in ----------------------------------------------

    def _discover(self) -> float | None:
        """Find and queue some more tests. Returns how long to wait for results after that."""
        if self.feeder.done:
            return None  # nothing left to do but wait
        moving = self.feeder.step(self.pool.stop)
        if self.feeder.done:
            self._end_queues()
            return None
        # Discovery has more: just look for results, or wait a little if it is
        # holding back until results come in.
        return 0 if moving else 0.01

    def _end_queues(self) -> None:
        self.pool.lane.put(None)
        for _ in self.workers:
            self.pool.tasks.put(None)
        self.fed_all = True

    def _read(self, w: _Worker, exited: bool) -> None:
        """Handle what a worker sent; everything it sent, if it has exited."""
        done = False
        for kind, payload in w.inbox.drain() if exited else w.inbox.read():
            if kind == "result":
                self.feeder.result(payload["duration"])
                if self.on_result(payload):
                    self.pool.stop.set()
            elif kind == "started":
                self.on_started(payload)
            elif kind == "took":
                w.batch, w.batch_from_lane = payload
            elif kind == "interrupted":
                raise KeyboardInterrupt
            else:  # done
                self.summary.session_errors += payload
                done = True
        if done:
            self._unwatch(w)
        elif w.inbox.eof:  # it left without saying "done"
            self._unwatch(w)
            self._crashed(w)

    def _crashed(self, w: _Worker) -> None:
        w.running = _read_running(w.running_buf)
        if _report_crash(w, self.on_result, self.summary):
            self.pool.stop.set()
        # One that died before its first test isn't replaced: the next would
        # most likely die the same way, and the run would never end.
        if w.running is None or self.pool.stop.is_set():
            return
        # Keep the pool at strength so queued tests still run. The
        # replacement first runs what was left of the crashed batch.
        rest = _left_over(w)
        self._watch(self._start_worker(w.slot, (rest, w.batch_from_lane) if rest else None))


def _left_over(w: _Worker) -> list:
    """Tests of a crashed worker's file that never started."""
    ids = [i.nodeid for i in w.batch]
    return w.batch[ids.index(w.running) + 1 :] if w.running in ids else []


def _report_crash(w: _Worker, on_result, summary: Summary) -> bool:
    """Report it as an error of the test that was running; True if the run should stop (-x)."""
    w.proc.join(timeout=1)
    msg = f"worker {w.wid} died (exit code {w.proc.exitcode})"
    if w.running is None:
        summary.session_errors.append(f"[crash] {msg} before it ran a test, so some tests may not have run")
        return False
    return on_result(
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


def _use_multiprocessing() -> bool:
    # OK_WORKERS=multiprocessing keeps the old way on Linux and macOS too, in
    # case plain fork ever misbehaves somewhere.
    return _WINDOWS or os.environ.get("OK_WORKERS") == "multiprocessing"


class _MpPool:
    """Workers from multiprocessing: Windows, or when asked for."""

    def __init__(self):
        import multiprocessing as mp

        method = "spawn" if _WINDOWS else "fork" if sys.platform.startswith("linux") else "forkserver"
        self.ctx = mp.get_context(method)
        self.tasks = self.ctx.Queue()
        self.lane = self.ctx.Queue()
        self.stop = self.ctx.Event()

    def start(self, opts: Options, wid: int, reads_lane: bool, first=None):
        """(process, the main end of its result pipe, shared memory for the test it is running)."""
        from multiprocessing.sharedctypes import RawArray

        reader, writer = self.ctx.Pipe(duplex=False)
        running = RawArray("c", RUNNING_SIZE)
        args = (opts, wid, writer, running, self.tasks, self.stop, self.lane if reads_lane else None, first)
        p = self.ctx.Process(target=_worker_main, args=args, name=f"ok-worker-{wid}", daemon=True)
        p.start()
        writer.close()
        return p, reader, running

    def flush(self) -> list:
        return []  # the queues have threads of their own for that

    def close(self) -> None:
        # Work left on the queues after -x or Ctrl-C will never be read; don't
        # let their feeder threads hold up exit trying to write it.
        self.tasks.cancel_join_thread()
        self.lane.cancel_join_thread()


class _Fd:
    """A bare file descriptor that selectors, ``_Sender`` and ``_Inbox`` can use."""

    def __init__(self, fd: int):
        self.fd = fd

    def fileno(self) -> int:
        return self.fd

    def close(self) -> None:
        os.close(self.fd)


class _Flag:
    """A stop flag in shared memory, for forked workers."""

    def __init__(self):
        import mmap

        self.mem = mmap.mmap(-1, 1)

    def set(self) -> None:
        self.mem[0] = 1

    def is_set(self) -> bool:
        return self.mem[0] == 1


class _PipeQueue:
    """A queue on a pipe: the main process writes, any number of forked workers read.

    Each message is a length-prefixed pickle. The main process is the only
    writer and never blocks: what the pipe can't take yet waits in ``out``
    until the main loop sees the pipe writable again (``flush``). A worker
    holds a one-byte token, read from a second pipe, while it reads a message,
    so two workers never split one between them.
    """

    RECHECK = 0.02  # longest wait, in seconds, before looking for the token again

    class Empty(Exception):
        pass

    def __init__(self, shared: bool):
        import pickle

        self.dumps = pickle.dumps
        self.loads = pickle.loads
        self.r, self.w = os.pipe()
        os.set_blocking(self.w, False)
        self.out = bytearray()
        self.token = None
        if shared:
            self.token = os.pipe()
            os.set_blocking(self.token[0], False)
            os.write(self.token[1], b"t")

    # main process
    def fileno(self) -> int:
        return self.w

    def put(self, obj) -> None:
        data = self.dumps(obj, -1)
        self.out += _HEADER.pack(len(data)) + data
        self.flush()

    def flush(self) -> bool:
        """Write what the pipe takes; True if some is still waiting."""
        if self.out:
            try:
                n = os.write(self.w, self.out)
            except BlockingIOError:
                n = 0
            del self.out[:n]
        return bool(self.out)

    # worker
    def in_worker(self) -> None:
        os.close(self.w)  # so a worker sees the end if the main process dies

    def get(self, timeout: float | None = None):
        import select

        deadline = None if timeout is None else time.monotonic() + timeout
        if self.token is not None and not self._take_token(deadline):
            raise self.Empty
        try:
            if deadline is not None:
                left = max(0.0, deadline - time.monotonic())
                if not select.select([self.r], [], [], left)[0]:
                    raise self.Empty
            head = self._read(4)
            if head is None:
                return None  # the main process is gone
            body = self._read(_HEADER.unpack(head)[0])
            return None if body is None else self.loads(body)
        finally:
            if self.token is not None:
                os.write(self.token[1], b"t")

    def get_nowait(self):
        return self.get(0.0)

    def _take_token(self, deadline) -> bool:
        import select

        while True:
            left = self.RECHECK
            if deadline is not None:
                left = min(left, max(0.0, deadline - time.monotonic()))
            # Try the read whatever select says: with several processes waiting
            # on one pipe, macOS sometimes never wakes one of them, though the
            # token is there. Waiting on select alone hung whole runs.
            select.select([self.token[0]], [], [], left)
            try:
                os.read(self.token[0], 1)
                return True
            except BlockingIOError:
                pass  # another worker has it
            if deadline is not None and time.monotonic() >= deadline:
                return False

    def _read(self, n: int):
        buf = b""
        while len(buf) < n:
            chunk = os.read(self.r, n - len(buf))
            if not chunk:
                return None  # the main process is gone
            buf += chunk
        return buf


class _ForkedProcess:
    """Just enough of multiprocessing.Process for a worker made with os.fork."""

    sentinel = None

    def __init__(self, pid: int):
        self.pid = pid
        self.exitcode: int | None = None

    def _reap(self) -> None:
        if self.exitcode is not None:
            return
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:  # pragma: no cover - already reaped
            self.exitcode = -1
            return
        if pid:
            self.exitcode = os.waitstatus_to_exitcode(status)

    def join(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            self._reap()
            if self.exitcode is not None or time.monotonic() >= deadline:
                return
            time.sleep(0.002)

    def is_alive(self) -> bool:
        self._reap()
        return self.exitcode is None

    def terminate(self) -> None:
        import signal

        os.kill(self.pid, signal.SIGTERM)


class _ForkPool:
    """Workers made with a plain os.fork, talking over pipes (Linux and macOS).

    Workers are started before discovery imports anything, so the main
    process has no threads and little state when it forks.
    """

    def __init__(self):
        self.tasks = _PipeQueue(shared=True)
        self.lane = _PipeQueue(shared=False)
        self.stop = _Flag()

    def start(self, opts: Options, wid: int, reads_lane: bool, first=None):
        """(process, the main end of its result pipe, shared memory for the test it is running)."""
        import mmap

        reader, writer = os.pipe()
        running = mmap.mmap(-1, RUNNING_SIZE)
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:  # the worker
            code = 0
            try:
                os.close(reader)
                self.tasks.in_worker()
                self.lane.in_worker()
                if sys.stdin is not None:  # None when ok was started with stdin closed
                    with contextlib.suppress(OSError):
                        sys.stdin.close()
                sys.stdin = open(os.devnull)
                lane = self.lane if reads_lane else None
                _worker_main(opts, wid, _Fd(writer), running, self.tasks, self.stop, lane, first)
            except KeyboardInterrupt:  # pragma: no cover - Ctrl-C in a forked worker
                code = 1
            except BaseException:  # noqa: BLE001 - nothing above this frame may run in a worker
                code = 1
                with contextlib.suppress(BaseException):
                    import traceback

                    traceback.print_exc()
            finally:
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                finally:
                    os._exit(code)
        os.close(writer)
        return _ForkedProcess(pid), _Fd(reader), running

    def flush(self) -> list:
        return [(self.tasks, self.tasks.flush()), (self.lane, self.lane.flush())]

    def close(self) -> None:
        pass
