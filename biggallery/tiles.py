"""The thumbnail store: lookups, storage, error bookkeeping and decoding stored tiles to raw RGBA.

Backed by :class:`biggallery.cache.Cache` (SQLite). Recently written tiles are also kept in a small in-memory
LRU, which both covers the moment before the writer thread commits them and serves hot lookups.
"""
import collections
import io
import threading
import time
from typing import NamedTuple

from PIL import Image

from biggallery.config import RECENT_TILES_BYTES, TRANSIENT_ERROR_TTL_S
from biggallery.jobs import FMT_WEBP, ORIGIN_EXIF, ORIGIN_FULL
from biggallery.protocol import RECORD

FMT_ERROR = 2
FMT_INVALIDATE = 3
FMT_COUNT = 4
_TRANSIENT_LIMIT = 2


class Record(NamedTuple):
    """A stored tile (``fmt`` FMT_RAW / FMT_WEBP), a cached error (FMT_ERROR), an invalidation marker, or a
    container's preview count (FMT_COUNT, the count in ``width``).

    ``origin`` is ORIGIN_FULL or ORIGIN_EXIF; ``validator`` is the source's validator when it was stored.
    """

    width: int
    height: int
    fmt: int
    data: bytes
    origin: str = ORIGIN_FULL
    validator: tuple | None = None

    @property
    def wire_size(self):
        """Bytes this record occupies in a frame once decoded to RGBA (header included).

        :rtype: int
        """
        return RECORD.size + (self.width * self.height * 4 if self.fmt < FMT_ERROR else 0)


ERROR_RECORD = Record(0, 0, FMT_ERROR, b'')
INVALIDATE_RECORD = Record(0, 0, FMT_INVALIDATE, b'')


def to_rgba(records):
    """Decode stored records to raw RGBA bytes (WebP via Pillow, which is far cheaper per call than pyvips).

    :param list[Record] records: records with fmt FMT_RAW or FMT_WEBP
    :return: RGBA bytes per record
    :rtype: list[bytes]
    """
    out = []
    for rec in records:
        if rec.fmt == FMT_WEBP:
            with Image.open(io.BytesIO(rec.data)) as im:
                out.append(im.convert('RGBA').tobytes())
        else:
            out.append(rec.data)
    return out


