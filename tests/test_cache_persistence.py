import asyncio
import json
import os
import shutil
import sqlite3
import threading
import time
import unicodedata

import pyvips

import biggallery.cache as cache_mod
from biggallery import vfs
from biggallery.cache import Cache
from biggallery.executors import Executors
from biggallery.jobs import FMT_RAW, Tile
from biggallery.listing import Listing, ListingService
from biggallery.tiles import TileStore
from conftest import ORIGIN, TEST_PORT, decode_frame

WS_URL = f'ws://127.0.0.1:{TEST_PORT}/ws'


def test_a_new_cache_directory_is_private_to_the_user(tmp_path):
    Cache(str(tmp_path / 'cache' / 'c.sqlite'), 1 << 30).close()
    assert (tmp_path / 'cache').stat().st_mode & 0o777 == 0o700


def test_eviction_keeps_the_database_under_its_cap(tmp_path):
    cap = 4 * 1024 * 1024
    cache = Cache(str(tmp_path / 'c.sqlite'), cap, evict_every=0)
    store = TileStore(cache, recent_bytes=0)
    blob = os.urandom(64 * 1024)
    for wave, count in (('old', 100), ('new', 20)):
        for i in range(count):
            store.put(f'/{wave}/{i}.jpg', (1, i), [Tile(256, 128, 128, blob, FMT_RAW, blob)])
        assert cache.flush()
        time.sleep(1.1)
    assert cache.flush()
    assert cache.evictions >= 1 and cache.size() <= cap
    cache.close()
    assert os.path.getsize(tmp_path / 'c.sqlite') <= 1.2 * cap
    again = TileStore(Cache(str(tmp_path / 'c.sqlite'), cap), recent_bytes=0)
    assert all(again.lookup([(f'/new/{i}.jpg', 256) for i in range(20)]))
    assert again.lookup([('/old/0.jpg', 256)])[0] is None


def test_eviction_removes_the_least_recently_used_first(tmp_path):
    cap = 4 * 1024 * 1024
    path = str(tmp_path / 'c.sqlite')
    cache = Cache(path, cap, evict_every=0)
    store = TileStore(cache, recent_bytes=0)

    def put(name, size):
        blob = os.urandom(size)
        store.put(name, (1, 1), [Tile(256, 128, 128, blob, FMT_RAW, blob)])
    put('/b.jpg', 1600 * 1024)
    put('/a.jpg', 400 * 1024)
    assert cache.flush()
    now = int(time.time())
    conn = sqlite3.connect(path)
    with conn:
        conn.execute('UPDATE access SET atime = ? WHERE key = ?', (now - 2 * 3600, b'/b.jpg'))
        conn.execute('UPDATE access SET atime = ? WHERE key = ?', (now - 3 * 3600, b'/a.jpg'))
    conn.close()
    # a is the oldest until this lookup records it as used now; without that, a would be evicted too.
    assert store.lookup([('/a.jpg', 256)])[0] is not None
    assert cache.flush()
    put('/c.jpg', 2200 * 1024)
    # The writer runs eviction after acknowledging a flush, so the second flush waits for it.
    assert cache.flush() and cache.flush()
    assert cache.evictions >= 1
    assert [row is not None for row in cache.get_tiles([('/a.jpg', 256), ('/b.jpg', 256), ('/c.jpg', 256)])] == [
        True, False, True]
    cache.close()


