"""Worker processes for thumbnail jobs: one job per worker at a time, per-job deadline, crash isolation.

``concurrent.futures.ProcessPoolExecutor`` fails every in-flight future when one worker dies, so the file that
crashed a decoder could not be identified (and would crash it again when retried). Here each worker has its
own pipe: a crash or a missed deadline fails exactly the job that worker was running, and the worker is
replaced. All bookkeeping happens on the event loop thread; a dispatcher thread only waits on the pipes and
process sentinels and hands events back with ``call_soon_threadsafe``.
"""
import asyncio
import contextlib
import multiprocessing
import multiprocessing.connection
import os
import signal
import threading
import time

from biggallery.config import JOB_DEADLINE_S, WORKER_NICE
from biggallery.thumbs import ERR_DECODE, ERR_IO, JobError

ERR_TIMEOUT = 'timeout'
ERR_CRASH = 'crash'
_MAX_ZOMBIES_PER_WORKER = 2


def _worker_main(conn, nice):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    os.environ['VIPS_CONCURRENCY'] = '1'
    with contextlib.suppress(OSError):
        os.nice(nice)
    import pyvips
    pyvips.cache_set_max(0)
    from biggallery import thumbs
    while True:
        try:
            job = conn.recv()
        except (EOFError, OSError):
            return
        try:
            result = thumbs.run_job(job)
        except MemoryError as exc:
            result = JobError(ERR_DECODE, f'out of memory: {exc}')
        except Exception as exc:  # noqa: BLE001 - report any failure as this job's error, keep the worker
            result = JobError(ERR_DECODE, f'{type(exc).__name__}: {exc}')
        try:
            conn.send(result)
        except (EOFError, OSError):
            return
        except Exception as exc:  # noqa: BLE001 - an unpicklable result is this job's error
            conn.send(JobError(ERR_DECODE, f'cannot return result: {exc}'))


class _Worker:
    __slots__ = ('process', 'conn', 'future', 'started')

    def __init__(self, process, conn):
        self.process = process
        self.conn = conn
        self.future = None
        self.started = 0.0


