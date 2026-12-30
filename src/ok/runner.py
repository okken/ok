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
``@ok.resource``, or in compat mode ``pytest.mark.xdist_group``) go on a second queue, the resource lane, instead. Only the
worker in slot 0 reads it, and it takes lane work before anything else, so
those tests run one at a time while the other workers keep going.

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

from ok.discover import iter_batches, iter_items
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


def _executor(
    root: str, capture: bool, compat: bool, worker: str = "main", rewrite: bool = False, startup=None
) -> Executor:
    if compat:
        from ok.compat import CompatExecutor

        return CompatExecutor(root, capture=capture, worker=worker, rewrite=rewrite)
    ex = Executor(root, capture=capture, worker=worker, rewrite=rewrite)
    if startup:
        ex.fixtures.startup_values = startup
    return ex


def _batches(opts: Options):
    if opts.compat:
        from ok.compat import iter_compat_batches

        return iter_compat_batches(opts.paths, opts.keyword, opts.root)
    return iter_batches(opts.paths, opts.keyword, opts.root, opts.select)


def _items(opts: Options):
    if not opts.compat:
        return iter_items(opts.paths, opts.keyword, opts.root, opts.select)
    return (i for work, _ in _batches(opts) for i in (work if isinstance(work, list) else [work]))


class Summary:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.first_result_after: float | None = None
        self.duration = 0.0
        self.session_errors: list[str] = []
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
                _run_parallel(opts, on_result, summary, on_started)
    except KeyboardInterrupt:  # Ctrl-C, or a test that raised it
        summary.interrupted = True
    finally:
        if started is not None:
            summary.session_errors += started.finish()
    summary.duration = time.perf_counter() - t0
    reporter.finish(summary)
    return summary


def _run_inline(opts: Options, on_result, summary: Summary, on_started=None) -> None:
    ex = _executor(opts.root, opts.capture, opts.compat, rewrite=opts.rewrite, startup=opts.startup)
    ex.on_start = on_started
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
        self.empty = getattr(tasks, "Empty", None) or _queue_empty()

    def get(self):
        """Return ``(work, from_lane)``; ``(None, False)`` when both queues are done."""
        while not (self.lane_done and self.tasks_done):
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
            if not self.tasks_done:
                try:
                    work = self.tasks.get(timeout=None if self.lane_done else self.POLL)
                except self.empty:
                    continue
                if work is None:
                    self.tasks_done = True
                    continue
                return work, False
        return None, False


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


def _worker_main(
    wid: int, root: str, capture: bool, compat: bool, tasks, conn, stop, running,
    first=None, lane=None, rewrite: bool = False, startup=None, report_starts: bool = False,
) -> None:
    # Before each test the worker writes its id into ``running``, shared
    # memory the main process reads only if the worker dies. That is how a
    # crash gets pinned on the test that caused it, without a message per test.
    # ``first`` is (work, from_lane): what was left of a crashed worker's file.
    sys.path.insert(0, root)
    conn = _Sender(conn)
    ex = _executor(root, capture, compat, worker=f"w{wid}", rewrite=rewrite, startup=startup)
    if report_starts:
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
    def __init__(self, wid: int, proc, conn, slot: int, running):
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

    def __init__(self, opts: Options, tasks, lane):
        self.work = iter(_batches(opts))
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
        except BaseException as e:  # noqa: BLE001 - raised again once the workers are stopped  # pragma: no cover
            self.error = e
            self.done = True
        return True

    def _send_pending(self) -> None:
        items, self.pending = self.pending, []  # a new list: the queue pickles the old one later
        if items:
            self.tasks.put(items[0] if len(items) == 1 else items)
            self.sent += len(items)


