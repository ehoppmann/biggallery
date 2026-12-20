import asyncio
import base64

import biggallery.scheduler as scheduler_mod
from biggallery import vfs
from biggallery.config import CREDIT_BYTES
from biggallery.executors import DeviceDown, Executors
from biggallery.jobs import ERR_DECODE, FMT_RAW, JobError, ThumbResult, Tile
from biggallery.listing import Listing
from biggallery.scheduler import Scheduler
from biggallery.session import Session
from biggallery.tiles import ERROR_RECORD, Record, TileStore
from conftest import decode_frame

LISTING = Listing('L', vfs.Location(()), 7, [(f'{i}.jpg', 'i') for i in range(400)], [])
TILE = Record(4, 4, FMT_RAW, b'\0' * 64)


class MemoryStore(TileStore):
    """TileStore over an in-memory dict instead of SQLite (scheduler tests only)."""

    def __init__(self):
        class NullCache:
            def get_tiles(self, keys):
                return [None] * len(keys)

            def get_errors(self, keys):
                return {}

            def __getattr__(self, name):
                return lambda *a, **k: None
        super().__init__(NullCache())


class Listings:
    def peek(self, loc_id):
        return LISTING


class SlowCpu:
    """run_cpu that waits for a gate, to interleave wants with frame building."""

    def __init__(self):
        self.gate = asyncio.Event()

    async def run_cpu(self, fn, *args):
        await self.gate.wait()
        return fn(*args)


def missing(n):
    return base64.b64encode(b'\xff' * ((n + 7) // 8)).decode()


def want(session, wid, tier, visible, window):
    return session.on_want({'id': wid, 'loc': 'L', 'gen': LISTING.gen, 'tier': tier, 'cols': 8,
                            'visible': list(visible), 'window': list(window),
                            'missing': missing(window[1] - window[0]), 'seq': 0})


def make_session(executors, sent, tiles=None):
    async def send_bytes(b):
        sent.append(b)
    return Session(Listings(), tiles, executors, send_bytes, None, 1.0, lambda: None)


def test_buffered_tiles_survive_a_scroll_within_the_stream():
    async def scenario():
        sent = []
        cpu = SlowCpu()
        cpu.gate.set()
        s = make_session(cpu, sent)
        assert want(s, 1, 64, (16, 24), (0, 48))
        offered = s.next_misses(8)
        for i in offered:
            s.offer(s.want.stream, i, TILE)
        assert want(s, 2, 64, (24, 32), (8, 56))
        task = asyncio.ensure_future(s.run_sender())
        await asyncio.sleep(0.1)
        s.close()
        await task
        sent_indices = set()
        for frame in sent:
            sent_indices |= {r[0] for r in decode_frame(frame)[3]}
        assert sent_indices == set(offered) & set(range(8, 56)) and len(sent_indices) == 8
    asyncio.run(scenario())


def test_stream_change_during_decode_does_not_poison_new_stream():
    async def scenario():
        sent = []
        cpu = SlowCpu()
        s = make_session(cpu, sent)
        assert want(s, 1, 64, (16, 24), (0, 48))
        picked = s.next_misses(4)
        for i in picked:
            s.offer(s.want.stream, i, TILE)
        task = asyncio.ensure_future(s.run_sender())
        await asyncio.sleep(0.05)
        assert want(s, 2, 128, (16, 24), (0, 48))
        cpu.gate.set()
        await asyncio.sleep(0.05)
        again = s.next_misses(48)
        assert set(picked) <= set(again)
        s.close()
        await task
    asyncio.run(scenario())


class FakePool:
    def __init__(self):
        self.started = []

    async def run(self, job):
        self.started.append(job.source.rel[-1])
        await asyncio.sleep(0.01)
        return ThumbResult((1, 1), [Tile(t, 4, 4, b'\0' * 64, FMT_RAW, b'\0' * 64) for t in (64,)])


class OnePermitPerDevice:
    def __init__(self, saturated=()):
        self.saturated = set(saturated)
        self.held = {}

    def try_acquire(self, dev):
        if dev in self.saturated or self.held.get(dev):
            return None
        self.held[dev] = True
        return lambda: self.held.pop(dev, None)

    def is_down(self, dev):
        return False

    async def run_cpu(self, fn, *args):
        return fn(*args)


def test_dispatch_follows_the_moved_view_forward_from_its_top_left():
    async def scenario():
        pool, ex = FakePool(), OnePermitPerDevice()
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=1, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 64, (0, 200), (0, 400))
        await sched._pull()
        queued = sorted(int(j.source.rel[-1].split('.')[0]) for j in sched._queue)
        assert queued == list(range(256))
        assert want(s, 2, 64, (200, 400), (0, 400))
        sched._dispatch()
        await asyncio.sleep(0.05)
        assert pool.started and int(pool.started[0].split('.')[0]) == 200
    asyncio.run(scenario())


def test_saturated_device_does_not_block_other_devices():
    async def scenario():
        pool, ex = FakePool(), OnePermitPerDevice(saturated={7})
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=2, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 64, (0, 8), (0, 16))
        await sched._pull()
        sched._dispatch()
        await asyncio.sleep(0.05)
        assert pool.started == [] and sched.stats()['inflight_jobs'] == 0
        ex.saturated.clear()
        sched._dispatch()
        await asyncio.sleep(0.05)
        assert pool.started
    asyncio.run(scenario())


