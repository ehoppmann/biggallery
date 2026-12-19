"""Filesystem layer: root canonicalisation, symlink-safe opens, directory scans and source reads.

Everything here is synchronous and safe to import in worker processes. Paths below the root are handled as
tuples of components and opened one component at a time with ``O_NOFOLLOW`` relative to the parent
directory descriptor, so a symlink anywhere below the root is never followed, even if the tree changes after
it was listed.
"""
import fcntl
import hashlib
import os
import stat
from typing import NamedTuple

from biggallery.config import ARCHIVE_EXTS, IMAGE_EXTS, JPEG_EXTS, JUNK_NAMES, SCAN_PROGRESS_EVERY

KIND_DIR = 'd'
KIND_ZIP = 'z'
KIND_IMAGE = 'i'
KIND_NESTED = 'n'
CONTAINER_KINDS = frozenset({KIND_DIR, KIND_ZIP, KIND_NESTED})
OPENABLE_KINDS = frozenset({KIND_DIR, KIND_ZIP})

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class Location(NamedTuple):
    """A browsable container below the root.

    ``rel`` names the directory (or, for a zip, the archive file) relative to the root. ``inner`` is None for
    real directories and the directory path inside the archive for zips (``()`` is the archive root).
    """

    rel: tuple
    inner: tuple | None = None


class FileSource(NamedTuple):
    """A regular file below ``root``."""

    dev: int
    root: str
    rel: tuple


def canonical_root(path):
    """Resolve ``path`` to an absolute directory path with symlinks resolved and on-disk letter case.

    :param str path: user-supplied root
    :return: canonical absolute path
    :rtype: str
    """
    real = os.path.realpath(path)
    fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if hasattr(fcntl, 'F_GETPATH'):
            buf = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(os.pathconf(real, 'PC_PATH_MAX')))
            return os.fsdecode(buf.split(b'\0', 1)[0])
        return real
    finally:
        os.close(fd)


def abs_path(root, rel):
    """Join ``root`` and relative components into an absolute path string.

    :param str root: canonical root
    :param tuple rel: path components below the root
    :return: absolute path
    :rtype: str
    """
    return os.path.join(root, *rel) if rel else root


def location_id(root, loc):
    """Return the opaque, deterministic id of a location.

    :param str root: canonical root
    :param Location loc: location below the root
    :return: 32 hex characters
    :rtype: str
    """
    h = hashlib.blake2b(digest_size=16)
    h.update(os.fsencode(abs_path(root, loc.rel)))
    if loc.inner is not None:
        h.update(b'\0zip\0')
        h.update('/'.join(loc.inner).encode('utf-8', 'surrogateescape'))
    return h.hexdigest()


def display_name(name):
    """Return ``name`` with undecodable bytes replaced by U+FFFD, safe for JSON and the browser.

    :param str name: file name as returned by the OS (may contain surrogate escapes)
    :return: printable name
    :rtype: str
    """
    return name.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')


def _check_component(name):
    if not name or name in ('.', '..') or '/' in name or name.startswith('.'):
        raise PermissionError(f'invalid path component: {display_name(name)!r}')


def open_below(root, rel, directory):
    """Open ``rel`` below ``root`` one component at a time without following symlinks.

    :param str root: canonical root
    :param tuple rel: path components below the root
    :param bool directory: open the final component as a directory rather than a regular file
    :return: an open file descriptor the caller must close
    :rtype: int
    """
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for i, name in enumerate(rel):
            _check_component(name)
            last = i == len(rel) - 1
            flags = _FILE_FLAGS if last and not directory else _DIR_FLAGS
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if not directory and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PermissionError(f'not a regular file: {display_name(rel[-1]) if rel else root}')
        return fd
    except BaseException:
        os.close(fd)
        raise


def classify(name, is_dir):
    """Classify a directory entry by name, or return None if it is not shown.

    :param str name: entry name
    :param bool is_dir: whether the entry is a directory
    :return: one of the KIND_* constants, or None
    :rtype: str | None
    """
    if name.startswith('.') or name in JUNK_NAMES:
        return None
    if is_dir:
        return KIND_DIR
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXTS:
        return KIND_IMAGE
    if ext in ARCHIVE_EXTS:
        return KIND_ZIP
    return None


def is_jpeg(name):
    """Return whether ``name`` has a JPEG extension.

    :param str name: file name
    :rtype: bool
    """
    return os.path.splitext(name)[1].lower() in JPEG_EXTS


def scan_dir(root, rel, progress=None):
    """List the shown entries of a directory below the root, unsorted.

    Symlinks, dot-names, macOS junk and unsupported files are skipped.

    :param str root: canonical root
    :param tuple rel: directory components below the root
    :param progress: optional ``progress(entries_seen)`` callback, called every few thousand entries
    :return: ``(st_dev, st_mtime_ns, [(name, kind), ...])``
    :rtype: tuple
    """
    fd = open_below(root, rel, directory=True)
    try:
        st = os.fstat(fd)
        entries = []
        seen = 0
        with os.scandir(fd) as it:
            for entry in it:
                seen += 1
                if progress is not None and seen % SCAN_PROGRESS_EVERY == 0:
                    progress(seen)
                if entry.name.startswith('.') or entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if not is_dir and not entry.is_file(follow_symlinks=False):
                    continue
                kind = classify(entry.name, is_dir)
                if kind is not None:
                    entries.append((entry.name, kind))
        return st.st_dev, st.st_mtime_ns, entries
    finally:
        os.close(fd)


def validators(sources):
    """Return each source's current validator (``(size, mtime_ns)`` for files), or None if it is gone.

    :param list sources: source descriptors
    :rtype: list
    """
    out = []
    for src in sources:
        try:
            st = os.stat(abs_path(src.root, src.rel), follow_symlinks=False)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return out


def media_type(head):
    """Return the image MIME type indicated by a file's first bytes (application/octet-stream if unknown).

    :param bytes head: at least the first 12 bytes
    :return: the MIME type
    :rtype: str
    """
    if head.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if head[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'image/webp'
    if head[4:8] == b'ftyp' and head[8:12] in (b'avif', b'avis'):
        return 'image/avif'
    return 'application/octet-stream'


def open_source(src):
    """Open a file source for reading without following symlinks.

    :param FileSource src: the source
    :return: an open file descriptor the caller must close
    :rtype: int
    """
    return open_below(src.root, src.rel, directory=False)


def source_key(src):
    """Return the cache key of a source (its absolute path; zip members add the member name).

    :param FileSource src: the source
    :return: key string
    :rtype: str
    """
    return abs_path(src.root, src.rel)