def test_two_instances_share_one_cache(tmp_path):
    path = str(tmp_path / 'shared.sqlite')
    a, b = Cache(path, 1 << 30), Cache(path, 1 << 30)

    def write(cache, prefix):
        for i in range(300):
            cache.put_tiles(f'{prefix}{i}', (1, 1), [(64, 2, 2, FMT_RAW, b'x' * 16)], 'full')
    threads = [threading.Thread(target=write, args=(c, p)) for c, p in ((a, 'a'), (b, 'b'))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    a.flush()
    b.flush()
    assert all(a.get_tiles([('b299', 64), ('a0', 64)])) and all(b.get_tiles([('a299', 64), ('b0', 64)]))
    a.close()
    b.close()


def test_listings_persist_across_restarts(tmp_path):
    root = tmp_path / 'photos'
    root.mkdir()
    nfd = unicodedata.normalize('NFD', 'café.jpg')
    for name in ('b10.jpg', 'b2.jpg', nfd):
        (root / name).write_bytes(b'x')
    (root / 'sub').mkdir()
    canon = vfs.canonical_root(str(root))
    cache = Cache(str(tmp_path / 'c.sqlite'), 1 << 30)

    async def load():
        svc = ListingService(canon, Executors(), 1, lambda *a: None, cache=cache)
        return await svc.get(svc.root_id)
    before = asyncio.run(load())
    cache.flush()
    scans = []
    real = vfs.scan_dir
    vfs.scan_dir = lambda *a, **k: scans.append(a) or real(*a, **k)
    try:
        after = asyncio.run(load())
    finally:
        vfs.scan_dir = real
    assert scans == []
    assert after.gen == before.gen and after.names == before.names == ['sub', 'b2.jpg', 'b10.jpg', nfd]
    assert json.loads(after.body)['crumbs'][0][1] == after.loc_id
    cache.close()


def test_listing_payload_round_trips_undecodable_names(tmp_path):
    odd = 'odd\udcff.jpg'
    listing = Listing('id', vfs.Location(()), 5, [(odd, 'i'), ('a.jpg', 'i')], [])
    cache = Cache(str(tmp_path / 'c.sqlite'), 1 << 30)
    cache.put_listing('id', listing.payload())
    cache.flush()
    payload = cache.get_listing('id')
    again = Listing('id', vfs.Location(()), payload['dev'], payload['entries'], [], presorted=True)
    assert again.names == listing.names and again.gen == listing.gen and odd in again.names
    cache.close()


def test_scan_reports_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(vfs, 'SCAN_PROGRESS_EVERY', 2)
    for i in range(7):
        (tmp_path / f'{i}.jpg').write_bytes(b'x')
    seen = []
    vfs.scan_dir(vfs.canonical_root(str(tmp_path)), (), seen.append)
    assert seen == [2, 4, 6]


def test_changed_file_is_invalidated_and_regenerated(tmp_path, client_for):
    root = tmp_path / 'live'
    root.mkdir()
    for i in range(3):
        (pyvips.Image.black(120, 80, bands=3) + 40 * i).cast('uchar').jpegsave(str(root / f'p{i}.jpg'))
    client = client_for(root)
    listing = client.get('/api/list').json()
    want = {'t': 'want', 'loc': listing['loc'], 'gen': listing['gen'], 'tier': 64, 'cols': 3, 'visible': [0, 3],
            'window': [0, 3], 'missing': 'Bw==', 'seq': 0}

    def collect(ws, until):
        got = []
        while not until(got):
            frame = ws.receive_bytes()
            got += decode_frame(frame)[3]
            ws.send_text(json.dumps({'t': 'ack', 'bytes': len(frame)}))
        return got
    with client.websocket_connect(WS_URL, headers=ORIGIN) as ws:
        ws.receive_text()
        ws.send_text(json.dumps({**want, 'id': 1}))
        first = collect(ws, lambda got: len(got) >= 3)
    (pyvips.Image.black(80, 120, bands=3) + 200).cast('uchar').jpegsave(str(root / 'p1.jpg'))
    with client.websocket_connect(WS_URL, headers=ORIGIN) as ws:
        ws.receive_text()
        ws.send_text(json.dumps({**want, 'id': 1}))
        got = collect(ws, lambda got: any(r[1] == 3 for r in got))
        assert [r[0] for r in got if r[1] == 3] == [1]
        ws.send_text(json.dumps({**want, 'id': 2, 'missing': 'Ag==', 'seq': 99}))
        fresh = collect(ws, lambda got: any(r[0] == 1 and r[1] == 0 for r in got))
    old = next(r for r in first if r[0] == 1)
    new = next(r for r in fresh if r[0] == 1 and r[1] == 0)
    assert (old[2], old[3]) == (64, 43) and (new[2], new[3]) == (43, 64)


def test_recheck_clears_cached_errors(tree, client_for):
    client = client_for(tree)
    listing = client.get('/api/list').json()
    c = client.app.state.components
    key = os.path.join(c.settings.root, 'corrupt.jpg')
    c.tiles.put_error(key, (1, 1), transient=False)
    c.cache.flush()
    assert c.cache.get_errors([key])
    assert client.post(f'/api/recheck?loc={listing["loc"]}&gen={listing["gen"]}').status_code == 204
    c.cache.flush()
    assert c.cache.get_errors([key]) == {}
    assert client.post(f'/api/recheck?loc={listing["loc"]}&gen=stale').status_code == 409


def test_writer_survives_errors_and_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_mod.time, 'sleep', lambda s: None)
    cache = Cache(str(tmp_path / 'c.sqlite'), 1 << 30)
    real = Cache._apply_one
    failures = []

    def flaky(self, conn, op, now, touched):
        if op[0] == 'tiles' and not failures:
            failures.append(op)
            raise UnicodeEncodeError('utf-8', 'x', 0, 1, 'simulated')
        return real(self, conn, op, now, touched)
    monkeypatch.setattr(Cache, '_apply_one', flaky)
    cache.put_tiles('/a.jpg', (1, 1), [(64, 2, 2, FMT_RAW, b'x' * 16)], 'full')
    assert cache.flush() and failures
    assert cache.get_tiles([('/a.jpg', 64)])[0] is not None
    cache.close()


def test_failed_batch_still_releases_tombstones(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_mod.time, 'sleep', lambda s: None)
    cache = Cache(str(tmp_path / 'c.sqlite'), 1 << 30)
    store = TileStore(cache)

    def broken(self, conn, op, now, touched):
        raise OSError('disk full')
    monkeypatch.setattr(Cache, '_apply_one', broken)
    store.invalidate(['/gone.jpg'])
    assert not cache.flush()
    assert not store._tombstones and cache.failed_batches >= 1
    cache.close()


def test_undecodable_names_round_trip_through_the_store(store, cache):
    odd = '/photos/caf\udce9.jpg'
    store.put(odd, (1, 1), [Tile(64, 2, 2, b'x' * 16, FMT_RAW, b'x' * 16)])
    store.put_error('/photos/bad\udcff.jpg', (1, 1), transient=False)
    assert cache.flush()
    store._recent.clear()
    tile, error = store.lookup([(odd, 64), ('/photos/bad\udcff.jpg', 64)])
    assert tile.width == 2 and error.fmt == 2
    store.clear_errors_under('/photos')
    assert cache.flush()
    assert store.lookup([('/photos/bad\udcff.jpg', 64)]) == [None]


def test_deleted_folder_is_reported_gone(tmp_path):
    root = tmp_path / 'r'
    (root / 'sub').mkdir(parents=True)
    canon = vfs.canonical_root(str(root))
    notes = []

    async def scenario():
        svc = ListingService(canon, Executors(), 1, lambda loc, msg: notes.append(msg))
        top = await svc.get(svc.root_id)
        child = svc.child(svc.root_id, top.gen, 0)
        await svc.get(child)
        shutil.rmtree(root / 'sub')
        await svc.get(child, recheck=True)
        await asyncio.sleep(0.2)
        return child, svc
    child, svc = asyncio.run(scenario())
    assert {'t': 'listing_gone', 'loc': child} in notes and svc.peek(child) is None
