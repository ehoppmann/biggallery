"""Job and result types shared by the server process and the workers (no image libraries imported here)."""
from typing import NamedTuple

from biggallery import vfs

FMT_RAW = 0
FMT_WEBP = 1

ERR_DECODE = 'decode'
ERR_IO = 'io'
ERR_TIMEOUT = 'timeout'
ERR_CRASH = 'crash'


class Tile(NamedTuple):
    """One tier of one image: raw RGBA to send now and the bytes to store."""

    tier: int
    width: int
    height: int
    rgba: bytes
    fmt: int
    stored: bytes


class JobError(NamedTuple):
    """A failed job. ``kind`` ERR_DECODE is deterministic (cacheable); the others are transient."""

    kind: str
    message: str
    validator: tuple | None = None

    @property
    def transient(self):
        """Whether a retry may succeed (I/O trouble, timeouts, crashes).

        :rtype: bool
        """
        return self.kind != ERR_DECODE


class ThumbJob(NamedTuple):
    """Make tiers up to ``max_tier`` for ``source``."""

    source: vfs.FileSource
    max_tier: int


class ThumbResult(NamedTuple):
    """Tiles for every tier <= the requested one, largest first, with the source's validator."""

    validator: tuple
    tiles: list
