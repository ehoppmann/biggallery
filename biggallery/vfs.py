"""Filesystem layer: root canonicalisation, symlink-safe opens, directory scans and source reads.

Everything here is synchronous and safe to import in worker processes. Paths below the root are handled as
tuples of components and opened one component at a time with ``O_NOFOLLOW`` relative to the parent
directory descriptor, so a symlink anywhere below the root is never followed, even if the tree changes after
it was listed.
"""
import collections
import errno
import fcntl
import hashlib
import os
import stat
import struct
import threading
import zipfile
import zlib
from typing import NamedTuple

from biggallery.config import (ARCHIVE_EXTS, IMAGE_EXTS, JPEG_EXTS, JUNK_NAMES, MAX_MEMBER_BYTES, SCAN_PROGRESS_EVERY,
                               ZIP_MEMO_MEMBERS)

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


class Member(NamedTuple):
    """Where a zip member's data lives (from the central directory)."""

    name: str
    offset: int
    csize: int
    usize: int
    method: int
    crc: int
    flags: int


class ZipSource(NamedTuple):
    """A member of the zip archive at ``rel`` below ``root``."""

    dev: int
    root: str
    rel: tuple
    member: Member


class SourceError(ValueError):
    """A source that can never be read as an image (encrypted, unsupported or corrupt member, ...)."""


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


def _gone(exc):
    return isinstance(exc, (FileNotFoundError, NotADirectoryError, PermissionError)) or exc.errno == errno.ELOOP


def _stamp_of(st, directory):
    return (st.st_mtime_ns,) if directory else (st.st_size, st.st_mtime_ns)


def stamps(root, rel, directory, children=()):
    """Return the stamps of ``rel`` and of entries directly inside it, from one walk down from the root.

    A stamp is what changes when a directory's entries or a file's contents change: ``(mtime_ns,)`` for a
    directory, ``(size, mtime_ns)`` for a file, or None if it is gone, not accessible or a symlink.

    :param str root: canonical root
    :param tuple rel: path below the root
    :param bool directory: whether ``rel`` names a directory (else a file, e.g. an archive)
    :param children: ``(name, is_directory)`` pairs of entries of the directory ``rel``
    :return: ``(stamp, [stamp per child])``
    :rtype: tuple
    :raises OSError: for errors other than a missing or inaccessible path (e.g. I/O errors on a failing share)
    """
    try:
        fd = open_below(root, rel, directory=directory)
    except OSError as exc:
        if _gone(exc):
            return None, [None] * len(children)
        raise
    try:
        inside = []
        for name, is_dir in children:
            try:
                _check_component(name)
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError as exc:
                if not _gone(exc):
                    raise
                inside.append(None)
                continue
            inside.append(None if stat.S_ISLNK(st.st_mode) else _stamp_of(st, is_dir))
        return _stamp_of(os.fstat(fd), directory), inside
    finally:
        os.close(fd)


def stamp(root, rel, directory):
    """Return the stamp of ``rel`` (see :func:`stamps`).

    :param str root: canonical root
    :param tuple rel: path below the root
    :param bool directory: whether ``rel`` names a directory
    :rtype: tuple | None
    """
    return stamps(root, rel, directory)[0]


def validator_of(src):
    """Return the validator a tile made from ``src`` now is stored with.

    :param src: a FileSource or ZipSource (whose validator comes from the listing that produced it)
    :return: ``(size, mtime_ns)`` for files, ``(crc, size)`` for zip members
    :rtype: tuple
    """
    if isinstance(src, ZipSource):
        return src.member.crc, src.member.usize
    st = os.stat(abs_path(src.root, src.rel), follow_symlinks=False)
    return st.st_size, st.st_mtime_ns


def validators(sources):
    """Return each source's current validator, or None if it is gone (zip members: from the current archive).

    :param list sources: source descriptors
    :rtype: list
    """
    out = []
    archives = {}
    for src in sources:
        try:
            if isinstance(src, ZipSource):
                if src.rel not in archives:
                    archives[src.rel] = {}
                    archives[src.rel] = zip_tree(src.root, src.rel).members
                member = archives[src.rel].get(src.member.name)
                out.append(None if member is None else (member.crc, member.usize))
            else:
                out.append(validator_of(src))
        except (OSError, SourceError):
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
    """Return the cache key of a source: its absolute path, plus ``/member`` for zip members.

    :param src: a FileSource or ZipSource
    :return: key string
    :rtype: str
    """
    path = abs_path(src.root, src.rel)
    return f'{path}/{src.member.name}' if isinstance(src, ZipSource) else path


def _member_path(name):
    parts = name.rstrip('/').split('/')
    if name.startswith('/') or any(p in ('', '.', '..') or p.startswith('.') or p in JUNK_NAMES for p in parts):
        return None
    return parts


def _parse_zip(fd):
    tree = collections.defaultdict(dict)
    with os.fdopen(os.dup(fd), 'rb') as fp, zipfile.ZipFile(fp) as archive:
        infos = archive.infolist()
    for info in infos:
        parts = _member_path(info.filename)
        if parts is None:
            continue
        for depth in range(1, len(parts) if not info.is_dir() else len(parts) + 1):
            tree[tuple(parts[:depth - 1])].setdefault(parts[depth - 1], (KIND_DIR, None))
            tree.setdefault(tuple(parts[:depth]), {})
        if info.is_dir():
            continue
        kind = classify(parts[-1], is_dir=False)
        if kind is None:
            continue
        if kind == KIND_ZIP:
            kind = KIND_NESTED
        member = Member(info.filename, info.header_offset, info.compress_size, info.file_size, info.compress_type,
                        info.CRC, info.flag_bits)
        tree[tuple(parts[:-1])].setdefault(parts[-1], (kind, member))
    tree.setdefault((), {})
    folders = {d: [(name, kind, member) for name, (kind, member) in entries.items()] for d, entries in tree.items()}
    return folders, {m.name: m for entries in folders.values() for _, _, m in entries if m is not None}


