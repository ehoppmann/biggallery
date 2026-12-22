"""Constants and runtime settings."""
import dataclasses
import os

TIERS = (8, 16, 32, 64, 128, 256, 512)
RAW_STORAGE_MAX_TIER = 32
EXIF_MAX_TIER = 64
MAX_SOURCE_PIXELS = 300_000_000

JPEG_EXTS = frozenset({'.jpg', '.jpeg', '.jpe', '.jfif'})
IMAGE_EXTS = JPEG_EXTS | {'.png', '.gif', '.webp', '.avif'}
ARCHIVE_EXTS = frozenset({'.zip', '.cbz'})
JUNK_NAMES = frozenset({'__MACOSX', 'Thumbs.db', 'desktop.ini'})

PROTOCOL_VERSION = 1
FRAME_MAX_BYTES = 4 * 1024 * 1024
CREDIT_BYTES = 4 * FRAME_MAX_BYTES
READY_BUFFER_BYTES = 2 * CREDIT_BYTES

JOB_DEADLINE_S = 60.0
WORKER_NICE = 5
IO_THREADS = 32
CPU_THREADS = 8
DECODE_SPLIT = CPU_THREADS // 2
IO_PERMITS_PER_DEVICE = 8
IO_STUCK_AFTER_S = 10.0
TRANSIENT_ERROR_TTL_S = 60.0

DEFAULT_CACHE_MAX = 20 * 1024 ** 3
DEFAULT_LOOKAHEAD_SCREENS = 1.0
DEFAULT_NAMES_FROM = 120
DEFAULT_PORT = 8765
LISTING_MEMORY_BYTES = 512 * 1024 * 1024
RECENT_TILES_BYTES = 64 * 1024 * 1024
SCAN_PROGRESS_EVERY = 5000
VALIDATE_BATCH = 256
FILE_CHUNK_BYTES = 1024 * 1024
MAX_MEMBER_BYTES = 256 * 1024 * 1024
ZIP_MEMO_MEMBERS = 2_000_000
PREVIEW_SCANS = 8
PREVIEW_SLOTS = 4
PREVIEW_SUBFOLDERS = 16
PREVIEW_MEMO_ENTRIES = 10_000


@dataclasses.dataclass(frozen=True)
class Settings:
    """Runtime settings resolved from the command line.

    :param str root: canonical absolute path of the browse root
    :param str cache_dir: directory holding the SQLite cache
    :param int cache_max: cache size cap in bytes
    :param float lookahead_screens: screens of look-ahead above and below the viewport
    :param int names_from: cell size (CSS px) from which file names are shown under thumbnails
    :param int workers: number of thumbnail worker processes
    :param tuple listen: ``(ip, port)`` to listen on, or None for the first free port on 127.0.0.1
    """

    root: str
    cache_dir: str
    cache_max: int = DEFAULT_CACHE_MAX
    lookahead_screens: float = DEFAULT_LOOKAHEAD_SCREENS
    names_from: int = DEFAULT_NAMES_FROM
    workers: int = dataclasses.field(default_factory=lambda: os.cpu_count() or 4)
    listen: tuple | None = None
