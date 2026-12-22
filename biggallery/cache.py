"""The on-disk cache: one SQLite database of tiles, cached errors and listings, shared by every instance.

Reads use one connection per thread. All writes go through a single writer thread per process that batches
them into transactions (a failed batch is retried with backoff); SQLite's locking (WAL plus a busy timeout)
serialises writers across instances. Use times live in a small ``access`` table so that touching an entry never
rewrites its data. Least-recently-used tiles and listings are evicted when the database outgrows its cap, and
the freed pages are returned to the filesystem (incremental auto-vacuum). Keys are stored as bytes
(UTF-8 with surrogate escapes), so file names that are not valid UTF-8 work too. The listings table also holds the
preview choices of archives, under keys starting with :data:`biggallery.previews.PREVIEW_KEY_PREFIX`.
"""
import json
import logging
import os
import queue
import sqlite3
import threading
import time

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
PAGE_SIZE = 16384
KIND_TILES = 0
KIND_LISTING = 1
_ATIME_GRANULARITY_S = 3600
_EVICT_CHECK_S = 5.0
_EVICT_TO = 0.9
_EVICT_BATCH = 2000
_BATCH_WINDOW_S = 0.05
_BATCH_MAX = 1000
_RETRIES = 5

_SCHEMA = '''
CREATE TABLE tiles (
    key BLOB NOT NULL, tier INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
    fmt INTEGER NOT NULL, origin TEXT NOT NULL, validator TEXT, data BLOB NOT NULL, PRIMARY KEY (key, tier));
CREATE TABLE errors (key BLOB PRIMARY KEY, validator TEXT, message TEXT);
CREATE TABLE listings (loc_id TEXT PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE access (kind INTEGER NOT NULL, key BLOB NOT NULL, atime INTEGER NOT NULL,
    PRIMARY KEY (kind, key)) WITHOUT ROWID;
CREATE INDEX access_atime ON access (atime);
'''

_UPSERT_TILE = '''
INSERT INTO tiles (key, tier, width, height, fmt, origin, validator, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (key, tier) DO UPDATE SET width = excluded.width, height = excluded.height, fmt = excluded.fmt,
    origin = excluded.origin, validator = excluded.validator, data = excluded.data
WHERE NOT (excluded.origin = 'exif' AND tiles.origin = 'full')
'''
_TOUCH = '''
INSERT INTO access (kind, key, atime) VALUES (?, ?, ?)
ON CONFLICT (kind, key) DO UPDATE SET atime = excluded.atime WHERE access.atime < ?
'''


def _key(text):
    return text.encode('utf-8', 'surrogateescape')