class WorkerPool:
    """A fixed-size pool of worker processes.

    :param int size: number of worker processes
    :param float deadline: seconds before a running job is killed and reported as ``timeout``
    :param int nice: niceness applied inside each worker
    """

    def __init__(self, size, deadline=JOB_DEADLINE_S, nice=WORKER_NICE):
        self._size = size
        self._deadline = deadline
        self._nice = nice
        self._ctx = multiprocessing.get_context('spawn')
        self._loop = None
        self._workers = []
        self._idle = None
        self._zombies = []
        self._wake_r, self._wake_w = self._ctx.Pipe(duplex=False)
        self._lock = threading.Lock()
        self._closed = False
        self._thread = None
        self._watchdog = None
        self.jobs_done = 0
        self.jobs_failed = 0

    async def start(self):
        """Spawn the workers and the dispatcher thread."""
        self._loop = asyncio.get_running_loop()
        self._idle = asyncio.Queue()
        os.environ['VIPS_CONCURRENCY'] = '1'
        for _ in range(self._size):
            self._spawn()
        self._thread = threading.Thread(target=self._dispatch, name='bg-pool', daemon=True)
        self._thread.start()
        self._watchdog = asyncio.ensure_future(self._watch())

    def idle_count(self):
        """Return how many workers are free right now.

        :rtype: int
        """
        return self._idle.qsize()

    async def run(self, job):
        """Run ``job`` on the next free worker.

        :param job: a picklable job understood by :func:`biggallery.thumbs.run_job`
        :return: the job's result, or a :class:`JobError` (``timeout`` / ``crash`` included)
        """
        while True:
            worker = await self._idle.get()
            if worker in self._workers:
                break
        worker.future = self._loop.create_future()
        worker.started = time.monotonic()
        try:
            worker.conn.send(job)
        except (OSError, ValueError) as exc:
            self._replace(worker, JobError(ERR_CRASH, f'send failed: {exc}'))
            return await worker.future
        return await worker.future

    async def close(self):
        """Stop the dispatcher and terminate every worker."""
        self._closed = True
        if self._watchdog:
            self._watchdog.cancel()
        self._wake()
        with self._lock:
            workers = list(self._workers)
        for w in workers + self._zombies:
            w.process.kill()
        for w in workers + self._zombies:
            w.process.join(1)

    def stats(self):
        """Return counters for ``/api/stats``.

        :rtype: dict
        """
        return {'workers': len(self._workers), 'idle': self.idle_count(), 'zombies': len(self._zombies),
                'done': self.jobs_done, 'failed': self.jobs_failed}

    def _spawn(self):
        parent, child = self._ctx.Pipe()
        process = self._ctx.Process(target=_worker_main, args=(child, self._nice), daemon=True)
        process.start()
        child.close()
        worker = _Worker(process, parent)
        with self._lock:
            self._workers.append(worker)
        self._idle.put_nowait(worker)
        self._wake()

    def _wake(self):
        with contextlib.suppress(OSError):
            self._wake_w.send_bytes(b'.')

    def _finish(self, worker, result):
        future, worker.future = worker.future, None
        if isinstance(result, JobError):
            self.jobs_failed += 1
        else:
            self.jobs_done += 1
        if future is not None and not future.done():
            future.set_result(result)

    def _on_result(self, worker, result):
        if worker not in self._workers or worker.future is None:
            return
        self._finish(worker, result)
        self._idle.put_nowait(worker)

    def _on_dead(self, worker):
        if worker in self._workers:
            self._replace(worker, JobError(ERR_CRASH, f'worker exited with code {worker.process.exitcode}'))

    def _replace(self, worker, error):
        with self._lock:
            self._workers.remove(worker)
        with contextlib.suppress(OSError):
            worker.conn.close()
        if worker.process.is_alive():
            worker.process.kill()
            self._zombies.append(worker)
        self._finish(worker, error)
        if not self._closed and len(self._zombies) < _MAX_ZOMBIES_PER_WORKER * self._size:
            self._spawn()

    async def _watch(self):
        while not self._closed:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            for worker in list(self._workers):
                if worker.future is not None and now - worker.started > self._deadline:
                    self._replace(worker, JobError(ERR_TIMEOUT, f'no result after {self._deadline:.0f}s'))
            for zombie in list(self._zombies):
                zombie.process.join(0)
                if not zombie.process.is_alive():
                    self._zombies.remove(zombie)
            while len(self._workers) < self._size and len(self._zombies) < _MAX_ZOMBIES_PER_WORKER * self._size:
                self._spawn()

    def _dispatch(self):
        reported = set()
        while not self._closed:
            with self._lock:
                reported.intersection_update(self._workers)
                workers = [w for w in self._workers if w not in reported]
            waitables = {self._wake_r: None}
            for w in workers:
                waitables[w.conn] = w
                waitables[w.process.sentinel] = w
            try:
                ready = multiprocessing.connection.wait(list(waitables), timeout=1.0)
            except OSError:
                continue
            for obj in ready:
                if obj is self._wake_r:
                    with contextlib.suppress(EOFError, OSError):
                        while self._wake_r.poll():
                            self._wake_r.recv_bytes()
                    continue
                worker = waitables[obj]
                if worker in reported:
                    continue
                if obj is worker.conn:
                    try:
                        result = worker.conn.recv()
                    except (EOFError, OSError):
                        reported.add(worker)
                        self._call(self._on_dead, worker)
                        continue
                    self._call(self._on_result, worker, result)
                else:
                    reported.add(worker)
                    self._call(self._on_dead, worker)

    def _call(self, fn, *args):
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(fn, *args)


def is_transient(error):
    """Return whether a job error may succeed on retry (I/O trouble, timeouts, crashes).

    :param JobError error: the error
    :rtype: bool
    """
    return error.kind in (ERR_IO, ERR_TIMEOUT, ERR_CRASH)
