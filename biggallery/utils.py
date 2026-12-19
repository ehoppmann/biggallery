"""Generic helpers: natural sort keys, content hashes, byte-size parsing."""
import bisect
import errno
import hashlib
import re
import socket
import unicodedata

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


def center_out_sorted(values, center):
    """Yield the items of a sorted sequence ordered by distance from ``center`` (ties: the larger first).

    :param list values: ascending numbers
    :param center: reference value
    """
    right = bisect.bisect_left(values, center)
    left = right - 1
    while left >= 0 or right < len(values):
        if right < len(values) and (left < 0 or values[right] - center <= center - values[left]):
            yield values[right]
            right += 1
        else:
            yield values[left]
            left -= 1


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
