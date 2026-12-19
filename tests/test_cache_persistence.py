import asyncio
import json
import os
import threading

from biggallery import vfs
from biggallery.cache import Cache
from biggallery.executors import Executors
from biggallery.jobs import FMT_RAW, Tile
from biggallery.listing import ListingService
from biggallery.tiles import TileStore
from conftest import ORIGIN, TEST_PORT, decode_frame

WS_URL = f'ws://127.0.0.1:{TEST_PORT}/ws'


def test_eviction_keeps_the_database_under_its_cap(tmp_path):
    cap = 4 * 1024 * 1024
    cache = Cache(str(tmp_path / 'c.sqlite'), cap, evict_every=0)
    store = TileStore(cache, recent_bytes=0)
    blob = os.urandom(64 * 1024)
    for i in range(200):
        store.put(f'/img/{i}.jpg', (1, i), [Tile(256, 128, 128, blob, FMT_RAW, blob)])
    cache.flush()
    cache.flush()
    assert cache.evictions >= 1 and cache.size() <= cap
    cache.close()
    with_wal = sum(os.path.getsize(tmp_path / n) for n in os.listdir(tmp_path) if n.startswith('c.sqlite'))
    assert os.path.getsize(tmp_path / 'c.sqlite') <= 2 * cap, with_wal
    newest = TileStore(Cache(str(tmp_path / 'c.sqlite'), cap), recent_bytes=0)
    assert newest.lookup([('/img/199.jpg', 256)])[0] is not None
    assert newest.lookup([('/img/0.jpg', 256)])[0] is None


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
    import unicodedata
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
    from biggallery.listing import Listing
    odd = 'odd\udcff.jpg'
    listing = Listing('id', vfs.Location(()), 5, [(odd, 'i'), ('a.jpg', 'i')], [])
    cache = Cache(str(tmp_path / 'c.sqlite'), 1 << 30)
    cache.put_listing('id', '/x', listing.gen, listing.payload())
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
    import pyvips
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
