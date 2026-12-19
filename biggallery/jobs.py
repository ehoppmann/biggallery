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


SOURCE_FULL = 'full'
SOURCE_EXIF = 'exif'


class ThumbJob(NamedTuple):
    """Make tiers up to ``max_tier`` for ``source``.

    Tiers up to EXIF_MAX_TIER come from the embedded EXIF preview when there is one. With ``exif_only`` the job
    never decodes the full image: it returns no tiles if there is no usable preview.
    """

    source: vfs.FileSource
    max_tier: int
    exif_only: bool = False


class ThumbResult(NamedTuple):
    """Tiles for every tier <= the requested one, largest first, with the source's validator.

    ``source`` says whether the pixels came from the full image or the EXIF preview.
    """

    validator: tuple
    tiles: list
    source: str = SOURCE_FULL
