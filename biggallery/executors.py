"""Thread pools for filesystem and CPU work, with a per-device gate for hung network shares.

Every call that touches the photo filesystem goes through :meth:`Executors.run_io` (or holds a permit from
:meth:`Executors.try_acquire` while a worker process reads the file) for the device it touches. Each device gets
a fixed number of permits. A device is *down* while all of its permits are held by operations older than
``stuck_after``; new operations on it then fail fast with :class:`DeviceDown` instead of queueing behind calls
that may never return (hard NFS mounts, a sleeping NAS). It is up again as soon as any stuck operation returns,
so no timers or probes are needed. CPU work (SQLite reads, decoding cached tiles) uses a separate pool that
never touches the photo filesystem, so a hung share cannot starve it.
"""
import asyncio
import contextlib
import os
import time
from concurrent.futures import ThreadPoolExecutor

from biggallery.config import CPU_THREADS, IO_PERMITS_PER_DEVICE, IO_STUCK_AFTER_S, IO_THREADS

_RECHECK_S = 1.0


class DeviceDown(OSError):
    """Raised when an operation targets a device whose permits are all held by stuck operations."""


class _Gate:
    def __init__(self, permits):
        self.permits = permits
        self.started = {}
        self.released = asyncio.Event()

    def down(self, now, stuck_after):
        return len(self.started) >= self.permits and all(now - t > stuck_after for t in self.started.values())


class Executors:
    """Owns the io and cpu thread pools and the per-device gates.

    :param int io_threads: io pool size
    :param int cpu_threads: cpu pool size
    :param int permits: concurrent operations allowed per device (io calls plus worker jobs)
    :param float stuck_after: seconds after which an in-flight operation counts as stuck
    """

    def __init__(self, io_threads=IO_THREADS, cpu_threads=CPU_THREADS, permits=IO_PERMITS_PER_DEVICE,
                 stuck_after=IO_STUCK_AFTER_S):
        self._io = ThreadPoolExecutor(io_threads, thread_name_prefix='bg-io')
        self._cpu = ThreadPoolExecutor(cpu_threads, thread_name_prefix='bg-cpu')
        self._permits = permits
        self._stuck_after = stuck_after
        self._gates = {}

    def _gate(self, dev):
        gate = self._gates.get(dev)
        if gate is None:
            gate = self._gates[dev] = _Gate(self._permits)
        return gate

    def is_down(self, dev):
        """Return whether ``dev`` is currently considered down.

        :param int dev: device number (``st_dev``)
        :rtype: bool
        """
        gate = self._gates.get(dev)
        return gate is not None and gate.down(time.monotonic(), self._stuck_after)

    def try_acquire(self, dev):
        """Take one of ``dev``'s permits without waiting.

        :param int dev: device number
        :return: a release callable, or None if no permit is free
        :raises DeviceDown: if the device is down
        """
        gate = self._gate(dev)
        if gate.down(time.monotonic(), self._stuck_after):
            raise DeviceDown(f'device {dev} is not responding')
        if len(gate.started) >= gate.permits:
            return None
        token = object()
        gate.started[token] = time.monotonic()

        def release():
            if gate.started.pop(token, None) is not None:
                gate.released.set()
        return release

    async def acquire(self, dev):
        """Wait for one of ``dev``'s permits, failing fast whenever the device is down.

        :param int dev: device number
        :return: a release callable
        :raises DeviceDown: if the device is (or goes) down while waiting
        """
        gate = self._gate(dev)
        while True:
            release = self.try_acquire(dev)
            if release is not None:
                return release
            gate.released.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(gate.released.wait(), _RECHECK_S)

    async def run_io(self, dev, fn, *args):
        """Run a filesystem call on the io pool under ``dev``'s gate.

        The permit is held until the thread returns, even if the awaiting task is cancelled, so calls stuck in
        the kernel keep counting against the device.

        :param int dev: device number the call touches
        :param fn: callable to run
        :return: the callable's result
        :raises DeviceDown: if the device is down
        """
        release = await self.acquire(dev)
        loop = asyncio.get_running_loop()
        try:
            future = self._io.submit(fn, *args)
        except BaseException:
            release()
            raise
        future.add_done_callback(lambda _: _call_soon(loop, release))
        return await asyncio.wrap_future(future)

    async def run_cpu(self, fn, *args):
        """Run a CPU-bound call that does not touch the photo filesystem on the cpu pool.

        :param fn: callable to run
        :return: the callable's result
        """
        return await asyncio.get_running_loop().run_in_executor(self._cpu, fn, *args)

    def close_fd(self, fd):
        """Close ``fd`` on the io pool without waiting (closing a descriptor that a stuck read is using can block).

        :param int fd: file descriptor
        """
        self.run_soon(os.close, fd)

    def run_soon(self, fn, *args):
        """Run a quick filesystem call on the io pool without waiting for it or gating it (cleanup work).

        :param fn: callable to run
        """
        future = self._io.submit(fn, *args)
        future.add_done_callback(lambda f: f.exception())

    def stats(self):
        """Return gate counters for ``/api/stats``.

        :return: ``{dev: {'in_flight': n, 'down': bool}}``
        :rtype: dict
        """
        now = time.monotonic()
        return {str(dev): {'in_flight': len(g.started), 'down': g.down(now, self._stuck_after)}
                for dev, g in self._gates.items()}

    def shutdown(self):
        """Stop accepting work; do not wait for stuck threads."""
        self._io.shutdown(wait=False, cancel_futures=True)
        self._cpu.shutdown(wait=False, cancel_futures=True)


def _call_soon(loop, fn):
    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(fn)