class ZipTree(NamedTuple):
    """A parsed archive: entries per folder, and members by name."""

    dev: int
    validator: tuple
    folders: dict
    members: dict

    def folder(self, inner):
        """Return the ``(name, kind, member)`` entries of the archive's folder ``inner``.

        :param tuple inner: folder path inside the archive (``()`` for its root)
        :rtype: list
        :raises FileNotFoundError: if the archive has no such folder
        """
        entries = self.folders.get(inner)
        if entries is None:
            raise FileNotFoundError(f'no folder {"/".join(inner)} in the archive')
        return entries


_zip_memo = collections.OrderedDict()
_zip_memo_members = 0
_zip_lock = threading.Lock()


def zip_tree(root, rel):
    """Parse (or reuse) the member tree of the archive at ``rel``.

    :param str root: canonical root
    :param tuple rel: archive path below the root
    :return: the parsed archive
    :rtype: ZipTree
    :raises SourceError: if the file is not a readable zip archive
    """
    global _zip_memo_members
    fd = open_below(root, rel, directory=False)
    try:
        st = os.fstat(fd)
        identity = (abs_path(root, rel), st.st_size, st.st_mtime_ns)
        with _zip_lock:
            parsed = _zip_memo.get(identity)
            if parsed is not None:
                _zip_memo.move_to_end(identity)
        if parsed is None:
            try:
                parsed = _parse_zip(fd)
            except OSError:
                raise
            except Exception as exc:  # zipfile raises many types (BadZipFile, NotImplementedError, ...)
                raise SourceError(f'not a readable zip archive: {exc}') from exc
            with _zip_lock:
                _zip_memo[identity] = parsed
                _zip_memo_members += len(parsed[1])
                while _zip_memo_members > ZIP_MEMO_MEMBERS and len(_zip_memo) > 1:
                    _zip_memo_members -= len(_zip_memo.popitem(last=False)[1][1])
        return ZipTree(st.st_dev, (st.st_size, st.st_mtime_ns), *parsed)
    finally:
        os.close(fd)


class MemberReader:
    """Reads a zip member in chunks (stored or deflated), verifying its size and CRC at the end.

    :param ZipSource src: the member
    :raises SourceError: for encrypted, unsupported, oversized or misplaced members, or a bad local header
    """

    def __init__(self, src):
        m = src.member
        if m.flags & 1:
            raise SourceError('encrypted zip member')
        if m.method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise SourceError(f'unsupported zip compression method {m.method}')
        if m.usize > MAX_MEMBER_BYTES or m.csize > MAX_MEMBER_BYTES or m.offset < 0:
            raise SourceError('zip member too large or misplaced')
        self._member = m
        self._fd = open_below(src.root, src.rel, directory=False)
        try:
            header = os.pread(self._fd, 30, m.offset)
            if len(header) < 30 or header[:4] != b'PK\x03\x04':
                raise SourceError('bad zip local header')
            name_len, extra_len = struct.unpack_from('<HH', header, 26)
        except BaseException:
            self.close()
            raise
        self._pos = m.offset + 30 + name_len + extra_len
        self._left = m.csize
        self._inflate = zlib.decompressobj(-15) if m.method == zipfile.ZIP_DEFLATED else None
        self._crc = 0
        self._out = 0
        self._done = False

    def read(self, size):
        """Return the next chunk of uncompressed data (b'' at the end).

        :param int size: compressed bytes to read at most
        :return: data
        :rtype: bytes
        :raises SourceError: if the data is truncated, corrupt, or fails the size/CRC check
        """
        if self._fd is None or self._done:
            self.close()
            return b''
        raw = b''
        if self._left:
            raw = os.pread(self._fd, min(size, self._left), self._pos)
            if not raw:
                raise SourceError('truncated zip member')
            self._pos += len(raw)
            self._left -= len(raw)
        try:
            data = raw if self._inflate is None else self._inflate.decompress(raw, self._member.usize - self._out + 1)
            if not self._left and self._inflate is not None:
                data += self._inflate.flush()
        except zlib.error as exc:
            raise SourceError(f'corrupt zip member: {exc}') from exc
        self._out += len(data)
        self._crc = zlib.crc32(data, self._crc)
        self._done = not self._left
        if self._out > self._member.usize:
            raise SourceError('zip member is larger than its directory entry says')
        if self._done and (self._out, self._crc) != (self._member.usize, self._member.crc):
            raise SourceError('zip member fails its size or CRC check')
        return data

    def close(self):
        """Release the archive's descriptor."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


def read_member(src):
    """Read and verify a whole zip member.

    :param ZipSource src: the member
    :return: the uncompressed data
    :rtype: bytes
    :raises SourceError: for encrypted, unsupported, oversized or corrupt members
    """
    reader = MemberReader(src)
    try:
        chunks = []
        while chunk := reader.read(1 << 20):
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        reader.close()


def source_name(src):
    """Return the file name of a source (the member's base name for zip members).

    :param src: a FileSource or ZipSource
    :return: the name
    :rtype: str
    """
    return src.member.name.rsplit('/', 1)[-1] if isinstance(src, ZipSource) else src.rel[-1]
