"""Fixture builders shared by ``tools/make_fixture.py`` and the tests.

Synthetic EXIF segments (both byte orders, out-of-line values, Exif sub-IFD, IFD1 thumbnail), labelled
images, camera-style JPEGs, zip byte-patching for unsupported members, and the edge-case tree.
"""
import colorsys
import os
import shutil
import struct
import unicodedata
import zipfile

import pyvips

_SHORT, _LONG, _RATIONAL, _UNDEFINED = 3, 4, 5, 7
_TAG_ORIENTATION = 0x0112
_TAG_XRES = 0x011A
_TAG_COMPRESSION = 0x0103
_TAG_EXIF_IFD = 0x8769
_TAG_EXIF_VERSION = 0x9000
_TAG_THUMB_OFFSET = 0x0201
_TAG_THUMB_LENGTH = 0x0202
SHAPES = ((320, 240), (240, 320), (300, 300), (400, 150))


def _ifd_size(entries):
    data = sum(len(v) + len(v) % 2 for _, _, _, v in entries if len(v) > 4)
    return 2 + 12 * len(entries) + 4 + data


def _pack_ifd(bo, entries, offset, next_ifd):
    entries = sorted(entries)
    data_start = offset + 2 + 12 * len(entries) + 4
    head, data = bytearray(struct.pack(f'{bo}H', len(entries))), bytearray()
    for tag, typ, count, value in entries:
        if len(value) <= 4:
            field = value.ljust(4, b'\0')
        else:
            field = struct.pack(f'{bo}I', data_start + len(data))
            data += value + (b'\0' if len(value) % 2 else b'')
        head += struct.pack(f'{bo}HHI', tag, typ, count) + field
    head += struct.pack(f'{bo}I', next_ifd)
    return bytes(head + data)


def build_exif_app1(orientation=None, thumbnail=None, byteorder='<'):
    """Build a JPEG APP1 Exif segment like a camera's.

    IFD0 holds Orientation, an out-of-line XResolution RATIONAL and a pointer to an Exif sub-IFD; IFD1 holds
    Compression=6, XResolution and the JPEG thumbnail offset/length, followed by the thumbnail bytes.

    :param int orientation: IFD0 Orientation value (1-8), or None to omit the tag
    :param bytes thumbnail: JPEG bytes stored as the IFD1 thumbnail, or None for no IFD1
    :param str byteorder: ``'<'`` (Intel, ``II``) or ``'>'`` (Motorola, ``MM``)
    :return: the complete APP1 segment including its marker and length
    :rtype: bytes
    """
    if byteorder not in ('<', '>'):
        raise ValueError(f'byteorder must be < or >, not {byteorder!r}')
    bo = byteorder
    xres = (_TAG_XRES, _RATIONAL, 1, struct.pack(f'{bo}II', 72, 1))
    exif_entries = [(_TAG_EXIF_VERSION, _UNDEFINED, 4, b'0231')]
    ifd0_entries = [xres, (_TAG_EXIF_IFD, _LONG, 1, b'\0\0\0\0')]
    if orientation is not None:
        ifd0_entries.append((_TAG_ORIENTATION, _SHORT, 1, struct.pack(f'{bo}H', orientation)))
    ifd0_offset = 8
    exif_offset = ifd0_offset + _ifd_size(ifd0_entries)
    ifd1_offset = exif_offset + _ifd_size(exif_entries)
    ifd0_entries[1] = (_TAG_EXIF_IFD, _LONG, 1, struct.pack(f'{bo}I', exif_offset))
    tiff = bytearray(b'II*\0' if bo == '<' else b'MM\0*')
    tiff += struct.pack(f'{bo}I', ifd0_offset)
    tiff += _pack_ifd(bo, ifd0_entries, ifd0_offset, ifd1_offset if thumbnail else 0)
    tiff += _pack_ifd(bo, exif_entries, exif_offset, 0)
    if thumbnail:
        ifd1_entries = [(_TAG_COMPRESSION, _SHORT, 1, struct.pack(f'{bo}H', 6)), xres,
                        (_TAG_THUMB_OFFSET, _LONG, 1, b'\0\0\0\0'), (_TAG_THUMB_LENGTH, _LONG, 1, b'\0\0\0\0')]
        thumb_offset = ifd1_offset + _ifd_size(ifd1_entries)
        ifd1_entries[2] = (_TAG_THUMB_OFFSET, _LONG, 1, struct.pack(f'{bo}I', thumb_offset))
        ifd1_entries[3] = (_TAG_THUMB_LENGTH, _LONG, 1, struct.pack(f'{bo}I', len(thumbnail)))
        tiff += _pack_ifd(bo, ifd1_entries, ifd1_offset, 0)
        tiff += thumbnail
    payload = b'Exif\0\0' + bytes(tiff)
    return b'\xff\xe1' + struct.pack('>H', len(payload) + 2) + payload