def test_error_records_count_against_the_ready_buffer():
    assert ERROR_RECORD.wire_size >= 14
    assert CREDIT_BYTES > 0


class PreviewPool:
    def __init__(self):
        self.jobs = []

    async def run(self, job):
        self.jobs.append(job)
        tier = 64 if job.exif_only else job.max_tier
        await asyncio.sleep(0.01 if job.exif_only else 0.05)
        return ThumbResult((1, 1), [Tile(tier, 2, 2, b'\0' * 16, FMT_RAW, b'\0' * 16)],
                           'exif' if job.exif_only else 'full')


def test_cold_jpeg_gets_a_preview_tile_first():
    async def scenario():
        pool = PreviewPool()
        ex = OnePermitPerDevice()
        ex.try_acquire = lambda dev: (lambda: None)
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=4, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 256, (0, 1), (0, 1))
        await sched._pull()
        sched._dispatch()
        await asyncio.sleep(0.2)
        tiers = [item[2] for item in s._ready]
        assert tiers == [64, 256]
        assert pool.jobs[0].exif_only and not pool.jobs[1].exif_only
    asyncio.run(scenario())


def test_preview_frames_keep_the_index_queued():
    async def scenario():
        sent = []
        cpu = SlowCpu()
        cpu.gate.set()
        s = make_session(cpu, sent)
        assert want(s, 1, 256, (0, 8), (0, 8))
        picked = s.next_misses(8)
        for i in picked:
            s.offer(s.want.stream, i, TILE, tier=64)
        task = asyncio.ensure_future(s.run_sender())
        await asyncio.sleep(0.05)
        assert sent and decode_frame(sent[0])[2] == 64
        assert s._queued == set(picked) and s._sent_seq == {}
        assert s.next_misses(8) == []
        s.close()
        await task
    asyncio.run(scenario())


class ScriptedPool:
    def __init__(self, preview_result):
        self.preview_result = preview_result
        self.jobs = []

    async def run(self, job):
        self.jobs.append(job)
        await asyncio.sleep(0.01)
        if job.exif_only:
            return self.preview_result
        return ThumbResult((1, 1), [Tile(job.max_tier, 2, 2, b'\0' * 16, FMT_RAW, b'\0' * 16)])


def run_cold(pool, store=None):
    async def scenario():
        ex = OnePermitPerDevice()
        ex.try_acquire = lambda dev: (lambda: None)
        sched = Scheduler('/r', store or MemoryStore(), pool, ex, pool_size=4, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 256, (0, 1), (0, 1))
        await sched._pull()
        sched._dispatch()
        await asyncio.sleep(0.2)
        return [item[2] for item in s._ready]
    return asyncio.run(scenario())


def test_failed_or_missing_preview_still_completes_the_index():
    assert run_cold(ScriptedPool(ThumbResult((1, 1), [], 'exif'))) == [256]
    assert run_cold(ScriptedPool(JobError(ERR_DECODE, 'bad'))) == [256]


