"""Process-wide work: pull misses from sessions, look them up, dedupe and dispatch generation jobs.

Work is pulled lazily: a session is asked for more indices only while its ready buffer has room and the job
queue (including container previews waiting to start) is below its bound, so a want covering 100k items costs
nothing until the items are needed. Jobs are dispatched in the order of the current view's forward sweep (see
:meth:`biggallery.session.Session.rank`; the view may have moved since a job was queued): from the top-left visible
item forward, so the workers read neighbouring files and a disk reads in one direction. They are dispatched only
when the source's device grants a permit, so a slow or hung share never holds up work for other devices.

Cold JPEGs wanted above EXIF_MAX_TIER first get a *preview* tile at EXIF_MAX_TIER, from the store or from a
fast job that reads only the embedded EXIF preview. For visible images preview jobs dispatch before full decodes,
so a screen of cold camera images is covered within a fraction of a second while the full-quality tiles follow.
In the look-ahead they rank after every full decode and are dropped when their image's full job starts, so they
only run for images that became visible before that: the disk is not swept twice.

Folders and archives in the window get their tile's *children*: the images
:class:`biggallery.previews.PreviewService` chooses for it, sent one tier below the target with ``sub`` 1-4, then a
count record once every child has been sent or has failed. At most PREVIEW_SCANS container lookups are awaited at
once, each given up after IO_STUCK_AFTER_S so a hung share cannot hold the slots (the lookup itself goes on while
its tile is still wanted, so the next request finds its result).
"""
import asyncio
import contextlib
import logging

from biggallery import vfs
from biggallery.config import EXIF_MAX_TIER, IO_STUCK_AFTER_S, PREVIEW_SCANS, TIERS
from biggallery.executors import DeviceDown
from biggallery.jobs import ERR_CRASH, ERR_IO, FMT_RAW, JobError, ThumbJob, ThumbResult
from biggallery.tiles import ERROR_RECORD, FMT_COUNT, Record

log = logging.getLogger(__name__)
_LOOKUP_BATCH = 256


class _Container:
    """A container tile whose children are being gathered; its count is sent when none are outstanding."""

    __slots__ = ('session', 'stream', 'index', 'count', 'outstanding', 'failed')

    def __init__(self, session, stream, index, count):
        self.session = session
        self.stream = stream
        self.index = index
        self.count = count
        self.outstanding = count
        self.failed = False

    def child_done(self, transient=False):
        if self.failed:
            return
        if transient:
            self.failed = True
            self.session.release(self.stream, self.index)
            return
        self.outstanding -= 1
        if self.outstanding <= 0:
            self.session.offer(self.stream, self.index, Record(self.count, 0, FMT_COUNT, b''))


class _Job:
    __slots__ = ('key', 'source', 'tier', 'preview', 'waiters', 'seen')

    def __init__(self, key, source, tier, preview=False):
        self.key = key
        self.source = source
        self.tier = tier
        self.preview = preview
        self.waiters = []
        self.seen = set()

    def add_waiter(self, session, stream, index, sub=0, container=None):
        marker = (id(session), stream, index, sub)
        if marker not in self.seen:
            self.seen.add(marker)
            self.waiters.append((session, stream, index, sub, container))

    def live_waiters(self):
        self.waiters = [w for w in self.waiters if w[0].wants(w[1], w[2])]
        self.seen = {(id(w[0]), w[1], w[2], w[3]) for w in self.waiters}
        return self.waiters

    def rank(self):
        hidden, distance = min((w[0].rank(w[2]) for w in self.waiters), default=(True, 1 << 62))
        # Visible: quick previews before full decodes. Look-ahead: full decodes first (see the module docstring).
        return hidden, self.preview == hidden, distance


def child_tier(tier):
    """Return the tier used for a container's preview children when the grid wants ``tier``.

    :param int tier: target tier
    :return: the child tier
    :rtype: int
    """
    return TIERS[max(0, TIERS.index(tier) - 1)]