def insert_app1(jpeg, app1):
    """Return ``jpeg`` with ``app1`` inserted directly after the SOI marker.

    :param bytes jpeg: a JPEG file without an Exif segment
    :param bytes app1: segment from :func:`build_exif_app1`
    :return: the new JPEG bytes
    :rtype: bytes
    """
    if jpeg[:2] != b'\xff\xd8':
        raise ValueError('not a JPEG')
    return jpeg[:2] + app1 + jpeg[2:]


def exif_thumbnail(image, stretch=False):
    """Make a 160x120 camera-style EXIF thumbnail of ``image`` in its stored orientation.

    :param pyvips.Image image: the full image as stored
    :param bool stretch: resample to fill the canvas instead of letterboxing with black bars
    :return: JPEG bytes
    :rtype: bytes
    """
    w, h = 160, 120
    if stretch:
        thumb = image.resize(w / image.width, vscale=h / image.height)
    else:
        small = image.resize(min(w / image.width, h / image.height))
        thumb = small.embed((w - small.width) // 2, (h - small.height) // 2, w, h, extend='black')
    return thumb.jpegsave_buffer(Q=75, keep='none')


def camera_jpeg(orientation, stretch_thumb=False, with_exif=True, byteorder='<', size=(6000, 4000)):
    """Make a camera-like JPEG (~9.5 MB at 24 MP) with optional EXIF orientation and thumbnail.

    :param int orientation: EXIF orientation, or None
    :param bool stretch_thumb: whether the embedded thumbnail is stretched instead of letterboxed
    :param bool with_exif: whether to add the APP1 Exif segment at all
    :param str byteorder: EXIF byte order
    :param tuple size: stored width and height
    :return: JPEG bytes
    :rtype: bytes
    """
    w, h = size
    grad = pyvips.Image.xyz(w, h)
    noise = pyvips.Image.gaussnoise(w, h, sigma=12, mean=0)
    r = grad[0] / w * 200 + 30 + noise
    g = grad[1] / h * 180 + 40 + noise * 0.8
    b = (grad[0] + grad[1]) / (w + h) * 160 + 50 + noise * 0.6
    img = r.bandjoin([g, b]).cast('uchar').copy(interpretation='srgb')
    jpeg = img.jpegsave_buffer(Q=90, keep='none')
    if not with_exif:
        return jpeg
    return insert_app1(jpeg, build_exif_app1(orientation, exif_thumbnail(img, stretch_thumb), byteorder))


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
        mask = pyvips.Image.arrayjoin(glyphs, across=len(glyphs)).embed(6, 6, image.width, image.height)
        return mask.ifthenelse([255, 255, 255], image, blend=True)


_stamper = None


def labelled(number, shape):
    """Return a flat-coloured image of ``shape`` showing ``number`` (colour derived from the number).

    :param int number: the number to draw
    :param tuple shape: width, height
    :rtype: pyvips.Image
    """
    global _stamper
    if _stamper is None:
        _stamper = DigitStamper()
    r, g, b = colorsys.hsv_to_rgb((number * 0.618) % 1.0, 0.55, 0.75)
    base = (pyvips.Image.black(*shape, bands=3) + [int(r * 255), int(g * 255), int(b * 255)]).cast('uchar')
    return _stamper.stamp(base, number)


def patch_zip_member(path, member, method=None, encrypted=False):
    """Rewrite a member's local and central headers in place to fake an unsupported method or encryption.

    :param str path: zip file
    :param str member: member name
    :param int method: compression method to write (e.g. 9 = Deflate64), or None to keep it
    :param bool encrypted: set general-purpose flag bit 0
    """
    with zipfile.ZipFile(path) as z:
        info = z.getinfo(member)
        local = info.header_offset
    with open(path, 'r+b') as f:
        blob = f.read()
        name = member.encode()
        central = blob.find(b'PK\x01\x02')
        while central != -1:
            n = struct.unpack_from('<H', blob, central + 28)[0]
            if blob[central + 46:central + 46 + n] == name:
                break
            central = blob.find(b'PK\x01\x02', central + 4)
        if central == -1:
            raise ValueError(f'{member} not found in the central directory of {path}')
        for header, flag_at, method_at in ((local, 6, 8), (central, 8, 10)):
            if method is not None:
                f.seek(header + method_at)
                f.write(struct.pack('<H', method))
            if encrypted:
                flags = struct.unpack_from('<H', blob, header + flag_at)[0] | 1
                f.seek(header + flag_at)
                f.write(struct.pack('<H', flags))


def make_tree(path):
    """Create the small edge-case tree used by tests and end-to-end runs (replacing ``path``).

    :param str path: directory to create
    :return: the absolute path
    :rtype: str
    """
    path = os.path.abspath(path)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)

    def jpg(rel, n, shape=None):
        dest = os.path.join(path, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        labelled(n, shape or SHAPES[n % 4]).jpegsave(dest, Q=80, keep='none')

    def write(rel, data):
        with open(os.path.join(path, rel), 'wb') as f:
            f.write(data)

    for i in range(1, 30):
        jpg(f'top_{i}.jpg', i)
    jpg('UPPER.JPG', 30)
    labelled(31, (200, 150)).gifsave(os.path.join(path, 'anim.gif'))
    labelled(32, (200, 150)).webpsave(os.path.join(path, 'pic.webp'))
    labelled(33, (200, 150)).heifsave(os.path.join(path, 'pic.avif'), compression='av1')
    for i in range(1, 6):
        jpg(f'albums/summer/beach_{i}.jpg', 100 + i)
    jpg('albums/one/only.jpg', 200)
    os.makedirs(os.path.join(path, 'albums/empty'))
    jpg('albums/deep/nested/inner.jpg', 300)
    labelled(400, (64, 64)).bandjoin(128).pngsave(os.path.join(path, 'albums/alpha.png'))
    jpg('.hidden/secret.jpg', 500)
    jpg('.dotfile.jpg', 501)
    write('._top_1.jpg', b'\x00\x05\x16\x07junk')
    write('.DS_Store', b'junk')
    write('notes.txt', b'not an image')
    write('corrupt.jpg', b'\xff\xd8\xff\xe0garbage')
    os.symlink('top_1.jpg', os.path.join(path, 'link.jpg'))
    os.symlink('albums', os.path.join(path, 'linkdir'))
    os.symlink('/etc/hosts', os.path.join(path, 'outside.jpg'))
    jpg(unicodedata.normalize('NFD', 'café_é.jpg'), 600)
    with zipfile.ZipFile(os.path.join(path, 'comic.cbz'), 'w') as z:
        for i in range(1, 13):
            z.writestr(f'Comic Vol 1/page_{i}.jpg', labelled(700 + i, (240, 320)).jpegsave_buffer(Q=80))
        z.writestr('__MACOSX/Comic Vol 1/._page_1.jpg', b'junk')
    with zipfile.ZipFile(os.path.join(path, 'flat.zip'), 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for i in range(1, 6):
            z.writestr(f'f_{i}.jpg', labelled(800 + i, (320, 240)).jpegsave_buffer(Q=80))
        z.writestr('sub/inner.jpg', labelled(810, (320, 240)).jpegsave_buffer(Q=80))
        z.write(os.path.join(path, 'comic.cbz'), 'nested.cbz')
        z.writestr(zipfile.ZipInfo('../evil.jpg'), labelled(811, (320, 240)).jpegsave_buffer(Q=80))
        z.writestr(zipfile.ZipInfo('/abs.jpg'), labelled(812, (320, 240)).jpegsave_buffer(Q=80))
    odd = os.path.join(path, 'odd.zip')
    with zipfile.ZipFile(odd, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('ok.jpg', labelled(900, (320, 240)).jpegsave_buffer(Q=80))
        z.writestr('deflate64.jpg', labelled(901, (320, 240)).jpegsave_buffer(Q=80))
        z.writestr('encrypted.jpg', labelled(902, (320, 240)).jpegsave_buffer(Q=80))
    patch_zip_member(odd, 'deflate64.jpg', method=9)
    patch_zip_member(odd, 'encrypted.jpg', encrypted=True)
    return path
