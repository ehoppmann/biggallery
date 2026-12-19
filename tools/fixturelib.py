"""Helpers shared by the fixture generator and the tests: synthetic EXIF segments and labelled images."""
import struct

import pyvips

_TAG_ORIENTATION = 0x0112
_TAG_THUMB_OFFSET = 0x0201
_TAG_THUMB_LENGTH = 0x0202
_SHORT = 3
_LONG = 4


def build_exif_app1(orientation=None, thumbnail=None):
    """Build a JPEG APP1 Exif segment (little-endian TIFF) with an optional orientation and IFD1 thumbnail.

    :param int orientation: IFD0 Orientation value (1-8), or None to omit the tag
    :param bytes thumbnail: JPEG bytes stored as the IFD1 thumbnail, or None for no IFD1
    :return: the complete APP1 segment including its marker and length
    :rtype: bytes
    """
    ifd0_entries = []
    if orientation is not None:
        ifd0_entries.append(struct.pack('<HHIHH', _TAG_ORIENTATION, _SHORT, 1, orientation, 0))
    ifd0_offset = 8
    ifd0_size = 2 + 12 * len(ifd0_entries) + 4
    ifd1_offset = ifd0_offset + ifd0_size if thumbnail else 0
    tiff = bytearray(b'II*\x00' + struct.pack('<I', ifd0_offset))
    tiff += struct.pack('<H', len(ifd0_entries)) + b''.join(ifd0_entries) + struct.pack('<I', ifd1_offset)
    if thumbnail:
        thumb_offset = ifd1_offset + 2 + 12 * 2 + 4
        tiff += struct.pack('<H', 2)
        tiff += struct.pack('<HHII', _TAG_THUMB_OFFSET, _LONG, 1, thumb_offset)
        tiff += struct.pack('<HHII', _TAG_THUMB_LENGTH, _LONG, 1, len(thumbnail))
        tiff += struct.pack('<I', 0)
        tiff += thumbnail
    payload = b'Exif\x00\x00' + bytes(tiff)
    return b'\xff\xe1' + struct.pack('>H', len(payload) + 2) + payload


def insert_app1(jpeg, app1):
    """Return ``jpeg`` with ``app1`` inserted directly after the SOI marker.

    :param bytes jpeg: a JPEG file without an Exif segment
    :param bytes app1: segment from :func:`build_exif_app1`
    :return: the new JPEG bytes
    :rtype: bytes
    """
    assert jpeg[:2] == b'\xff\xd8'
    return jpeg[:2] + app1 + jpeg[2:]


def exif_thumbnail(image, size=(160, 120), stretch=False):
    """Make a camera-style EXIF thumbnail of ``image`` (stored orientation).

    :param pyvips.Image image: the full image as stored
    :param tuple size: thumbnail canvas size
    :param bool stretch: resample to fill the canvas instead of letterboxing with black bars
    :return: JPEG bytes
    :rtype: bytes
    """
    w, h = size
    if stretch:
        thumb = image.resize(w / image.width, vscale=h / image.height)
    else:
        scale = min(w / image.width, h / image.height)
        small = image.resize(scale)
        thumb = small.embed((w - small.width) // 2, (h - small.height) // 2, w, h, extend='black')
    return thumb.jpegsave_buffer(Q=75, keep='none')


class DigitStamper:
    """Draws decimal numbers onto images quickly by composing pre-rendered digit glyphs."""

    def __init__(self, dpi=150):
        self._glyphs = [pyvips.Image.text(f'<b>{d}</b>', dpi=dpi) for d in '0123456789']
        self._height = max(g.height for g in self._glyphs)

    def stamp(self, image, number):
        """Return ``image`` with ``number`` drawn in white near its top-left corner.

        :param pyvips.Image image: 3-band sRGB image
        :param int number: the number to draw
        :return: the stamped image
        :rtype: pyvips.Image
        """
        glyphs = [self._glyphs[int(c)].gravity('centre', self._glyphs[int(c)].width, self._height)
                  for c in str(number)]
        mask = pyvips.Image.arrayjoin(glyphs, across=len(glyphs))
        mask = mask.embed(6, 6, image.width, image.height)
        return mask.ifthenelse([255, 255, 255], image, blend=True)