def _run_parallel(opts: Options, on_result, summary: Summary, on_started=None) -> None:
    pool = _MpPool() if _use_multiprocessing() else _ForkPool()
    tasks = pool.tasks
    lane = pool.lane  # tests that use a shared resource; only slot 0 reads it
    stop = pool.stop
    workers: dict[int, _Worker] = {}
    fed_all = False  # end markers are on the queues

    def start_worker(slot: int, first=None) -> None:
        wid = len(workers)
        p, reader, running = pool.start(
            wid,
            (wid, opts.root, opts.capture, opts.compat, tasks, None, stop, None,
             first, lane if slot == 0 else None, opts.rewrite, opts.startup, on_started is not None),
        )
        workers[wid] = _Worker(wid, p, reader, slot, running)
        if fed_all:
            tasks.put(None)  # the end markers already sent are spoken for
            if slot == 0:
                lane.put(None)  # in case the worker it replaces already took the lane's

    def end_queues() -> None:
        nonlocal fed_all
        lane.put(None)
        for _ in range(len(workers)):
            tasks.put(None)
        fed_all = True

    # Start every worker before any thread exists (the queues start theirs on
    # first use), so fork happens single-threaded.
    for slot in range(opts.workers):
        start_worker(slot)
    feeder = _Feeder(opts, tasks, lane)

    live = dict(workers)
    waiter = _Waiter()

    def watch(w: _Worker) -> None:
        waiter.add(w.conn, (w, "conn"))
        if w.proc.sentinel is not None:  # forked workers: their pipe's end is the exit
            waiter.add(w.proc.sentinel, (w, "exit"))

    def unwatch(w: _Worker) -> None:
        waiter.remove(w.conn)
        if w.proc.sentinel is not None:
            waiter.remove(w.proc.sentinel)

    for w in live.values():
        watch(w)
    try:
        while live:
            timeout = None  # discovery is over: wait for results
            if not feeder.done:
                moving = feeder.step(stop)
                if feeder.done:
                    end_queues()
                else:
                    # Discovery has more: just look for results, or wait a little
                    # if it is holding back until results come in.
                    timeout = 0 if moving else 0.01
            for q, waiting in pool.flush():
                # What a pipe couldn't take yet: wake when it can take more.
                waiter.want_write(q, (None, "flush") if waiting else None)
            for w, what in waiter.wait(timeout):
                if w is None or w.wid not in live:
                    continue  # pragma: no cover - a late event from a gone worker
                if what == "conn":
                    msgs = w.inbox.read()
                else:
                    # Process exited. Read everything it sent; a crash is an exit without "done".
                    msgs = w.inbox.drain()
                done = False
                for kind, payload in msgs:
                    if kind == "result":
                        feeder.result(payload["duration"])
                        if on_result(payload):
                            stop.set()
                    elif kind == "started":
                        on_started(payload)
                    elif kind == "took":
                        w.batch, w.batch_from_lane = payload
                    elif kind == "interrupted":
                        raise KeyboardInterrupt
                    else:  # done
                        summary.session_errors += payload
                        done = True
                if done:
                    del live[w.wid]
                    unwatch(w)
                    continue
                exited = w.inbox.eof
                if exited:
                    del live[w.wid]
                    unwatch(w)
                    w.running = _read_running(w.running_buf)
                    _report_crash(w, on_result, summary)
                    if not stop.is_set():
                        # Keep the pool at strength so queued tests still run. The
                        # replacement first runs what was left of the crashed batch.
                        rest = _left_over(w)
                        start_worker(w.slot, (rest, w.batch_from_lane) if rest else None)
                        new = workers[len(workers) - 1]
                        live[new.wid] = new
                        watch(new)
    except KeyboardInterrupt:  # Ctrl-C, or a test that raised it
        stop.set()
        for w in workers.values():
            w.proc.terminate()
        raise
    finally:
        waiter.close()
        stop.set()
        for w in workers.values():
            w.proc.join(timeout=5)
            if w.proc.is_alive():  # pragma: no cover - a hung worker
                w.proc.terminate()
        pool.close()
    if feeder.error is not None:
        raise feeder.error  # pragma: no cover - discovery itself failed


def _left_over(w: _Worker) -> list:
    """Tests of a crashed worker's file that never started."""
    if w.running is None:  # pragma: no cover - a worker died between tests
        return w.batch  # died after taking the file, before its first test
    ids = [i.nodeid for i in w.batch]
    return w.batch[ids.index(w.running) + 1 :] if w.running in ids else []


def _report_crash(w: _Worker, on_result, summary: Summary) -> None:
    w.proc.join(timeout=1)
    msg = f"worker {w.wid} died (exit code {w.proc.exitcode})"
    if w.running is None:  # pragma: no cover - a worker died between tests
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

    def start(self, wid: int, args: tuple):
        from multiprocessing.sharedctypes import RawArray

        reader, writer = self.ctx.Pipe(duplex=False)
        running = RawArray("c", RUNNING_SIZE)
        args = args[:5] + (writer, args[6], running) + args[8:]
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
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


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
                return None  # pragma: no cover - the main process is gone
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
                if os.read(self.token[0], 1):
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
                return None  # pragma: no cover - the main process is gone
            buf += chunk
        return buf


class _ForkedProcess:
    """Just enough of multiprocessing.Process for a worker made with os.fork."""

    sentinel = None

    def __init__(self, pid: int):
        self.pid = pid
        self.exitcode: int | None = None

    def _reap(self, block: bool) -> None:
        if self.exitcode is not None:
            return
        try:
            pid, status = os.waitpid(self.pid, 0 if block else os.WNOHANG)
        except ChildProcessError:  # pragma: no cover - already reaped
            self.exitcode = -1
            return
        if pid:
            self.exitcode = os.waitstatus_to_exitcode(status)

    def join(self, timeout: float | None = None) -> None:
        if timeout is None:
            self._reap(True)
            return
        deadline = time.monotonic() + timeout
        while True:
            self._reap(False)
            if self.exitcode is not None or time.monotonic() >= deadline:
                return
            time.sleep(0.002)

    def is_alive(self) -> bool:
        self._reap(False)
        return self.exitcode is None

    def terminate(self) -> None:  # pragma: no cover - killing a stuck or interrupted worker
        import signal

        if self.is_alive():
            try:
                os.kill(self.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


class _ForkPool:
    """Workers made with a plain os.fork, talking over pipes (Linux and macOS).

    Workers are started before discovery imports anything, so the main
    process has no threads and little state when it forks.
    """

    def __init__(self):
        self.tasks = _PipeQueue(shared=True)
        self.lane = _PipeQueue(shared=False)
        self.stop = _Flag()

    def start(self, wid: int, args: tuple):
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
                _worker_main(*(args[:5] + (_Fd(writer), args[6], running) + args[8:]))
            except KeyboardInterrupt:  # pragma: no cover - Ctrl-C in a forked worker
                code = 1
            except BaseException:  # noqa: BLE001 - nothing above this frame may run in a worker  # pragma: no cover - a worker failing outside any test
                code = 1
                try:
                    import traceback

                    traceback.print_exc()
                except BaseException:  # noqa: BLE001
                    pass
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
