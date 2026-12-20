"""HTTP and WebSocket front end: security checks, routes, session wiring and component lifecycle."""
import asyncio
import contextlib
import json
import os
import time
import urllib.parse

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect

from biggallery.cache import Cache
from biggallery.config import FILE_CHUNK_BYTES, IO_PERMITS_PER_DEVICE, PROTOCOL_VERSION
from biggallery import vfs
from biggallery.executors import DeviceDown, Executors
from biggallery.listing import ListingService, StaleListing
from biggallery.pool import WorkerPool
from biggallery.previews import PreviewService
from biggallery.scheduler import Scheduler
from biggallery.session import Session
from biggallery.tiles import TileStore

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static')
_SECURITY_HEADERS = [
    (b'x-content-type-options', b'nosniff'),
    (b'cross-origin-resource-policy', b'same-origin'),
    (b'referrer-policy', b'no-referrer'),
]


class Guard:
    """ASGI middleware: Host/Origin/Sec-Fetch-Site checks and security headers.

    The port is read from ``app.state.port`` at request time, since it is only known after binding.

    :param app: the wrapped ASGI app
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        port = self.app.state.port
        hosts = {f'127.0.0.1:{port}'.encode(), f'localhost:{port}'.encode()}
        headers = dict(scope['headers'])
        if headers.get(b'host') not in hosts:
            return await self._reject(scope, send, 421)
        if scope['type'] == 'websocket':
            if headers.get(b'origin') not in {b'http://' + h for h in hosts}:
                return await self._reject(scope, send, 403)
            return await self.app(scope, receive, send)
        site = headers.get(b'sec-fetch-site', b'none')
        if scope['path'].startswith('/api/') and site not in (b'same-origin', b'none'):
            return await self._reject(scope, send, 403)
        csp = (f"default-src 'self'; connect-src 'self' ws://127.0.0.1:{port} ws://localhost:{port}; "
               f"img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'").encode()

        async def send_with_headers(message):
            if message['type'] == 'http.response.start':
                message['headers'] = list(message.get('headers', [])) + _SECURITY_HEADERS + [
                    (b'content-security-policy', csp)]
            await send(message)

        return await self.app(scope, receive, send_with_headers)

    @staticmethod
    async def _reject(scope, send, status):
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        await send({'type': 'http.response.start', 'status': status, 'headers': [(b'content-length', b'0')]})
        await send({'type': 'http.response.body', 'body': b''})


class LagProbe:
    """Measures event-loop lag (how late a short sleep wakes up) for ``/api/stats``."""

    def __init__(self, interval=0.05, keep=1200):
        self._interval = interval
        self._samples = []
        self._keep = keep
        self._task = None

    def start(self):
        """Start sampling."""
        self._task = asyncio.ensure_future(self._run())

    def stop(self):
        """Stop sampling."""
        if self._task:
            self._task.cancel()

    async def _run(self):
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(self._interval)
            self._samples.append(time.perf_counter() - t0 - self._interval)
            del self._samples[:-self._keep]

    def stats(self):
        """Return p50/p99/max lag in milliseconds over the recent samples.

        :rtype: dict
        """
        s = sorted(self._samples)
        if not s:
            return {}
        return {'p50_ms': s[len(s) // 2] * 1000, 'p99_ms': s[int(len(s) * 0.99)] * 1000, 'max_ms': s[-1] * 1000}


class Components:
    """Everything the routes need, created and torn down by the app lifespan.

    :param settings: :class:`biggallery.config.Settings`
    """

    def __init__(self, settings):
        self.settings = settings
        self.executors = Executors(permits=settings.workers + IO_PERMITS_PER_DEVICE)
        self.pool = WorkerPool(settings.workers)
        self.cache = Cache(os.path.join(settings.cache_dir, 'cache.sqlite'), settings.cache_max)
        self.listings = ListingService(settings.root, self.executors, os.stat(settings.root).st_dev, self.notify,
                                       cache=self.cache, pinned=self.listings_in_use)
        self.tiles = TileStore(self.cache)
        self.previews = PreviewService(settings.root, self.executors, self.listings, self.cache)
        self.scheduler = Scheduler(settings.root, self.tiles, self.pool, self.executors, settings.workers,
                                   previews=self.previews)
        self.lag = LagProbe()

    async def start(self):
        """Start workers and background loops."""
        await self.pool.start()
        self.scheduler.start()
        self.lag.start()

    async def stop(self):
        """Stop background loops, workers and pools."""
        self.lag.stop()
        await self.scheduler.stop()
        for session in list(self.scheduler.sessions):
            session.close()
        await self.pool.close()
        self.executors.shutdown()
        self.cache.close()

    def listings_in_use(self):
        """Return the ids of listings a connected browser is viewing (kept in memory).

        :rtype: set
        """
        ids = {s.viewing for s in self.scheduler.sessions}
        return ids | {s.want.stream[0] for s in self.scheduler.sessions if s.want is not None}

    def notify(self, loc_id, msg):
        """Send ``msg`` to every session viewing ``loc_id``.

        :param str loc_id: location id
        :param dict msg: JSON message
        """
        for session in self.scheduler.sessions:
            if session.viewing == loc_id:
                asyncio.ensure_future(session.send_json(msg))


def _components(request):
    return request.app.state.components


def _loc_param(c, request):
    loc = request.query_params.get('loc', 'root')
    return c.listings.root_id if loc == 'root' else loc


async def api_list(request):
    """Return the sorted listing of a location (``?loc=<id>|root``)."""
    c = _components(request)
    loc_id = _loc_param(c, request)
    if c.listings.resolve(loc_id) is None:
        return Response(status_code=404)
    try:
        listing = await c.listings.get(loc_id, recheck=True)
    except DeviceDown:
        return Response(status_code=503, headers={'retry-after': '5'})
    except (OSError, vfs.SourceError):
        return Response(status_code=404)
    etag = f'"{listing.gen}"'
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers={'etag': etag})
    return Response(listing.body, media_type='application/json', headers={'etag': etag, 'cache-control': 'no-cache'})


async def api_open(request):
    """Return the id of a child container: ``?loc=<id>&gen=<gen>&index=<i>``."""
    c = _components(request)
    try:
        index = int(request.query_params['index'])
        child = c.listings.child(request.query_params['loc'], request.query_params['gen'], index)
    except StaleListing:
        return Response(status_code=409)
    except (KeyError, ValueError, LookupError):
        return Response(status_code=400)
    return JSONResponse({'loc': child})


class _Descriptor:
    # An open file descriptor closed exactly once, on the io pool: closing it on the event loop could block
    # behind a read stuck on a hung share.

    def __init__(self, fd, executors):
        self.fd = fd
        self._ex = executors

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            self._ex.close_fd(fd)


def _open_original(src):
    fd = vfs.open_source(src)
    try:
        st = os.fstat(fd)
        return fd, st.st_size, st.st_mtime_ns, os.pread(fd, 16, 0)
    except BaseException:
        os.close(fd)
        raise


def _attachment(name):
    # RFC 6266: the UTF-8 name, plus an ASCII-only fallback for clients that ignore filename*.
    shown = vfs.display_name(name)
    fallback = ''.join(ch if ' ' <= ch <= '~' and ch not in '"\\' else '_' for ch in shown)
    encoded = urllib.parse.quote(shown, safe='')
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{encoded}'


async def api_file(request):
    """Stream an original image: ``?loc=<id>&gen=<gen>&index=<i>``; ``&download=1`` asks the browser to save it under
    its original name."""
    c = _components(request)
    try:
        index = int(request.query_params['index'])
        src = c.listings.item_source(request.query_params['loc'], request.query_params['gen'], index)
    except StaleListing:
        return Response(status_code=409)
    except (KeyError, ValueError, LookupError):
        return Response(status_code=400)
    headers = {'cache-control': 'private, no-cache'}
    if request.query_params.get('download') == '1':
        headers['content-disposition'] = _attachment(vfs.source_name(src))
    if isinstance(src, vfs.ZipSource):
        return await _member_response(c, request, src, headers)
    try:
        fd, size, mtime_ns, head = await c.executors.run_io(src.dev, _open_original, src)
    except DeviceDown:
        return Response(status_code=503, headers={'retry-after': '5'})
    except OSError:
        return Response(status_code=404)
    descriptor = _Descriptor(fd, c.executors)
    etag = f'"{size}-{mtime_ns}"'
    headers['etag'] = etag
    if request.headers.get('if-none-match') == etag or request.method == 'HEAD':
        descriptor.close()
        status = 304 if request.method != 'HEAD' else 200
        return Response(status_code=status, media_type=vfs.media_type(head),
                        headers={**headers, 'content-length': str(size)} if status == 200 else headers)

    async def body():
        try:
            offset = 0
            while offset < size:
                chunk = await c.executors.run_io(src.dev, os.pread, descriptor.fd, min(FILE_CHUNK_BYTES, size - offset),
                                                 offset)
                if not chunk:
                    break
                offset += len(chunk)
                yield chunk
        except DeviceDown:
            pass
        finally:
            descriptor.close()

    return StreamingResponse(body(), media_type=vfs.media_type(head), background=BackgroundTask(descriptor.close),
                             headers={**headers, 'content-length': str(size)})


async def _member_response(c, request, src, headers):
    etag = f'"{src.member.crc}-{src.member.usize}"'
    headers = {**headers, 'etag': etag}
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers=headers)
    try:
        reader = await c.executors.run_io(src.dev, vfs.MemberReader, src)
        head = await c.executors.run_io(src.dev, reader.read, 64 * 1024)
    except DeviceDown:
        return Response(status_code=503, headers={'retry-after': '5'})
    except vfs.SourceError:
        return Response(status_code=422)
    except OSError:
        return Response(status_code=404)
    headers = {**headers, 'content-length': str(src.member.usize)}
    media_type = vfs.media_type(head[:16])
    if request.method == 'HEAD':
        await c.executors.run_io(src.dev, reader.close)
        return Response(status_code=200, media_type=media_type, headers=headers)

    async def body():
        try:
            chunk = head
            while chunk:
                yield chunk
                chunk = await c.executors.run_io(src.dev, reader.read, FILE_CHUNK_BYTES)
        except (DeviceDown, vfs.SourceError):
            pass
        finally:
            c.executors.run_soon(reader.close)

    return StreamingResponse(body(), media_type=media_type, headers=headers,
                             background=BackgroundTask(c.executors.run_soon, reader.close))


async def api_recheck(request):
    """Re-check a folder (``POST ?loc=<id>&gen=<gen>``): forget cached errors, rescan, re-validate tiles."""
    c = _components(request)
    loc_id = request.query_params.get('loc', '')
    listing = c.listings.peek(loc_id)
    if listing is None or listing.gen != request.query_params.get('gen'):
        return Response(status_code=409)
    loc = listing.loc
    c.tiles.clear_errors_under('/'.join([vfs.abs_path(c.settings.root, loc.rel), *(loc.inner or ())]))
    for session in c.scheduler.sessions:
        if session.viewing == loc_id:
            session.reset_validation()
    asyncio.ensure_future(c.listings.get(loc_id, recheck=True))
    return Response(status_code=204)


async def api_stats(request):
    """Return counters used by tests and the perf suite."""
    c = _components(request)
    tiles = await c.executors.run_cpu(c.tiles.stats)
    return JSONResponse({'pool': c.pool.stats(), 'tiles': tiles, 'scheduler': c.scheduler.stats(),
                         'devices': c.executors.stats(), 'loop_lag': c.lag.stats()})


async def index_page(request):
    """Serve the single-page frontend."""
    return FileResponse(os.path.join(STATIC_DIR, 'index.html'), headers={'cache-control': 'no-cache'})


async def ws_endpoint(websocket):
    """Serve one browser connection: wants and acks in, tile frames and notifications out."""
    c = websocket.app.state.components
    await websocket.accept()
    session = Session(c.listings, c.tiles, c.executors, websocket.send_bytes, websocket.send_json,
                      c.settings.lookahead_screens, c.scheduler.wake, on_fail=websocket.close)
    c.scheduler.register(session)
    tasks = [asyncio.ensure_future(session.run_sender()), asyncio.ensure_future(session.run_validator())]
    try:
        await session.send_json({'t': 'hello', 'v': PROTOCOL_VERSION,
                                 'lookahead_screens': c.settings.lookahead_screens,
                                 'names_from': c.settings.names_from})
        while True:
            try:
                msg = json.loads(await websocket.receive_text())
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            kind = msg.get('t')
            if kind == 'want':
                session.on_want(msg)
            elif kind == 'ack':
                with contextlib.suppress(TypeError, ValueError):
                    session.on_ack(int(msg.get('bytes', 0)))
            elif kind == 'view':
                loc = msg.get('loc')
                session.viewing = c.listings.root_id if loc == 'root' else loc
    except WebSocketDisconnect:
        pass
    finally:
        session.close()
        c.scheduler.unregister(session)
        for task in tasks:
            task.cancel()


def create_app(settings, port=0):
    """Build the ASGI app.

    :param settings: :class:`biggallery.config.Settings`
    :param int port: port the server listens on (used by the Host/Origin checks)
    :return: the app
    :rtype: starlette.applications.Starlette
    """

    @contextlib.asynccontextmanager
    async def lifespan(app):
        components = Components(settings)
        app.state.components = components
        await components.start()
        try:
            yield
        finally:
            await components.stop()

    app = Starlette(routes=[
        Route('/', index_page),
        Route('/api/list', api_list),
        Route('/api/open', api_open),
        Route('/api/file', api_file),
        Route('/api/recheck', api_recheck, methods=['POST']),
        Route('/api/stats', api_stats),
        WebSocketRoute('/ws', ws_endpoint),
        Mount('/static', app=StaticFiles(directory=STATIC_DIR), name='static'),
    ], lifespan=lifespan)
    app.state.port = port
    return GuardedApp(app)


class GuardedApp(Guard):
    """The Starlette app wrapped in :class:`Guard`, exposing the inner app's ``state``."""

    @property
    def state(self):
        """The wrapped app's state (``port``, ``components``)."""
        return self.app.state
