import asyncio
import base64
import json
import os
import shutil

import pytest
from starlette.websockets import WebSocketDisconnect

from biggallery import protocol
from biggallery.config import CREDIT_BYTES
from conftest import ORIGIN, TEST_PORT, decode_frame

WS_URL = f'ws://127.0.0.1:{TEST_PORT}/ws'


def all_missing(n):
    return base64.b64encode(b'\xff' * ((n + 7) // 8)).decode()


def test_rejects_foreign_host_and_cross_site(tree, client_for):
    client = client_for(tree)
    assert client.get('/api/list', headers={'host': 'evil.example:8765'}).status_code == 421
    assert client.get('/api/list', headers={'sec-fetch-site': 'cross-site'}).status_code == 403
    assert client.get('/api/list', headers={'sec-fetch-site': 'same-site'}).status_code == 403
    assert client.get('/api/list', headers={'sec-fetch-site': 'same-origin'}).status_code == 200
    for origin in ('http://evil.example', 'http://127.0.0.1:9999'):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(WS_URL, headers={'origin': origin}) as ws:
                ws.receive_text()


@pytest.mark.parametrize('host, status', [
    ('localhost:8765', 200), ('192.168.1.5:20000', 200), ('192.168.1.5', 200),
    ('a.co:8765', 421), ('192.168.1.5.evil.example:8765', 421), ('0.0.0.0:8765', 421),
    ('127.0.0.1:1; x', 421), ('', 421),
])
def test_hosts_are_localhost_or_an_address(tree, client_for, host, status):
    resp = client_for(tree).get('/api/list', headers={'host': host})
    assert resp.status_code == status
    if status == 200:
        assert f"connect-src 'self' ws://{host};" in resp.headers['content-security-policy']


def test_security_headers_and_listing(tree, client_for):
    client = client_for(tree)
    resp = client.get('/api/list?loc=root')
    assert resp.status_code == 200
    assert resp.headers['x-content-type-options'] == 'nosniff'
    assert resp.headers['cross-origin-resource-policy'] == 'same-origin'
    assert "default-src 'self'" in resp.headers['content-security-policy']
    body = resp.json()
    names = [e[0] for e in body['entries']]
    assert names[:2] == ['albums', 'comic.cbz'] and 'top_10.jpg' in names and '.hidden' not in names
    assert client.get('/api/list?loc=root', headers={'if-none-match': resp.headers['etag']}).status_code == 304
    assert client.get('/api/list?loc=' + 'f' * 32).status_code == 404


def test_open_child_and_stale_gen(tree, client_for):
    client = client_for(tree)
    root = client.get('/api/list').json()
    child = client.get(f'/api/open?loc={root["loc"]}&gen={root["gen"]}&index=0').json()['loc']
    sub = client.get(f'/api/list?loc={child}').json()
    assert [c[0] for c in sub['crumbs']][-1] == 'albums'
    assert client.get(f'/api/open?loc={root["loc"]}&gen=stale&index=0').status_code == 409
    images = [i for i, e in enumerate(root['entries']) if e[1] == 'i']
    assert client.get(f'/api/open?loc={root["loc"]}&gen={root["gen"]}&index={images[0]}').status_code == 400


def test_websocket_streams_every_visible_image(tree, client_for):
    client = client_for(tree)
    listing = client.get('/api/list').json()
    n = len(listing['entries'])
    images = {i for i, e in enumerate(listing['entries']) if e[1] == 'i'}
    with client.websocket_connect(WS_URL, headers=ORIGIN) as ws:
        hello = json.loads(ws.receive_text())
        assert hello['t'] == 'hello' and hello['v'] == 1
        ws.send_text(json.dumps({'t': 'want', 'id': 1, 'loc': listing['loc'], 'gen': listing['gen'], 'tier': 64,
                                 'cols': 10, 'visible': [0, n], 'window': [0, n], 'missing': all_missing(n),
                                 'seq': 0}))
        got = {}
        while set(got) != images:
            frame = ws.receive_bytes()
            want_id, seq, tier, records = decode_frame(frame)
            assert want_id == 1 and tier in (64, 32)
            for index, kind, w, h, data in records:
                if index not in images:
                    continue
                got[index] = kind
                if kind == protocol.REC_PIXELS:
                    assert len(data) == w * h * 4 and max(w, h) <= 64
            ws.send_text(json.dumps({'t': 'ack', 'bytes': len(frame)}))
    corrupt = listing['entries'].index(['corrupt.jpg', 'i'])
    assert got[corrupt] == protocol.REC_ERROR
    assert sum(1 for k in got.values() if k == protocol.REC_PIXELS) == len(images) - 1


def test_session_respects_credits():
    from biggallery import vfs
    from biggallery.executors import Executors
    from biggallery.listing import Listing
    from biggallery.session import Session
    from biggallery.thumbs import FMT_RAW
    from biggallery.tiles import Record

    listing = Listing('L', vfs.Location(()), 1, [(f'{i}.jpg', 'i') for i in range(40)], [])

    class Listings:
        def peek(self, loc_id):
            return listing

    async def scenario():
        sent = []

        async def send_bytes(b):
            sent.append(b)
        session = Session(Listings(), None, Executors(), send_bytes, None, 1.0, lambda: None)
        assert session.on_want({'id': 1, 'loc': 'L', 'gen': listing.gen, 'tier': 512, 'cols': 4,
                                'visible': [0, 40], 'window': [0, 40], 'missing': all_missing(40), 'seq': 0})
        assert not session.on_want({'id': 2, 'loc': 'L', 'gen': 'nope', 'tier': 512, 'cols': 4,
                                    'visible': [0, 4], 'window': [0, 4], 'missing': '', 'seq': 0})
        stream = session.want.stream
        indices = session.next_misses(100)
        assert indices == list(range(40))
        tile = Record(512, 384, FMT_RAW, b'\0' * (512 * 384 * 4))
        for i in indices:
            session.offer(stream, i, tile)
        task = asyncio.ensure_future(session.run_sender())
        await asyncio.sleep(0.3)
        first = sum(len(b) for b in sent)
        assert CREDIT_BYTES <= first < CREDIT_BYTES + 2 * tile.wire_size
        await asyncio.sleep(0.3)
        assert sum(len(b) for b in sent) == first
        session.on_ack(first)
        await asyncio.sleep(0.3)
        assert sum(len(b) for b in sent) > first
        session.close()
        await asyncio.wait_for(task, 2)
    asyncio.run(scenario())


def test_websocket_handshake_never_negotiates_compression(tree, live_server):
    from websockets.sync.client import connect
    base = live_server(tree)
    with connect(base.replace('http', 'ws') + '/ws', origin=base, compression='deflate') as ws:
        assert 'sec-websocket-extensions' not in {k.lower() for k in ws.response.headers.keys()}
        assert json.loads(ws.recv())['t'] == 'hello'


def test_names_that_are_not_utf8_are_listed_served_and_drawn(tree, tmp_path, client_for):
    root = tmp_path / 'root'
    root.mkdir()
    try:
        shutil.copyfile(tree / 'top_1.jpg', root / os.fsdecode(b'bad\xff.jpg'))
    except OSError:
        pytest.skip('this filesystem refuses names that are not valid UTF-8 (APFS does)')
    client = client_for(root)
    listing = client.get('/api/list').json()
    assert [e[0] for e in listing['entries']] == ['bad\ufffd.jpg']
    resp = client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index=0&download=1')
    assert resp.status_code == 200 and resp.content == (tree / 'top_1.jpg').read_bytes()
    assert resp.headers['content-disposition'].endswith("filename*=UTF-8''bad%EF%BF%BD.jpg")
    with client.websocket_connect(WS_URL, headers=ORIGIN) as ws:
        ws.receive_text()
        ws.send_text(json.dumps({'t': 'want', 'id': 1, 'loc': listing['loc'], 'gen': listing['gen'], 'tier': 64,
                                 'cols': 1, 'visible': [0, 1], 'window': [0, 1], 'missing': all_missing(1),
                                 'seq': 0}))
        index, kind, *_ = decode_frame(ws.receive_bytes())[3][0]
    assert (index, kind) == (0, protocol.REC_PIXELS)
