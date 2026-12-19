"""The on-disk cache: one SQLite database of tiles, cached errors and listings, shared by every instance.

Reads use one connection per thread. All writes go through a single writer thread per process that batches
them into transactions; SQLite's locking (WAL plus a busy timeout) serialises writers across instances.
Least-recently-used rows of both tiles and listings are evicted when the database grows past its cap, and the
freed pages are returned to the filesystem (incremental auto-vacuum).
"""
import contextlib
import json
import logging
import os
import queue
import sqlite3
import threading
import time

log = logging.getLogger(__name__)

PAGE_SIZE = 16384
_ATIME_GRANULARITY_S = 3600
_EVICT_CHECK_S = 5.0
_EVICT_TO = 0.9
_EVICT_BATCH = 2000
_BATCH_WINDOW_S = 0.05
_BATCH_MAX = 1000

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS tiles (
    key TEXT NOT NULL, tier INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
    fmt INTEGER NOT NULL, origin TEXT NOT NULL, validator TEXT, atime INTEGER NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY (key, tier));
CREATE INDEX IF NOT EXISTS tiles_atime ON tiles (atime);
CREATE TABLE IF NOT EXISTS errors (key TEXT PRIMARY KEY, validator TEXT, message TEXT, atime INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS listings (
    loc_id TEXT PRIMARY KEY, abs_path TEXT NOT NULL, gen TEXT NOT NULL, atime INTEGER NOT NULL, data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS listings_atime ON listings (atime);
'''

_UPSERT_TILE = '''
INSERT INTO tiles (key, tier, width, height, fmt, origin, validator, atime, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (key, tier) DO UPDATE SET width = excluded.width, height = excluded.height, fmt = excluded.fmt,
    origin = excluded.origin, validator = excluded.validator, atime = excluded.atime, data = excluded.data
WHERE NOT (excluded.origin = 'exif' AND tiles.origin = 'full')
'''


def encode_validator(validator):
    """Serialise a validator tuple for storage (None stays None).

    :param tuple validator: e.g. ``(size, mtime_ns)``
    :rtype: str | None
    """
    return None if validator is None else ':'.join(str(v) for v in validator)


def decode_validator(text):
    """Inverse of :func:`encode_validator`.

    :param str text: stored validator
    :rtype: tuple | None
    """
    return None if text is None else tuple(int(v) for v in text.split(':'))


class Cache:
    """Thread-safe access to the cache database.

    :param str path: database file
    :param int cap: size cap in bytes
    :param float evict_every: seconds between size checks
    """

    def __init__(self, path, cap, evict_every=_EVICT_CHECK_S):
        self.path = path
        self.cap = cap
        self._evict_every = evict_every
        self._local = threading.local()
        self._queue = queue.Queue()
        self._closed = False
        self.evictions = 0
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = self._connect()
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'tiles'").fetchone():
            conn.execute(f'PRAGMA page_size = {PAGE_SIZE}')
            conn.execute('PRAGMA auto_vacuum = INCREMENTAL')
        conn.execute('PRAGMA journal_mode = WAL')
        conn.executescript(_SCHEMA)
        conn.close()
        self._writer = threading.Thread(target=self._write_loop, name='bg-cache-writer', daemon=True)
        self._writer.start()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.execute('PRAGMA busy_timeout = 30000')
        conn.execute('PRAGMA synchronous = NORMAL')
        conn.execute('PRAGMA mmap_size = 268435456')
        conn.execute('PRAGMA journal_size_limit = 67108864')
        return conn

    def _reader(self):
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = self._local.conn = self._connect()
        return conn

    # --- reads (any thread) ---------------------------------------------------------------------------

    def get_tiles(self, keys):
        """Fetch tiles.

        :param list[tuple] keys: ``(key, tier)`` pairs
        :return: per key, ``(width, height, fmt, origin, validator, data)`` or None
        :rtype: list
        """
        if not keys:
            return []
        conn = self._reader()
        found = {}
        for start in range(0, len(keys), 400):
            chunk = keys[start:start + 400]
            marks = ','.join(['(?, ?)'] * len(chunk))
            params = [v for key in chunk for v in key]
            sql = (f'SELECT key, tier, width, height, fmt, origin, validator, data FROM tiles '
                   f'WHERE (key, tier) IN (VALUES {marks})')
            for row in conn.execute(sql, params):
                found[(row[0], row[1])] = (row[2], row[3], row[4], row[5], decode_validator(row[6]), row[7])
        return [found.get(tuple(key)) for key in keys]

    def get_errors(self, keys):
        """Fetch cached deterministic errors.

        :param list[str] keys: source keys
        :return: ``{key: validator}`` for keys with a cached error
        :rtype: dict
        """
        if not keys:
            return {}
        conn = self._reader()
        out = {}
        unique = list(dict.fromkeys(keys))
        for start in range(0, len(unique), 900):
            chunk = unique[start:start + 900]
            sql = f'SELECT key, validator FROM errors WHERE key IN ({",".join("?" * len(chunk))})'
            for key, validator in conn.execute(sql, chunk):
                out[key] = decode_validator(validator)
        return out

    def get_listing(self, loc_id):
        """Fetch a stored listing.

        :param str loc_id: location id
        :return: the decoded payload stored with :meth:`put_listing`, or None
        :rtype: dict | None
        """
        row = self._reader().execute('SELECT data FROM listings WHERE loc_id = ?', (loc_id,)).fetchone()
        if row is None:
            return None
        self._queue.put(('touch_listing', loc_id))
        return json.loads(row[0])

    def size(self):
        """Return the bytes used by live pages of the database.

        :rtype: int
        """
        conn = self._reader()
        pages = conn.execute('PRAGMA page_count').fetchone()[0] - conn.execute('PRAGMA freelist_count').fetchone()[0]
        return pages * conn.execute('PRAGMA page_size').fetchone()[0]

    # --- writes (queued for the writer thread) --------------------------------------------------------

    def put_tiles(self, key, validator, tiles, origin):
        """Store tiles (preview-origin tiles never replace full-image ones).

        :param str key: source key
        :param tuple validator: source validator
        :param list tiles: ``(tier, width, height, fmt, data)`` tuples
        :param str origin: 'full' or 'exif'
        """
        self._queue.put(('tiles', key, encode_validator(validator), tiles, origin))

    def put_error(self, key, validator, message):
        """Store a deterministic error for ``key``.

        :param str key: source key
        :param tuple validator: source validator, or None
        :param str message: reason
        """
        self._queue.put(('error', key, encode_validator(validator), message))

    def delete(self, keys, on_done=None):
        """Forget every tile and error of ``keys`` (their sources changed).

        :param list[str] keys: source keys
        :param on_done: called (on the writer thread) once the deletion is committed
        """
        self._queue.put(('delete', list(keys), on_done))

    def clear_errors(self, keys):
        """Forget cached errors of ``keys``.

        :param list[str] keys: source keys
        """
        self._queue.put(('clear_errors', list(keys)))

    def touch(self, keys):
        """Mark tiles as used now (for LRU eviction); cheap, coalesced to hourly updates.

        :param list[str] keys: source keys
        """
        self._queue.put(('touch', list(keys)))

    def put_listing(self, loc_id, abs_path, gen, payload):
        """Store a listing payload.

        :param str loc_id: location id
        :param str abs_path: absolute path (for diagnostics)
        :param str gen: listing generation
        :param dict payload: JSON-serialisable data (lone surrogates survive via ASCII escapes)
        """
        self._queue.put(('listing', loc_id, abs_path, gen, json.dumps(payload).encode()))

    def flush(self, timeout=10.0):
        """Wait until every queued write is committed (tests and shutdown).

        :param float timeout: seconds to wait
        """
        done = threading.Event()
        self._queue.put(('flush', done))
        done.wait(timeout)

    def close(self):
        """Commit pending writes and stop the writer."""
        self.flush()
        self._closed = True
        self._queue.put(('stop',))
        self._writer.join(10)

    # --- writer thread --------------------------------------------------------------------------------

    def _write_loop(self):
        conn = self._connect()
        touched = {}
        last_evict = 0.0
        while True:
            try:
                ops = [self._queue.get(timeout=self._evict_every or None)]
            except queue.Empty:
                ops = []
            deadline = time.monotonic() + _BATCH_WINDOW_S
            while ops and len(ops) < _BATCH_MAX:
                try:
                    ops.append(self._queue.get(timeout=max(0.0, deadline - time.monotonic())))
                except queue.Empty:
                    break
            flushes = [op[1] for op in ops if op[0] == 'flush']
            stop = any(op[0] == 'stop' for op in ops)
            try:
                self._apply(conn, [op for op in ops if op[0] not in ('flush', 'stop')], touched)
                if time.monotonic() - last_evict >= self._evict_every:
                    last_evict = time.monotonic()
                    self._evict(conn)
            except sqlite3.Error:
                log.exception('cache write failed')
            for done in flushes:
                done.set()
            if stop:
                conn.close()
                return

    def _apply(self, conn, ops, touched):
        if not ops:
            return
        now = int(time.time())
        callbacks = []
        conn.execute('BEGIN IMMEDIATE')
        try:
            for op in ops:
                kind = op[0]
                if kind == 'tiles':
                    _, key, validator, tiles, origin = op
                    conn.executemany(_UPSERT_TILE, [(key, tier, w, h, fmt, origin, validator, now, data)
                                                    for tier, w, h, fmt, data in tiles])
                    if origin == 'full':
                        conn.execute('DELETE FROM errors WHERE key = ?', (key,))
                elif kind == 'error':
                    _, key, validator, message = op
                    conn.execute('INSERT OR REPLACE INTO errors VALUES (?, ?, ?, ?)', (key, validator, message, now))
                elif kind == 'delete':
                    conn.executemany('DELETE FROM tiles WHERE key = ?', [(k,) for k in op[1]])
                    conn.executemany('DELETE FROM errors WHERE key = ?', [(k,) for k in op[1]])
                    if op[2] is not None:
                        callbacks.append(op[2])
                elif kind == 'clear_errors':
                    conn.executemany('DELETE FROM errors WHERE key = ?', [(k,) for k in op[1]])
                elif kind == 'touch':
                    stale = [k for k in op[1] if now - touched.get(k, 0) > _ATIME_GRANULARITY_S]
                    for k in stale:
                        touched[k] = now
                    conn.executemany('UPDATE tiles SET atime = ? WHERE key = ? AND atime < ?',
                                     [(now, k, now - _ATIME_GRANULARITY_S) for k in stale])
                elif kind == 'touch_listing':
                    conn.execute('UPDATE listings SET atime = ? WHERE loc_id = ?', (now, op[1]))
                elif kind == 'listing':
                    _, loc_id, abs_path, gen, data = op
                    conn.execute('INSERT OR REPLACE INTO listings VALUES (?, ?, ?, ?, ?)',
                                 (loc_id, abs_path, gen, now, data))
            conn.execute('COMMIT')
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute('ROLLBACK')
            raise
        for callback in callbacks:
            callback()
        if len(touched) > 500_000:
            touched.clear()

    @staticmethod
    def _used(conn):
        page = conn.execute('PRAGMA page_size').fetchone()[0]
        return (conn.execute('PRAGMA page_count').fetchone()[0]
                - conn.execute('PRAGMA freelist_count').fetchone()[0]) * page

    def _evict(self, conn):
        if self._used(conn) <= self.cap:
            return
        target = self.cap * _EVICT_TO
        conn.execute('BEGIN IMMEDIATE')
        try:
            # Row sizes only estimate their page footprint, so each step deletes half of the estimated shortfall
            # and re-measures the real usage (freed pages join the freelist inside the transaction).
            while (used := self._used(conn)) > target:
                tile_rows = conn.execute('SELECT rowid, atime, length(data) + 120 FROM tiles ORDER BY atime, rowid '
                                         'LIMIT ?', (_EVICT_BATCH,)).fetchall()
                listing = conn.execute('SELECT rowid, atime FROM listings ORDER BY atime, rowid LIMIT 1').fetchone()
                if listing and (not tile_rows or listing[1] <= tile_rows[0][1]):
                    conn.execute('DELETE FROM listings WHERE rowid = ?', (listing[0],))
                    continue
                if not tile_rows:
                    break
                victims, freed = [], 0
                for rowid, _, size in tile_rows:
                    victims.append((rowid,))
                    freed += size
                    if freed >= (used - target) / 2:
                        break
                conn.executemany('DELETE FROM tiles WHERE rowid = ?', victims)
            conn.execute('COMMIT')
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute('ROLLBACK')
            raise
        conn.execute('PRAGMA incremental_vacuum').fetchall()
        conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchall()
        self.evictions += 1
