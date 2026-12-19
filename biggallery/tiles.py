"""The thumbnail store: lookups, storage, error bookkeeping and decoding stored tiles to raw RGBA."""
import collections
import io
import threading
import time
from typing import NamedTuple

from PIL import Image

from biggallery.config import TRANSIENT_ERROR_TTL_S
from biggallery.jobs import FMT_WEBP, ORIGIN_EXIF, ORIGIN_FULL
from biggallery.protocol import RECORD

FMT_ERROR = 2
_TRANSIENT_LIMIT = 2


class Record(NamedTuple):
    """A stored tile (``fmt`` FMT_RAW / FMT_WEBP) or a cached error (``fmt`` FMT_ERROR, empty data).

    ``origin`` is ORIGIN_FULL or ORIGIN_EXIF (pixels from the embedded preview).
    """

    width: int
    height: int
    fmt: int
    data: bytes
    origin: str = ORIGIN_FULL

    @property
    def wire_size(self):
        """Bytes this record occupies in a frame once decoded to RGBA (header included).

        :rtype: int
        """
        return RECORD.size + self.width * self.height * 4


ERROR_RECORD = Record(0, 0, FMT_ERROR, b'')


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
    """In-memory tile store bounded by bytes, with deterministic and transient error tracking.

    Keys are ``(source_key, tier)``. Thread-safe: lookups run on the cpu pool.

    :param int max_bytes: approximate cap on stored tile bytes
    """

    def __init__(self, max_bytes):
        self._max_bytes = max_bytes
        self._bytes = 0
        self._tiles = collections.OrderedDict()
        self._errors = {}
        self._transient = {}
        self._lock = threading.Lock()

    def lookup(self, keys):
        """Look up tiles.

        :param list[tuple] keys: ``(source_key, tier)`` pairs
        :return: a Record, ERROR_RECORD for a cached error, or None for a miss, per key
        :rtype: list
        """
        out = []
        with self._lock:
            for key in keys:
                rec = self._tiles.get(key)
                if rec is not None:
                    self._tiles.move_to_end(key)
                elif key[0] in self._errors:
                    rec = ERROR_RECORD
                out.append(rec)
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
                self._errors.pop(source_key, None)
                self._transient.pop(source_key, None)
            for tile in tiles:
                key = (source_key, tile.tier)
                old = self._tiles.get(key)
                if old is not None:
                    if origin == ORIGIN_EXIF and old.origin == ORIGIN_FULL:
                        continue
                    del self._tiles[key]
                    self._bytes -= len(old.data)
                self._tiles[key] = Record(tile.width, tile.height, tile.fmt, tile.stored, origin)
                self._bytes += len(tile.stored)
            while self._bytes > self._max_bytes and self._tiles:
                _, old = self._tiles.popitem(last=False)
                self._bytes -= len(old.data)

    def put_error(self, source_key, validator, transient, device_healthy=True):
        """Record a failed job.

        Deterministic errors are cached until the source changes. Transient errors (I/O, timeout, crash) are
        remembered for a TTL; after the second one with the same validator on a healthy device the error is
        treated as deterministic.

        :param str source_key: source key
        :param tuple validator: validator if known, else None
        :param bool transient: whether the failure may succeed on retry
        :param bool device_healthy: whether other work on the device was completing at the time
        :return: True if the error is now cached as deterministic
        :rtype: bool
        """
        with self._lock:
            if not transient:
                self._errors[source_key] = validator
                return True
            prev = self._transient.get(source_key)
            count = 1
            if prev is not None and prev[0] == validator and device_healthy:
                count = prev[1] + 1
            if count >= _TRANSIENT_LIMIT:
                self._errors[source_key] = validator
                self._transient.pop(source_key, None)
                return True
            self._transient[source_key] = (validator, count, time.monotonic())
            return False

    def clear_errors(self, source_keys):
        """Forget cached errors for ``source_keys`` (the user pressed re-check).

        :param iterable source_keys: source keys
        """
        with self._lock:
            for key in source_keys:
                self._errors.pop(key, None)
                self._transient.pop(key, None)

    def stats(self):
        """Return counters for ``/api/stats``.

        :rtype: dict
        """
        with self._lock:
            return {'tiles': len(self._tiles), 'bytes': self._bytes, 'errors': len(self._errors)}
