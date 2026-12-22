"""Generic helpers: natural sort keys, content hashes, byte-size parsing, HTTP download names, per-user directories."""
import bisect
import errno
import hashlib
import ipaddress
import math
import os
import re
import socket
import struct
import sys
import unicodedata
import urllib.parse

_DIGITS = re.compile(r'[0-9]+')
_SIZE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*$', re.IGNORECASE)
_SIZE_UNITS = {'': 1, 'K': 1024, 'M': 1024 ** 2, 'G': 1024 ** 3, 'T': 1024 ** 4}


def _encode_number(match):
    digits = match.group(0).lstrip('0') or '0'
    return f'{len(digits):03d}{digits}'


def natural_sort_key(name):
    """Return a flat string key that sorts names naturally and case-insensitively.

    ASCII digit runs compare by numeric value (``img2`` < ``img10``, ``007`` == ``7``); text compares after
    NFC normalisation and case folding. Ties fall back to the raw name so the order is total.

    :param str name: file name
    :return: sort key; plain string comparison gives natural order
    :rtype: str
    """
    text = unicodedata.normalize('NFC', name).casefold()
    return f'{_DIGITS.sub(_encode_number, text)}\0{name}'


def content_hash(data):
    """Return a short stable hex digest of ``data``.

    :param bytes data: content to hash
    :return: 16 hex characters (blake2b-64)
    :rtype: str
    """
    return hashlib.blake2b(data, digest_size=8).hexdigest()


def parse_size(text):
    """Parse a human byte size such as ``10G``, ``512MiB`` or ``1048576``.

    :param str text: size with an optional K/M/G/T binary unit
    :return: number of bytes
    :rtype: int
    """
    match = _SIZE.match(text)
    if not match:
        raise ValueError(f'not a size: {text!r}')
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2).upper()])


def at_least(kind, minimum=0):
    """Return a parser that converts text with ``kind`` and accepts only finite values of at least ``minimum``.

    :param kind: ``int`` or ``float``
    :param minimum: smallest accepted value
    :return: ``parse(text)``, raising ValueError for anything else
    :rtype: callable
    """
    noun = 'whole number' if kind is int else 'number'

    def parse(text):
        try:
            value = kind(text)
        except ValueError:
            raise ValueError(f'not a {noun}: {text!r}') from None
        if not math.isfinite(value) or value < minimum:
            raise ValueError(f'must be a {noun} of at least {minimum}: {text!r}')
        return value
    return parse


def content_disposition(name):
    """Return a ``Content-Disposition`` value asking the browser to save a download as ``name`` (RFC 6266).

    The exact name goes in ``filename*`` (UTF-8, percent-encoded); ``filename`` carries an ASCII fallback with
    quotes, backslashes, percent signs and control characters replaced.

    :param str name: file name (must be encodable as UTF-8)
    :return: header value
    :rtype: str
    """
    fallback = ''.join(ch if ' ' <= ch <= '~' and ch not in '"\\%' else '_' for ch in name)
    encoded = urllib.parse.quote(name, safe='')
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{encoded}'


def forward_from(values, start):
    """Yield the items of an ascending sequence from the first one at or after ``start`` to the end, then the ones
    before it: one pass forward, wrapping around once.

    :param list values: ascending numbers
    :param start: where to begin
    """
    split = bisect.bisect_left(values, start)
    yield from values[split:]
    yield from values[:split]


def bitmap_indices(bitmap, start, lo, hi):
    """Return the positions of set bits (LSB first) in ``bitmap`` as indices ``start + bit``, within ``[lo, hi)``.

    Zero bytes are skipped, so sparse bitmaps over large ranges cost little.

    :param bytes bitmap: the bitmap
    :param int start: index of bit 0
    :param int lo: lowest index to return
    :param int hi: end of the range to return (exclusive)
    :return: ascending indices
    :rtype: list[int]
    """
    out = []
    first = max(0, (lo - start) >> 3)
    last = min(len(bitmap), ((hi - start) >> 3) + 1)
    for byte_index in range(first, last):
        byte = bitmap[byte_index]
        if not byte:
            continue
        base = start + (byte_index << 3)
        for bit in range(8):
            if byte & (1 << bit) and lo <= base + bit < hi:
                out.append(base + bit)
    return out


def parse_address(text):
    """Parse an IPv4 address and port such as ``0.0.0.0:20000``.

    :param str text: ``ip:port``
    :return: ``(ip, port)``
    :rtype: tuple[str, int]
    """
    ip, _, port = text.rpartition(':')
    try:
        ipaddress.IPv4Address(ip)
        if re.fullmatch('[0-9]{1,5}', port) and int(port) <= 65535:
            return ip, int(port)
    except ValueError:
        pass
    raise ValueError(f'not an IPv4 address and port such as 0.0.0.0:20000: {text!r}')


def bind_address(ip, port):
    """Bind a listening socket on exactly ``ip`` and ``port``.

    :param str ip: IPv4 address; ``0.0.0.0`` for every interface
    :param int port: port
    :return: the bound socket
    :rtype: socket.socket
    :raises OSError: if the address is not available
    """
    # macOS lets 0.0.0.0 share a port with a server on 127.0.0.1, which then still gets every local connection.
    with socket.socket() as probe:
        if ip == '0.0.0.0' and probe.connect_ex(('127.0.0.1', port)) == 0:
            raise OSError(errno.EADDRINUSE, f'another server is already listening on 127.0.0.1:{port}')
    return socket.create_server((ip, port))