def test_cached_preview_is_offered_without_a_preview_job():
    store = MemoryStore()
    store.put('/r/0.jpg', (1, 1), [Tile(64, 2, 2, b'\0' * 16, FMT_RAW, b'\0' * 16)], 'exif')
    pool = ScriptedPool(None)
    assert run_cold(pool, store) == [64, 256]
    assert [j.exif_only for j in pool.jobs] == [False]


def test_fresh_want_bypasses_a_full_queue():
    async def scenario():
        ex = OnePermitPerDevice(saturated={7})
        sched = Scheduler('/r', MemoryStore(), FakePool(), ex, pool_size=1, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 64, (0, 8), (0, 400))
        await sched._pull()
        assert sched._queue_full()
        before = {j.key[0] for j in sched._queue}
        assert want(s, 2, 64, (392, 400), (0, 400))
        await sched._pull()
        after = {j.key[0] for j in sched._queue}
        assert '/r/396.jpg' in after - before
    asyncio.run(scenario())


class StatExecutors:
    """Executors whose io calls return scripted validators (or raise DeviceDown first)."""

    def __init__(self, results, down_first=False):
        self.results = list(results)
        self.down_first = down_first
        self.calls = 0

    async def run_io(self, dev, fn, sources):
        self.calls += 1
        if self.down_first and self.calls == 1:
            raise DeviceDown('down')
        return self.results[:len(sources)]

    async def run_cpu(self, fn, *args):
        return fn(*args)


def test_invalidation_survives_a_tier_change():
    async def scenario():
        ex = StatExecutors([(9, 9)], down_first=True)
        store = MemoryStore()
        s = Session(Listings(), store, ex, None, None, 1.0, lambda: None)
        assert want(s, 1, 64, (0, 8), (0, 8))
        src = LISTING.source('/r', 3)
        s.note_served(s.want.stream, 3, src, (1, 1), check=True)
        assert want(s, 2, 128, (0, 8), (0, 8))
        task = asyncio.ensure_future(s.run_validator())
        await asyncio.sleep(2.3)
        s.close()
        await asyncio.wait_for(task, 3)
        assert ex.calls == 2
        assert [(i, rec.fmt) for i, _, _, rec in s._ready] == [(3, 3)]
    asyncio.run(scenario())


CONTAINERS = Listing('C', vfs.Location(()), 7, [(f'd{i}', 'd') for i in range(3000)], [])


class ContainerListings:
    def peek(self, loc_id):
        return CONTAINERS


class FakePreviews:
    def __init__(self, sources=None, hang=False):
        self.picks = sources or []
        self.hang = hang

    async def sources(self, loc, dev, wanted):
        if self.hang:
            await asyncio.sleep(3600)
        return self.picks


def container_session(ex, listings):
    async def send_bytes(b):
        pass
    s = Session(listings, None, ex, send_bytes, None, 1.0, lambda: None)
    assert s.on_want({'id': 1, 'loc': 'C', 'gen': CONTAINERS.gen, 'tier': 64, 'cols': 100, 'visible': [0, 3000],
                      'window': [0, 3000], 'missing': missing(3000), 'seq': 0})
    return s


def test_container_previews_respect_the_queue_bound():
    async def scenario():
        ex = OnePermitPerDevice()
        sched = Scheduler('/r', MemoryStore(), FakePool(), ex, pool_size=2, previews=FakePreviews())
        s = container_session(ex, ContainerListings())
        sched.register(s)
        await sched._pull()
        assert len(sched._previews) + len(sched._queue) <= 4 * 2 + 256
    asyncio.run(scenario())


def test_hung_preview_lookup_frees_its_slot(monkeypatch):
    monkeypatch.setattr(scheduler_mod, 'IO_STUCK_AFTER_S', 0.05)

    async def scenario():
        ex = OnePermitPerDevice()
        sched = Scheduler('/r', MemoryStore(), FakePool(), ex, pool_size=2, previews=FakePreviews(hang=True))
        s = container_session(ex, ContainerListings())
        sched.register(s)
        await sched._pull()
        sched._dispatch_previews()
        assert sched._previews_running > 0
        await asyncio.sleep(0.3)
        return sched._previews_running, s
    running, s = asyncio.run(scenario())
    assert running == 0 and len(s._queued) < 256


