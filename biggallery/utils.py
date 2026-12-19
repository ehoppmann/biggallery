"""Generic helpers: natural sort keys, content hashes, byte-size parsing."""
import hashlib
import re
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