def bind_free_port(preferred, attempts=50):
    """Bind a listening socket on 127.0.0.1, trying ``preferred`` and the following ports.

    :param int preferred: first port to try
    :param int attempts: how many consecutive ports to try
    :return: the bound socket
    :rtype: socket.socket
    """
    for port in range(preferred, preferred + attempts):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(('127.0.0.1', port))
        except OSError as exc:
            sock.close()
            if exc.errno != errno.EADDRINUSE:
                raise
            continue
        sock.listen(128)
        return sock
    raise OSError(errno.EADDRINUSE, f'no free port in {preferred}-{preferred + attempts - 1}')


_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})
_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD8)})


def _tiff_ifd(tiff, offset, bo):
    # Return ([(tag, type, count, value_field_offset)], next_ifd_offset), stopping at the first entry out of range.
    if offset + 2 > len(tiff):
        return [], 0
    count = struct.unpack_from(f'{bo}H', tiff, offset)[0]
    entries = []
    for i in range(min(count, 512)):
        entry = offset + 2 + 12 * i
        if entry + 12 > len(tiff):
            return entries, 0
        tag, typ, n = struct.unpack_from(f'{bo}HHI', tiff, entry)
        entries.append((tag, typ, n, entry + 8))
    pos = offset + 2 + 12 * count
    return entries, struct.unpack_from(f'{bo}I', tiff, pos)[0] if pos + 4 <= len(tiff) else 0


def parse_exif(tiff):
    """Read the orientation and the IFD1 JPEG thumbnail location from a TIFF-structured EXIF block.

    :param bytes tiff: EXIF payload after the ``Exif\\0\\0`` header
    :return: ``(orientation, thumb_offset, thumb_length)``; offsets are relative to ``tiff`` and None if absent
    :rtype: tuple
    """
    if len(tiff) < 8 or tiff[:2] not in (b'II', b'MM'):
        return 1, None, None
    bo = '<' if tiff[:2] == b'II' else '>'
    if struct.unpack_from(f'{bo}H', tiff, 2)[0] != 42:
        return 1, None, None
    ifd0 = struct.unpack_from(f'{bo}I', tiff, 4)[0]
    orientation = 1
    entries, ifd1 = _tiff_ifd(tiff, ifd0, bo)
    for tag, typ, n, value in entries:
        if tag == 0x0112 and typ == 3 and n == 1:
            orientation = struct.unpack_from(f'{bo}H', tiff, value)[0]
    thumb_offset = thumb_length = None
    if ifd1:
        for tag, typ, n, value in _tiff_ifd(tiff, ifd1, bo)[0]:
            if tag in (0x0201, 0x0202) and typ in (3, 4) and n == 1:
                number = struct.unpack_from(f'{bo}I' if typ == 4 else f'{bo}H', tiff, value)[0]
                if tag == 0x0201:
                    thumb_offset = number
                else:
                    thumb_length = number
    if thumb_offset is None or not thumb_length or thumb_offset + thumb_length > len(tiff):
        thumb_offset = thumb_length = None
    return orientation if 1 <= orientation <= 8 else 1, thumb_offset, thumb_length


def jpeg_info(read):
    """Walk a JPEG's marker segments up to its frame header without reading the compressed data.

    :param read: ``read(offset, size) -> bytes`` (e.g. ``os.pread`` on a descriptor)
    :return: ``{'width', 'height', 'orientation', 'thumbnail'}`` with the EXIF thumbnail's bytes (or None),
        or None if this is not a JPEG or no frame header was found
    :rtype: dict | None
    """
    if read(0, 2) != b'\xff\xd8':
        return None
    pos, orientation, thumbnail, seen_exif = 2, 1, None, False
    for _ in range(256):
        head = read(pos, 4)
        if len(head) < 2 or head[0] != 0xFF:
            return None
        marker = head[1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in _STANDALONE_MARKERS:
            pos += 2
            continue
        if len(head) < 4 or marker in (0xD9, 0xDA):
            return None
        length = struct.unpack_from('>H', head, 2)[0]
        if length < 2:
            return None
        if marker == 0xE1 and not seen_exif and read(pos + 4, 6) == b'Exif\0\0':
            seen_exif = True
            data = read(pos + 4, length - 2)
            orientation, offset, size = parse_exif(data[6:])
            if offset is not None:
                thumbnail = data[6 + offset:6 + offset + size]
        elif marker in _SOF_MARKERS:
            frame = read(pos + 4, 5)
            if len(frame) < 5:
                return None
            height, width = struct.unpack_from('>HH', frame, 1)
            return {'width': width, 'height': height, 'orientation': orientation, 'thumbnail': thumbnail}
        pos += 2 + length
    return None


def user_dirs():
    """Return the per-user base directories for configuration and caches.

    On macOS these are ``~/Library/Preferences`` and ``~/Library/Caches``. Elsewhere they follow the XDG Base
    Directory spec: ``$XDG_CONFIG_HOME`` and ``$XDG_CACHE_HOME`` when set to absolute paths, else ``~/.config`` and
    ``~/.cache``.

    :return: ``(config_home, cache_home)``
    :rtype: tuple[str, str]
    """
    if sys.platform == 'darwin':
        return os.path.expanduser('~/Library/Preferences'), os.path.expanduser('~/Library/Caches')
    return _xdg_dir('XDG_CONFIG_HOME', '~/.config'), _xdg_dir('XDG_CACHE_HOME', '~/.cache')


def _xdg_dir(variable, default):
    path = os.environ.get(variable, '')
    return path if os.path.isabs(path) else os.path.expanduser(default)