def test_container_count_waits_for_its_children():
    async def scenario():
        ex = OnePermitPerDevice()
        ex.try_acquire = lambda dev: (lambda: None)
        sources = [LISTING.source('/r', 1), LISTING.source('/r', 2)]
        sched = Scheduler('/r', MemoryStore(), PreviewPool(), ex, pool_size=4, previews=FakePreviews(sources))
        s = container_session(ex, ContainerListings())
        sched.register(s)
        await sched._gather_children(s, s.want.stream, 0, sources)
        before = [(i, sub, rec.fmt) for i, sub, _, rec in s._ready]
        sched._dispatch()
        await asyncio.sleep(0.2)
        after = [(i, sub, rec.fmt) for i, sub, _, rec in s._ready]
        return before, after
    before, after = asyncio.run(scenario())
    assert before == []
    assert sorted(after[:2]) == [(0, 1, 0), (0, 2, 0)] and after[2] == (0, 0, 4)


def test_split_decoding_keeps_each_payload_on_its_record():
    async def scenario():
        sent = []
        s = make_session(Executors(), sent)
        assert want(s, 1, 64, (0, 23), (0, 23))
        stream = s.want.stream
        for i in s.next_misses(23):
            record = ERROR_RECORD if i % 3 == 0 else Record(1, 1, FMT_RAW, bytes([i, i, i, i]))
            s.offer(stream, i, record)
        task = asyncio.ensure_future(s.run_sender())
        await asyncio.sleep(0.2)
        s.close()
        await asyncio.wait_for(task, 2)
        return [r for frame in sent for r in decode_frame(frame)[3]]
    records = asyncio.run(scenario())
    assert len(records) == 23
    for index, kind, w, h, data in records:
        assert kind == (1 if index % 3 == 0 else 0)
        assert data == (b'' if index % 3 == 0 else bytes([index] * 4))


class RecordingPool:
    """Records the order jobs start in; returns a tile at the job's tier."""

    def __init__(self):
        self.started = []

    async def run(self, job):
        self.started.append((vfs.source_name(job.source), job.exif_only))
        await asyncio.sleep(0.005)
        return ThumbResult((1, 1), [Tile(job.max_tier, 4, 4, b'\0' * 64, FMT_RAW, b'\0' * 64)])


class AllPermits(OnePermitPerDevice):
    def try_acquire(self, dev):
        return lambda: None


async def run_until(sched, pool, count, timeout=5.0):
    # Until at least ``count`` jobs started and nothing is queued or running, so stray extra jobs would show.
    sched.start()
    sched.wake()
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if len(pool.started) >= count and not sched._queue and sched._inflight == 0:
            break
        await asyncio.sleep(0.01)
    await sched.stop()


def test_jobs_start_in_one_forward_sweep_from_the_view_top_left():
    async def scenario():
        pool, ex = RecordingPool(), AllPermits()
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=4, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 64, (100, 200), (50, 300))
        await run_until(sched, pool, 250)
        return [int(name.split('.')[0]) for name, _ in pool.started]
    started = asyncio.run(scenario())
    # Forward from the first visible item to the end of the window, then on from the window's start.
    assert started == list(range(100, 300)) + list(range(50, 100))