def _unkey(blob):
    return blob.decode('utf-8', 'surrogateescape')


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
        self.evictions = 0
        self.failed_batches = 0
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self._create()
        self._writer = threading.Thread(target=self._write_loop, name='bg-cache-writer', daemon=True)
        self._writer.start()

    def _create(self):
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
            conn.execute('COMMIT')
            if not current:
                conn.execute('PRAGMA journal_mode = DELETE')
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                    conn.execute(f'DROP TABLE IF EXISTS "{name}"')
                conn.execute(f'PRAGMA page_size = {PAGE_SIZE}')
                conn.execute('PRAGMA auto_vacuum = INCREMENTAL')
                conn.execute('VACUUM')
                conn.executescript(_SCHEMA)
                conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            conn.execute('PRAGMA journal_mode = WAL')
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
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
        conn = self._reader()
        found = {}
        for start in range(0, len(keys), 400):
            chunk = [(_key(k), tier) for k, tier in keys[start:start + 400]]
            marks = ','.join(['(?, ?)'] * len(chunk))
            sql = (f'SELECT key, tier, width, height, fmt, origin, validator, data FROM tiles '
                   f'WHERE (key, tier) IN (VALUES {marks})')
            for row in conn.execute(sql, [v for pair in chunk for v in pair]):
                found[(row[0], row[1])] = (row[2], row[3], row[4], row[5], decode_validator(row[6]), row[7])
        return [found.get((_key(k), tier)) for k, tier in keys]

    def get_errors(self, keys):
        """Fetch cached deterministic errors.

        :param list[str] keys: source keys
        :return: ``{key: validator}`` for keys with a cached error
        :rtype: dict
        """
        conn = self._reader()
        out = {}
        unique = list(dict.fromkeys(_key(k) for k in keys))
        for start in range(0, len(unique), 900):
            chunk = unique[start:start + 900]
            sql = f'SELECT key, validator FROM errors WHERE key IN ({",".join("?" * len(chunk))})'
            for key, validator in conn.execute(sql, chunk):
                out[_unkey(key)] = decode_validator(validator)
        return out

    def get_listing(self, loc_id):
        """Fetch a stored listing.

        :param str loc_id: location id
        :return: the payload stored with :meth:`put_listing`, or None
        :rtype: dict | None
        """
        row = self._reader().execute('SELECT data FROM listings WHERE loc_id = ?', (loc_id,)).fetchone()
        return None if row is None else json.loads(row[0])

    def size(self):
        """Return the bytes used by live pages of the database.

        :rtype: int
        """
        return self._used(self._reader())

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
        :param on_done: called on the writer thread once the batch holding the deletion has finished
        """
        self._queue.put(('delete', list(keys), on_done))

    def clear_errors_under(self, prefix, on_done=None):
        """Forget cached errors of every source below the path ``prefix``.

        :param str prefix: absolute directory (or archive) path
        :param on_done: called on the writer thread once the batch has finished
        """
        self._queue.put(('clear_errors_under', prefix, on_done))

    def touch(self, keys):
        """Mark tile keys as used now (for LRU eviction); coalesced to at most one write per key per hour.

        :param list[str] keys: source keys
        """
        self._queue.put(('touch', KIND_TILES, list(keys)))

    def touch_listing(self, loc_id):
        """Mark a listing as used now (coalesced like :meth:`touch`).

        :param str loc_id: location id
        """
        self._queue.put(('touch', KIND_LISTING, [loc_id]))

    def put_listing(self, loc_id, payload):
        """Store a listing payload (or an archive's preview choice, under a ``preview/`` key).

        :param str loc_id: location id, or another key of the listings table
        :param dict payload: JSON-serialisable data (lone surrogates survive via ASCII escapes)
        """
        self._queue.put(('listing', loc_id, json.dumps(payload).encode()))

    def delete_listing(self, loc_id):
        """Forget a stored listing (its folder is gone).

        :param str loc_id: location id
        """
        self._queue.put(('delete_listing', loc_id))

    def flush(self, timeout=30.0):
        """Wait until every write queued so far has been committed.

        :param float timeout: seconds to wait
        :return: True if the writes were committed, False on failure or timeout
        :rtype: bool
        """
        done, result = threading.Event(), []
        self._queue.put(('flush', done, result))
        return done.wait(timeout) and all(result)

    def close(self):
        """Commit pending writes and stop the writer."""
        self.flush()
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
            while ops and len(ops) < _BATCH_MAX and ops[-1][0] != 'stop':
                try:
                    ops.append(self._queue.get(timeout=max(0.0, deadline - time.monotonic())))
                except queue.Empty:
                    break
            work = [op for op in ops if op[0] not in ('flush', 'stop')]
            ok = self._apply_with_retry(conn, work, touched)
            for op in work:
                if op[0] in ('delete', 'clear_errors_under') and op[2] is not None:
                    op[2]()
            for op in ops:
                if op[0] == 'flush':
                    op[2].append(ok)
                    op[1].set()
            if time.monotonic() - last_evict >= self._evict_every:
                last_evict = time.monotonic()
                try:
                    self._evict(conn)
                except Exception:  # noqa: BLE001 - eviction is retried at the next check
                    log.exception('cache eviction failed')
            if any(op[0] == 'stop' for op in ops):
                conn.close()
                return

    def _apply_with_retry(self, conn, ops, touched):
        for attempt in range(_RETRIES):
            try:
                self._apply(conn, ops, touched)
                return True
            except Exception:  # noqa: BLE001 - keep the writer alive; the batch is retried, then dropped
                log.exception(f'cache write failed (attempt {attempt + 1} of {_RETRIES})')
                time.sleep(min(5.0, 0.2 * 2 ** attempt))
        self.failed_batches += 1
        return False

    def _apply(self, conn, ops, touched):
        if not ops:
            return
        now = int(time.time())
        conn.execute('BEGIN IMMEDIATE')
        try:
            for op in ops:
                self._apply_one(conn, op, now, touched)
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        if len(touched) > 500_000:
            touched.clear()

    def _apply_one(self, conn, op, now, touched):
        kind = op[0]
        if kind == 'tiles':
            _, key, validator, tiles, origin = op
            k = _key(key)
            conn.executemany(_UPSERT_TILE, [(k, tier, w, h, fmt, origin, validator, data)
                                            for tier, w, h, fmt, data in tiles])
            conn.execute(_TOUCH, (KIND_TILES, k, now, now))
            if origin == 'full':
                conn.execute('DELETE FROM errors WHERE key = ?', (k,))
        elif kind == 'error':
            _, key, validator, message = op
            k = _key(key)
            conn.execute('INSERT OR REPLACE INTO errors VALUES (?, ?, ?)', (k, validator, message))
            conn.execute(_TOUCH, (KIND_TILES, k, now, now))
        elif kind == 'delete':
            rows = [(_key(k),) for k in op[1]]
            conn.executemany('DELETE FROM tiles WHERE key = ?', rows)
            conn.executemany('DELETE FROM errors WHERE key = ?', rows)
            conn.executemany(f'DELETE FROM access WHERE kind = {KIND_TILES} AND key = ?', rows)
        elif kind == 'clear_errors_under':
            base = _key(op[1].rstrip('/'))
            conn.execute('DELETE FROM errors WHERE key >= ? AND key < ?', (base + b'/', base + b'0'))
        elif kind == 'touch':
            _, what, keys = op
            stale = [k for k in keys if now - touched.get((what, k), 0) > _ATIME_GRANULARITY_S]
            for k in stale:
                touched[(what, k)] = now
            conn.executemany(_TOUCH, [(what, _key(k), now, now - _ATIME_GRANULARITY_S) for k in stale])
        elif kind == 'listing':
            _, loc_id, data = op
            conn.execute('INSERT OR REPLACE INTO listings VALUES (?, ?)', (loc_id, data))
            conn.execute(_TOUCH, (KIND_LISTING, _key(loc_id), now, now))
        elif kind == 'delete_listing':
            conn.execute('DELETE FROM listings WHERE loc_id = ?', (op[1],))
            conn.execute(f'DELETE FROM access WHERE kind = {KIND_LISTING} AND key = ?', (_key(op[1]),))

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
            # Entry sizes only estimate their page footprint, so each step deletes about half of the
            # estimated shortfall, oldest first, and re-measures the real usage (freed pages join the freelist
            # inside the transaction).
            while (used := self._used(conn)) > target:
                victims, freed = [], 0
                oldest = conn.execute('SELECT kind, key FROM access ORDER BY atime LIMIT ?', (_EVICT_BATCH,))
                for kind, key in oldest.fetchall():
                    if kind == KIND_TILES:
                        size = conn.execute('SELECT coalesce(sum(length(data)), 0) + 200 FROM tiles WHERE key = ?',
                                            (key,)).fetchone()[0]
                    else:
                        size = conn.execute('SELECT coalesce(length(data), 0) + 200 FROM listings WHERE loc_id = ?',
                                            (_unkey(key),)).fetchone()[0]
                    victims.append((kind, key))
                    freed += size
                    if freed >= (used - target) / 2:
                        break
                if not victims:
                    break
                tiles = [(k,) for kind, k in victims if kind == KIND_TILES]
                listings = [(_unkey(k),) for kind, k in victims if kind == KIND_LISTING]
                conn.executemany('DELETE FROM tiles WHERE key = ?', tiles)
                conn.executemany('DELETE FROM errors WHERE key = ?', tiles)
                conn.executemany('DELETE FROM listings WHERE loc_id = ?', listings)
                conn.executemany('DELETE FROM access WHERE kind = ? AND key = ?', victims)
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        conn.execute('PRAGMA incremental_vacuum').fetchall()
        conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchall()
        self.evictions += 1