class Scheduler:
    """Feeds sessions from the tile store and the worker pool.

    :param root: canonical root
    :param tiles: :class:`biggallery.tiles.TileStore`
    :param pool: :class:`biggallery.pool.WorkerPool`
    :param executors: :class:`biggallery.executors.Executors`
    :param int pool_size: number of workers (bounds queued and in-flight jobs)
    :param previews: :class:`biggallery.previews.PreviewService` (container tiles)
    """

    def __init__(self, root, tiles, pool, executors, pool_size, previews):
        self._root = root
        self._tiles = tiles
        self._pool = pool
        self._ex = executors
        self._pool_size = pool_size
        self._preview_service = previews
        self.sessions = []
        self._jobs = {}
        self._queue = []
        self._previews = []
        self._previews_running = 0
        self._inflight = 0
        self._wake = asyncio.Event()
        self._task = None
        self.lookups = 0
        self.hits = 0
        self.dispatched = 0
        self.wasted_results = 0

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
                'queued_previews': len(self._previews), 'running_previews': self._previews_running,
                'lookups': self.lookups, 'hits': self.hits, 'dispatched': self.dispatched,
                'wasted_results': self.wasted_results}

    async def _run(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                await self._pull()
                self._dispatch_previews()
                self._dispatch()
            except Exception:  # noqa: BLE001 - keep scheduling; the next wake retries
                log.exception('scheduler step failed')

    def _queue_full(self):
        # Look-ahead preview jobs wait beside their full decodes and mostly never run, so they do not count.
        jobs = sum(1 for job in self._queue if not job.preview)
        return jobs + len(self._previews) >= 4 * self._pool_size

    async def _pull(self):
        progress = True
        while progress:
            progress = False
            for session in list(self.sessions):
                # A new want always gets one batch looked up, so the newly visible screen is queued (and
                # ranked first) even while older look-ahead work still fills the queue.
                if not session.has_room() or (self._queue_full() and not session.fresh):
                    continue
                want = session.want
                indices = session.next_misses(_LOOKUP_BATCH)
                if indices:
                    progress = True
                    await self._lookup(session, want, indices)

    async def _lookup(self, session, want, indices):
        listing, stream = want.listing, want.stream
        for index in indices:
            if not listing.is_image(index):
                self._previews.append((session, stream, index, listing.child_location(index), listing.dev))
        indices = [i for i in indices if listing.is_image(i)]
        if not indices:
            return
        tier = stream[2]
        sources = [listing.source(self._root, i) for i in indices]
        names = [vfs.source_key(src) for src in sources]
        keys = [(name, tier) for name in names]
        previews = tier > EXIF_MAX_TIER
        lookup_keys = keys + [(name, EXIF_MAX_TIER) for name in names] if previews else keys
        records = await self._ex.run_cpu(self._tiles.lookup, lookup_keys)
        self.lookups += len(keys)
        cached_previews = records[len(keys):] if previews else [None] * len(keys)
        for index, src, key, record, preview in zip(indices, sources, keys, records, cached_previews):
            if record is not None:
                self.hits += 1
                session.offer(stream, index, record)
                session.note_served(stream, index, src, record.validator, check=True)
                continue
            if self._tiles.recently_failed(key[0]):
                session.release(stream, index)
                continue
            if preview is not None:
                session.offer(stream, index, preview, tier=EXIF_MAX_TIER)
            elif previews and vfs.is_jpeg(vfs.source_name(src)):
                self._job((key[0], 'preview'), src, EXIF_MAX_TIER, True).add_waiter(session, stream, index)
            self._job(key, src, tier, False).add_waiter(session, stream, index)

    def _job(self, key, source, tier, preview):
        job = self._jobs.get(key)
        if job is None:
            job = self._jobs[key] = _Job(key, source, tier, preview)
            self._queue.append(job)
        return job

    # --- container previews ---------------------------------------------------------------------------

    def _dispatch_previews(self):
        if self._previews_running >= PREVIEW_SCANS or not self._previews:
            return
        live = []
        for item in self._previews:
            if item[0].wants(item[1], item[2]):
                live.append(item)
            else:
                item[0].release(item[1], item[2])
        live.sort(key=lambda p: p[0].rank(p[2]))
        room = PREVIEW_SCANS - self._previews_running
        start, self._previews = live[:room], live[room:]
        for item in start:
            self._previews_running += 1
            asyncio.ensure_future(self._preview(*item))

    async def _preview(self, session, stream, index, loc, dev):
        try:
            # Giving up the wait does not stop the lookup: it goes on while the tile is still wanted.
            sources = await asyncio.wait_for(
                self._preview_service.sources(loc, dev, lambda: session.wants(stream, index)), IO_STUCK_AFTER_S)
        except (asyncio.TimeoutError, DeviceDown):
            sources = None
        except (OSError, vfs.SourceError):
            sources = []
        except Exception:  # noqa: BLE001 - a failed preview must not stall the loop; it shows an empty folder
            log.exception(f'preview of {loc} failed')
            sources = []
        try:
            if sources is None or not session.wants(stream, index):
                session.release(stream, index)
                return
            await self._gather_children(session, stream, index, sources)
        except Exception:  # noqa: BLE001 - release so a later want asks again
            log.exception(f'preview of {loc} failed')
            session.release(stream, index)
        finally:
            self._previews_running -= 1
            self.wake()

    async def _gather_children(self, session, stream, index, sources):
        tier = child_tier(stream[2])
        keys = [(vfs.source_key(src), tier) for src in sources]
        records = await self._ex.run_cpu(self._tiles.lookup, keys) if keys else []
        container = _Container(session, stream, index, len(sources))
        if not sources:
            container.child_done()
            return
        for sub, (src, key, record) in enumerate(zip(sources, keys, records), start=1):
            if record is not None:
                session.offer(stream, index, record, tier=tier, sub=sub)
                container.child_done()
            elif self._tiles.recently_failed(key[0]):
                container.child_done(transient=True)
            else:
                self._job(key, src, tier, False).add_waiter(session, stream, index, sub, container)

    # --- jobs -----------------------------------------------------------------------------------------

    def _dispatch(self):
        if self._inflight >= self._pool_size or not self._queue:
            return
        ranked = []
        for job in self._queue:
            if job.live_waiters():
                ranked.append((job.rank(), job))
            else:
                self._forget(job)
        # Stable: equal ranks keep queue (creation) order, e.g. a container tile's children in their tile order.
        ranked.sort(key=lambda entry: entry[0])
        waiting = []
        for _, job in ranked:
            if not job.waiters:
                continue  # a preview dropped earlier in this pass, when its full job went out
            if self._inflight >= self._pool_size:
                waiting.append(job)
                continue
            try:
                release = self._ex.try_acquire(job.source.dev)
            except DeviceDown as exc:
                self._forget(job)
                self._deliver(job, JobError(ERR_IO, str(exc)), healthy=False)
                continue
            if release is None:
                waiting.append(job)
                continue
            self._forget(job)
            if not job.preview:
                self._drop_preview(job)
            self._inflight += 1
            self.dispatched += 1
            asyncio.ensure_future(self._execute(job, release))
        self._queue = waiting

    def _forget(self, job):
        # A dropped preview stays in the queue until the next pass, and by then a new preview job for the same file
        # (another session's lookup) may own the key.
        if self._jobs.get(job.key) is job:
            del self._jobs[job.key]

    def _drop_preview(self, full):
        # ``full`` has started, so its preview would only make the disk read the file again. Waiters of other
        # sessions or streams (another tier) keep the preview.
        preview = self._jobs.get((full.key[0], 'preview'))
        if preview is None:
            return
        started = {(id(w[0]), w[1], w[2]) for w in full.waiters}
        preview.waiters = [w for w in preview.waiters if (id(w[0]), w[1], w[2]) not in started]
        preview.seen = {(id(w[0]), w[1], w[2], w[3]) for w in preview.waiters}
        if not preview.waiters:
            self._forget(preview)

    async def _execute(self, job, release):
        try:
            result = await self._pool.run(ThumbJob(job.source, job.tier, job.preview))
        except Exception as exc:  # noqa: BLE001 - every job must end in delivery and a wake
            log.exception(f'job for {job.key[0]} failed')
            result = JobError(ERR_CRASH, str(exc))
        finally:
            release()
            self._inflight -= 1
        try:
            self._deliver(job, result, healthy=not self._ex.is_down(job.source.dev))
        finally:
            self.wake()

    def _deliver(self, job, result, healthy):
        if job.preview:
            self._deliver_preview(job, result)
            return
        if isinstance(result, ThumbResult):
            self._tiles.put(job.key[0], result.validator, result.tiles, result.origin)
            tile = next(t for t in result.tiles if t.tier == job.tier)
            record = Record(tile.width, tile.height, FMT_RAW, tile.rgba)
            for session, stream, index, sub, container in job.waiters:
                offered = session.offer(stream, index, record, tier=job.tier, sub=sub)
                if container is not None:
                    container.child_done()
                elif offered:
                    session.note_served(stream, index, job.source, result.validator, check=False)
                else:
                    self.wasted_results += 1
                    session.release(stream, index)
            return
        if not result.transient:
            log.info(f'cannot thumbnail {job.key[0]}: {result.message}')
        deterministic = self._tiles.put_error(job.key[0], result.validator, result.transient, healthy,
                                              result.message)
        for session, stream, index, sub, container in job.waiters:
            if deterministic:
                session.offer(stream, index, ERROR_RECORD, tier=job.tier, sub=sub)
            if container is not None:
                container.child_done(transient=not deterministic)
            elif not deterministic:
                session.release(stream, index)

    def _deliver_preview(self, job, result):
        # A preview only fills in while the full job (which owns the index's queued state) is still pending;
        # failures and files without a preview are simply left to it.
        if not isinstance(result, ThumbResult) or not result.tiles:
            return
        self._tiles.put(job.key[0], result.validator, result.tiles, result.origin)
        tile = next(t for t in result.tiles if t.tier == EXIF_MAX_TIER)
        record = Record(tile.width, tile.height, FMT_RAW, tile.rgba)
        for session, stream, index, _, _ in job.waiters:
            session.offer(stream, index, record, tier=EXIF_MAX_TIER)
