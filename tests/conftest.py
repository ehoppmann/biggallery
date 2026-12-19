import os
import pathlib

import pytest

from biggallery import protocol

os.environ.setdefault('VIPS_CONCURRENCY', '1')

from tools.fixturelib import make_tree  # noqa: E402

TEST_PORT = 8765
BASE_URL = f'http://127.0.0.1:{TEST_PORT}'
ORIGIN = {'origin': BASE_URL}


@pytest.fixture(scope='session')
def tree(tmp_path_factory):
    return pathlib.Path(make_tree(tmp_path_factory.mktemp('fx') / 'tree'))


@pytest.fixture
def cache(tmp_path):
    from biggallery.cache import Cache
    c = Cache(str(tmp_path / 'cache' / 'test.sqlite'), cap=1 << 30)
    yield c
    c.close()


@pytest.fixture
def store(cache):
    from biggallery.tiles import TileStore
    return TileStore(cache)


@pytest.fixture
def settings_for(tmp_path):
    from biggallery.config import Settings

    def make(root, **kw):
        from biggallery.vfs import canonical_root
        return Settings(root=canonical_root(str(root)), cache_dir=str(tmp_path / 'cache'),
                        workers=kw.pop('workers', 2), **kw)
    return make


@pytest.fixture
def client_for(settings_for):
    from starlette.testclient import TestClient

    from biggallery.server import create_app
    clients = []

    def make(root, **kw):
        client = TestClient(create_app(settings_for(root, **kw), TEST_PORT), base_url=BASE_URL)
        client.__enter__()
        clients.append(client)
        return client
    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def live_server(settings_for):
    """Start real uvicorn servers on free ports; yields ``start(root, **settings) -> base URL``."""
    import socket
    import threading
    import time

    import uvicorn

    from biggallery.server import create_app
    servers = []

    def start(root, **kw):
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen(64)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(settings_for(root, **kw), port), lifespan='on',
                                               ws_per_message_deflate=False, log_level='warning'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        deadline = time.time() + 30
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        servers.append((server, thread))
        return f'http://127.0.0.1:{port}'
    yield start
    for server, thread in servers:
        server.should_exit = True
        thread.join(10)


def decode_frame(buf):
    _, _, want_id, seq, tier, count = protocol.HEADER.unpack_from(buf)
    off, records = protocol.HEADER.size, []
    for _ in range(count):
        index, sub, kind, w, h, n = protocol.RECORD.unpack_from(buf, off)
        off += protocol.RECORD.size
        records.append((index, kind, w, h, buf[off:off + n]))
        off += n
    return want_id, seq, tier, records