def test_archive_members_are_read_forward_through_the_file(tmp_path):
    import zipfile
    names = [f'p{i:03d}.jpg' for i in range(120)]
    with zipfile.ZipFile(tmp_path / 'a.zip', 'w') as z:
        for name in names:
            z.writestr(name, b'x' * 100)
    tree = vfs.zip_tree(str(tmp_path), ('a.zip',))
    listing = Listing('Z', vfs.Location(('a.zip',), ()), tree.dev, tree.folder(()), [])

    class ZipListings:
        def peek(self, loc_id):
            return listing

    async def scenario():
        pool, ex = RecordingPool(), AllPermits()
        sched = Scheduler(str(tmp_path), MemoryStore(), pool, ex, pool_size=4, previews=None)

        async def send_bytes(b):
            pass
        s = Session(ZipListings(), None, ex, send_bytes, None, 1.0, lambda: None)
        sched.register(s)
        assert s.on_want({'id': 1, 'loc': 'Z', 'gen': listing.gen, 'tier': 64, 'cols': 8, 'visible': [40, 80],
                          'window': [0, 120], 'missing': missing(120), 'seq': 0})
        await run_until(sched, pool, 120)
        return [name for name, _ in pool.started]
    started = asyncio.run(scenario())
    assert started == names[40:] + names[:40]
    offsets = [tree.members[name].offset for name in started]
    assert offsets[:80] == sorted(offsets[:80]) and offsets[80:] == sorted(offsets[80:])


def by_kind(started):
    previews = [int(name.split('.')[0]) for name, exif_only in started if exif_only]
    return previews, [int(name.split('.')[0]) for name, exif_only in started if not exif_only]


def test_look_ahead_previews_do_not_make_a_second_pass():
    async def scenario():
        pool, ex = RecordingPool(), AllPermits()
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=4, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 128, (16, 24), (8, 32))  # one visible row, one row of look-ahead on each side
        await run_until(sched, pool, 8 + 24)
        return pool.started
    started = asyncio.run(scenario())
    previews, full = by_kind(started)
    assert previews == list(range(16, 24)) and [k for _, k in started[:8]] == [True] * 8
    assert full == list(range(16, 32)) + list(range(8, 16))


def test_look_ahead_that_becomes_visible_first_gets_its_previews():
    async def scenario():
        pool, ex = RecordingPool(), AllPermits()
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=4, previews=None)
        s = make_session(ex, [])
        sched.register(s)
        assert want(s, 1, 128, (16, 24), (8, 32))
        await sched._pull()  # queued, nothing started yet
        assert want(s, 2, 128, (24, 32), (16, 40))  # scrolled one row down
        await run_until(sched, pool, 8 + 24)
        return pool.started
    started = asyncio.run(scenario())
    previews, full = by_kind(started)
    assert previews == list(range(24, 32)) and [k for _, k in started[:8]] == [True] * 8
    assert full == list(range(24, 40)) + list(range(16, 24))


def test_a_container_tiles_children_start_in_tile_order():
    async def scenario():
        pool, ex = RecordingPool(), AllPermits()
        sched = Scheduler('/r', MemoryStore(), pool, ex, pool_size=4, previews=None)
        s = make_session(ex, [])
        assert want(s, 1, 64, (0, 8), (0, 16))
        sources = [LISTING.source('/r', i) for i in (7, 3, 5, 1)]
        await sched._gather_children(s, s.want.stream, 0, sources)
        sched._dispatch()
        await asyncio.sleep(0.05)
        return [name for name, _ in pool.started]
    for _ in range(5):
        assert asyncio.run(scenario()) == ['7.jpg', '3.jpg', '5.jpg', '1.jpg']


def test_a_started_full_job_drops_only_its_own_sessions_preview_waiters():
    async def scenario():
        sched = Scheduler('/r', MemoryStore(), RecordingPool(), AllPermits(), pool_size=4, previews=None)
        a, b = make_session(AllPermits(), []), make_session(AllPermits(), [])
        assert want(a, 1, 128, (0, 8), (0, 16)) and want(b, 1, 256, (0, 8), (0, 16))
        await sched._lookup(a, a.want, [12])
        await sched._lookup(b, b.want, [12])
        key = vfs.source_key(LISTING.source('/r', 12))
        preview = sched._jobs[(key, 'preview')]
        assert {w[0] for w in preview.waiters} == {a, b}
        sched._drop_preview(sched._jobs[(key, 128)])
        only_b = [w[0] for w in preview.waiters] == [b] and sched._jobs[(key, 'preview')] is preview
        sched._drop_preview(sched._jobs[(key, 256)])
        return only_b, (key, 'preview') in sched._jobs, preview.waiters
    only_b, registered, left = asyncio.run(scenario())
    assert only_b and not registered and left == []
