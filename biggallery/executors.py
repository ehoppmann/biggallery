"""Thread pools for filesystem and CPU work, with a per-device gate for hung network shares.

Every call that touches the photo filesystem goes through :meth:`Executors.run_io` with the device number it
touches. Each device gets a fixed number of permits. A device is *down* while all of its permits are held by
operations older than ``stuck_after``; new operations on it then fail fast with :class:`DeviceDown` instead of
queueing behind calls that may never return (hard NFS mounts, sleeping NAS). It is up again as soon as any
stuck operation returns, so no timers or probes are needed. CPU work (SQLite reads, decoding cached tiles)
uses a separate pool that never touches the photo filesystem, so a hung share cannot starve it.
"""
import asyncio
import contextlib
import time
from concurrent.futures import ThreadPoolExecutor

from biggallery.config import CPU_THREADS, IO_PERMITS_PER_DEVICE, IO_STUCK_AFTER_S, IO_THREADS


class DeviceDown(OSError):
    """Raised when an operation targets a device whose permits are all held by stuck operations."""


class _Gate:
    def __init__(self, permits):
        self.permits = permits
        self.semaphore = asyncio.Semaphore(permits)
        self.started = {}

    def down(self, now, stuck_after):
        return len(self.started) >= self.permits and all(now - t > stuck_after for t in self.started.values())


class Executors:
    """Owns the io and cpu thread pools and the per-device gates.

    :param int io_threads: io pool size (should be >= devices in use x permits per device)
    :param int cpu_threads: cpu pool size
    :param int permits: concurrent operations allowed per device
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
        :return: True while every permit is held by a stuck operation
        :rtype: bool
        """
        gate = self._gates.get(dev)
        return gate is not None and gate.down(time.monotonic(), self._stuck_after)

    @contextlib.asynccontextmanager
    async def permit(self, dev):
        """Hold one of ``dev``'s permits for the duration of the block.

        :param int dev: device number
        :raises DeviceDown: if the device is down
        """
        gate = self._gate(dev)
        if gate.down(time.monotonic(), self._stuck_after):
            raise DeviceDown(f'device {dev} is not responding')
        await gate.semaphore.acquire()
        token = object()
        gate.started[token] = time.monotonic()
        try:
            yield
        finally:
            del gate.started[token]
            gate.semaphore.release()

    async def run_io(self, dev, fn, *args):
        """Run a filesystem call on the io pool under ``dev``'s gate.

        The permit is held until the thread returns, even if the awaiting task is cancelled, so calls stuck in
        the kernel keep counting against the device.

        :param int dev: device number the call touches
        :param fn: callable to run
        :return: the callable's result
        :raises DeviceDown: if the device is down
        """
        gate = self._gate(dev)
        if gate.down(time.monotonic(), self._stuck_after):
            raise DeviceDown(f'device {dev} is not responding')
        await gate.semaphore.acquire()
        token = object()
        gate.started[token] = time.monotonic()
        loop = asyncio.get_running_loop()

        def release():
            del gate.started[token]
            gate.semaphore.release()

        def done(_):
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(release)

        try:
            future = self._io.submit(fn, *args)
        except BaseException:
            release()
            raise
        future.add_done_callback(done)
        return await asyncio.wrap_future(future)

    async def run_cpu(self, fn, *args):
        """Run a CPU-bound call that does not touch the photo filesystem on the cpu pool.

        :param fn: callable to run
        :return: the callable's result
        """
        return await asyncio.get_running_loop().run_in_executor(self._cpu, fn, *args)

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
