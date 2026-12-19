"""Process-wide work: pull misses from sessions, look them up, dedupe and dispatch generation jobs.

Work is pulled lazily. A session is asked for more indices only while its ready buffer has room, and only as
many jobs are queued as the pool can start soon, so a want covering 100k items costs nothing until the items
are actually needed.
"""
import asyncio
import collections
import contextlib
import logging

from biggallery import vfs
from biggallery.executors import DeviceDown
from biggallery.pool import is_transient
from biggallery.thumbs import ERR_IO, FMT_RAW, JobError, ThumbJob, ThumbResult
from biggallery.tiles import ERROR_RECORD, Record

log = logging.getLogger(__name__)
_LOOKUP_BATCH = 256


class _Job:
    __slots__ = ('key', 'source', 'tier', 'waiters')

    def __init__(self, key, source, tier):
        self.key = key
        self.source = source
        self.tier = tier
        self.waiters = []


class Scheduler:
    """Feeds sessions from the tile store and the worker pool.

    :param root: canonical root
    :param listings: :class:`biggallery.listing.ListingService`
    :param tiles: :class:`biggallery.tiles.TileStore`
    :param pool: :class:`biggallery.pool.WorkerPool`
    :param executors: :class:`biggallery.executors.Executors`
    :param int pool_size: number of workers (bounds queued and in-flight jobs)
    """

    def __init__(self, root, listings, tiles, pool, executors, pool_size):
        self._root = root
        self._listings = listings
        self._tiles = tiles
        self._pool = pool
        self._ex = executors
        self._pool_size = pool_size
        self.sessions = []
        self._jobs = {}
        self._queue = collections.deque()
        self._inflight = 0
        self._wake = asyncio.Event()
        self._task = None
        self.dispatched = 0
        self.wasted_results = 0
        self.lookups = 0
        self.hits = 0

    def start(self):
        """Start the scheduling loop."""
        self._task = asyncio.ensure_future(self._run())

    async def stop(self):
        """Stop the scheduling loop."""
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def register(self, session):
        """Start serving ``session``.

        :param session: :class:`biggallery.session.Session`
        """
        self.sessions.append(session)

    def unregister(self, session):
        """Stop serving ``session``.

        :param session: :class:`biggallery.session.Session`
        """
        with contextlib.suppress(ValueError):
            self.sessions.remove(session)

    def wake(self):
        """Ask the loop to look for work."""
        self._wake.set()

    def stats(self):
        """Return counters for ``/api/stats``.

        :rtype: dict
        """
        return {'queued_jobs': len(self._queue), 'inflight_jobs': self._inflight, 'sessions': len(self.sessions),
                'lookups': self.lookups, 'hits': self.hits, 'dispatched': self.dispatched,
                'wasted_results': self.wasted_results}

    async def _run(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                await self._pull()
                self._dispatch()
            except Exception:  # noqa: BLE001 - keep scheduling; the next wake retries
                log.exception('scheduler step failed')

    async def _pull(self):
        progress = True
        while progress and len(self._queue) < 2 * self._pool_size:
            progress = False
            for session in list(self.sessions):
                if not session.has_room():
                    continue
                want = session.want
                indices = session.next_misses(_LOOKUP_BATCH)
                if not indices:
                    continue
                progress = True
                await self._lookup(session, want, indices)
                if len(self._queue) >= 2 * self._pool_size:
                    break

    async def _lookup(self, session, want, indices):
        listing, stream = want.listing, want.stream
        tier = stream[2]
        sources = [listing.source(self._root, i) for i in indices]
        keys = [(vfs.source_key(src), tier) for src in sources]
        records = await self._ex.run_cpu(self._tiles.lookup, keys)
        self.lookups += len(keys)
        for index, src, key, record in zip(indices, sources, keys, records):
            if record is not None:
                self.hits += 1
                session.offer(stream, index, record)
            elif self._tiles.recently_failed(key[0]):
                session.release(stream, index)
            else:
                job = self._jobs.get(key)
                if job is None:
                    job = self._jobs[key] = _Job(key, src, tier)
                    self._queue.append(job)
                job.waiters.append((session, stream, index))

    def _dispatch(self):
        while self._inflight < self._pool_size and self._queue:
            job = self._queue.popleft()
            job.waiters = [w for w in job.waiters if w[0].wants(w[1], w[2])]
            if not job.waiters:
                del self._jobs[job.key]
                continue
            self._inflight += 1
            self.dispatched += 1
            asyncio.ensure_future(self._execute(job))

    async def _execute(self, job):
        healthy = True
        try:
            async with self._ex.permit(job.source.dev):
                result = await self._pool.run(ThumbJob(job.source, job.tier))
        except DeviceDown as exc:
            result, healthy = JobError(ERR_IO, str(exc)), False
        finally:
            self._inflight -= 1
            self._jobs.pop(job.key, None)
        try:
            self._deliver(job, result, healthy)
        finally:
            self.wake()

    def _deliver(self, job, result, healthy):
        if isinstance(result, ThumbResult):
            self._tiles.put(job.key[0], result.validator, result.tiles)
            by_tier = {t.tier: t for t in result.tiles}
            for session, stream, index in job.waiters:
                tile = by_tier[stream[2]]
                if not session.offer(stream, index, Record(tile.width, tile.height, FMT_RAW, tile.rgba)):
                    self.wasted_results += 1
                    session.release(stream, index)
            return
        deterministic = self._record_error(job, result, healthy)
        for session, stream, index in job.waiters:
            if deterministic:
                session.offer(stream, index, ERROR_RECORD)
            else:
                session.release(stream, index)

    def _record_error(self, job, error, healthy):
        if not is_transient(error):
            log.info('cannot thumbnail %s: %s', job.key[0], error.message)
        return self._tiles.put_error(job.key[0], None, is_transient(error), healthy)
