import os
import struct

import pyvips
import pytest

from biggallery import thumbs, vfs
from biggallery.jobs import SOURCE_EXIF, SOURCE_FULL, ThumbJob, Tile
from biggallery.tiles import TileStore
from biggallery.utils import jpeg_info, parse_exif
from tools.fixturelib import build_exif_app1, camera_jpeg, exif_thumbnail, insert_app1


def info_of(data):
    return jpeg_info(lambda offset, size: data[offset:offset + size])


@pytest.mark.parametrize('byteorder', ['<', '>'])
def test_parser_reads_orientation_thumbnail_and_size(byteorder):
    base = (pyvips.Image.black(600, 400, bands=3) + 90).cast('uchar')
    thumb = exif_thumbnail(base)
    data = insert_app1(base.jpegsave_buffer(Q=80), build_exif_app1(6, thumb, byteorder))
    info = info_of(data)
    assert (info['width'], info['height'], info['orientation']) == (600, 400, 6)
    assert info['thumbnail'] == thumb


def test_parser_skips_large_segments_before_the_frame_header():
    base = (pyvips.Image.black(64, 32, bands=3) + 90).cast('uchar').jpegsave_buffer()
    app2 = b'\xff\xe2' + struct.pack('>H', 60002) + b'\0' * 60000
    data = base[:2] + app2 * 4 + base[2:]
    info = info_of(data)
    assert (info['width'], info['height'], info['orientation'], info['thumbnail']) == (64, 32, 1, None)


def test_parser_tolerates_garbage():
    assert info_of(b'not a jpeg') is None
    assert info_of(b'\xff\xd8\xff\xe1\x00\x10Exif\0\0MM\0*\0\0\0\x08') is None
    assert parse_exif(b'II*\0\x08\0\0\0\x05\0') == (1, None, None)
    assert parse_exif(b'garbage') == (1, None, None)


def write(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    return vfs.FileSource(0, vfs.canonical_root(str(tmp_path)), (name,))


def tile_image(tile):
    return pyvips.Image.new_from_memory(tile.rgba, tile.width, tile.height, 4, 'uchar')


@pytest.mark.parametrize('orientation,stretch', [(1, False), (6, False), (8, True), (3, True)])
def test_exif_tiles_match_the_full_image(tmp_path, orientation, stretch):
    src = write(tmp_path, 'cam.jpg', camera_jpeg(orientation, stretch, size=(1200, 800)))
    quick = thumbs.make_thumbs(ThumbJob(src, 64))
    full = thumbs.make_thumbs(ThumbJob(src, 128))
    assert quick.source == SOURCE_EXIF and full.source == SOURCE_FULL
    a = quick.tiles[0]
    b = next(t for t in full.tiles if t.tier == 64)
    assert (a.width, a.height) == (b.width, b.height)
    assert (tile_image(a) - tile_image(b)).abs().avg() < 12


def test_no_preview_falls_back_or_returns_nothing(tmp_path):
    src = write(tmp_path, 'plain.jpg', camera_jpeg(None, with_exif=False, size=(600, 400)))
    assert thumbs.make_thumbs(ThumbJob(src, 64)).source == SOURCE_FULL
    empty = thumbs.make_thumbs(ThumbJob(src, 64, exif_only=True))
    assert empty.tiles == [] and empty.source == SOURCE_EXIF


def test_exif_never_replaces_full():
    store = TileStore(1 << 20)
    full = Tile(64, 4, 4, b'F' * 64, 0, b'F' * 64)
    exif = Tile(64, 4, 4, b'E' * 64, 0, b'E' * 64)
    store.put('k', (1, 1), [full], SOURCE_FULL)
    store.put('k', (1, 1), [exif], SOURCE_EXIF)
    assert store.lookup([('k', 64)])[0].data == b'F' * 64
    store.put('j', (1, 1), [exif], SOURCE_EXIF)
    store.put('j', (1, 1), [full], SOURCE_FULL)
    assert store.lookup([('j', 64)])[0].data == b'F' * 64