class TileStore:
    """Tiles and errors, persisted in the cache, with in-memory transient-error tracking.

    Keys are ``(source_key, tier)``. Thread-safe: lookups run on the cpu pool.

    :param cache: :class:`biggallery.cache.Cache`
    :param int recent_bytes: cap of the in-memory LRU of recently written tiles
    """

    def __init__(self, cache, recent_bytes=RECENT_TILES_BYTES):
        self._cache = cache
        self._recent = collections.OrderedDict()
        self._recent_bytes = 0
        self._recent_cap = recent_bytes
        self._transient = {}
        self._tombstones = collections.Counter()
        self._cleared = collections.Counter()
        self._lock = threading.Lock()

    def lookup(self, keys):
        """Look up tiles.

        :param list[tuple] keys: ``(source_key, tier)`` pairs
        :return: a Record, an error Record (fmt FMT_ERROR) or None for a miss, per key
        :rtype: list
        """
        out = [None] * len(keys)
        missing = []
        with self._lock:
            for i, key in enumerate(keys):
                rec = self._recent.get(key)
                if rec is not None:
                    self._recent.move_to_end(key)
                    out[i] = rec
                else:
                    missing.append(i)
        if missing:
            with self._lock:
                missing = [i for i in missing if keys[i][0] not in self._tombstones]
            rows = self._cache.get_tiles([keys[i] for i in missing])
            errors = self._cache.get_errors([keys[i][0] for i, row in zip(missing, rows) if row is None])
            with self._lock:
                cleared = tuple(self._cleared)
            if cleared:
                errors = {k: v for k, v in errors.items() if not k.startswith(cleared)}
            for i, row in zip(missing, rows):
                if row is not None:
                    w, h, fmt, origin, validator, data = row
                    out[i] = Record(w, h, fmt, data, origin, validator)
                elif keys[i][0] in errors:
                    out[i] = ERROR_RECORD._replace(validator=errors[keys[i][0]])
        hits = [keys[i][0] for i in range(len(keys)) if out[i] is not None and out[i].fmt != FMT_ERROR]
        if hits:
            self._cache.touch(hits)
        return out

    def recently_failed(self, source_key):
        """Return whether a transient failure of ``source_key`` is still within its TTL.

        :param str source_key: source key
        :rtype: bool
        """
        with self._lock:
            t = self._transient.get(source_key)
            return t is not None and time.monotonic() - t[2] < TRANSIENT_ERROR_TTL_S

    def put(self, source_key, validator, tiles, origin=ORIGIN_FULL):
        """Store every tile of a successful job. EXIF-preview tiles never replace full-image ones.

        :param str source_key: source key
        :param tuple validator: ``(size, mtime_ns)`` of the source when it was decoded
        :param list tiles: :class:`biggallery.jobs.Tile` objects
        :param str origin: ORIGIN_FULL or ORIGIN_EXIF
        """
        with self._lock:
            if origin == ORIGIN_FULL:
                self._transient.pop(source_key, None)
            for tile in tiles:
                key = (source_key, tile.tier)
                old = self._recent.get(key)
                if old is not None:
                    if origin == ORIGIN_EXIF and old.origin == ORIGIN_FULL:
                        continue
                    del self._recent[key]
                    self._recent_bytes -= len(old.data)
                self._recent[key] = Record(tile.width, tile.height, tile.fmt, tile.stored, origin, validator)
                self._recent_bytes += len(tile.stored)
            while self._recent_bytes > self._recent_cap and self._recent:
                _, old = self._recent.popitem(last=False)
                self._recent_bytes -= len(old.data)
        self._cache.put_tiles(source_key, validator, [(t.tier, t.width, t.height, t.fmt, t.stored) for t in tiles],
                              origin)

    def put_error(self, source_key, validator, transient, device_healthy=True, message=''):
        """Record a failed job.

        Deterministic errors are cached until the source changes. Transient errors (I/O, timeout, crash) are
        remembered for a TTL; after the second one with the same validator on a healthy device the error is
        treated as deterministic.

        :param str source_key: source key
        :param tuple validator: validator if known, else None
        :param bool transient: whether the failure may succeed on retry
        :param bool device_healthy: whether other work on the device was completing at the time
        :param str message: reason, stored with deterministic errors
        :return: True if the error is now cached as deterministic
        :rtype: bool
        """
        with self._lock:
            if transient:
                prev = self._transient.get(source_key)
                count = prev[1] + 1 if prev is not None and prev[0] == validator and device_healthy else 1
                if count < _TRANSIENT_LIMIT:
                    self._transient[source_key] = (validator, count, time.monotonic())
                    return False
                self._transient.pop(source_key, None)
        self._cache.put_error(source_key, validator, message)
        return True

    def invalidate(self, source_keys):
        """Forget every tile and error of ``source_keys`` (their files changed).

        :param list[str] source_keys: source keys
        """
        keys = set(source_keys)
        with self._lock:
            for key in [k for k in self._recent if k[0] in keys]:
                self._recent_bytes -= len(self._recent.pop(key).data)
            for key in keys:
                self._transient.pop(key, None)
            self._tombstones.update(keys)

        def committed():
            with self._lock:
                self._tombstones.subtract(keys)
                self._tombstones += collections.Counter()
        self._cache.delete(keys, committed)

    def clear_errors_under(self, prefix):
        """Forget cached errors of every source below ``prefix`` (the user asked to re-check a folder).

        Errors stay hidden from lookups until the deletion is committed.

        :param str prefix: absolute directory (or archive) path
        """
        base = prefix.rstrip('/') + '/'
        with self._lock:
            for key in [k for k in self._transient if k.startswith(base)]:
                del self._transient[key]
            self._cleared[base] += 1

        def committed():
            with self._lock:
                self._cleared[base] -= 1
                self._cleared += collections.Counter()
        self._cache.clear_errors_under(prefix, committed)

    def stats(self):
        """Return counters for ``/api/stats`` (reads the database: call it off the event loop).

        :rtype: dict
        """
        with self._lock:
            recent = len(self._recent)
        return {'recent_tiles': recent, 'db_bytes': self._cache.size(), 'evictions': self._cache.evictions,
                'failed_batches': self._cache.failed_batches}
