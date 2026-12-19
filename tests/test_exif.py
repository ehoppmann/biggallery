import struct

import pyvips
import pytest

from biggallery import thumbs, vfs
from biggallery.jobs import ORIGIN_EXIF, ORIGIN_FULL, ThumbJob, Tile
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
    assert quick.origin == ORIGIN_EXIF and full.origin == ORIGIN_FULL
    a = quick.tiles[0]
    b = next(t for t in full.tiles if t.tier == 64)
    assert (a.width, a.height) == (b.width, b.height)
    assert (tile_image(a) - tile_image(b)).abs().avg() < 12


def test_no_preview_falls_back_or_returns_nothing(tmp_path):
    src = write(tmp_path, 'plain.jpg', camera_jpeg(None, with_exif=False, size=(600, 400)))
    assert thumbs.make_thumbs(ThumbJob(src, 64)).origin == ORIGIN_FULL
    empty = thumbs.make_thumbs(ThumbJob(src, 64, exif_only=True))
    assert empty.tiles == [] and empty.origin == ORIGIN_EXIF


@pytest.mark.parametrize('flush', [False, True])
def test_exif_never_replaces_full(store, cache, flush):
    full = Tile(64, 4, 4, b'F' * 64, 0, b'F' * 64)
    exif = Tile(64, 4, 4, b'E' * 64, 0, b'E' * 64)
    store.put('k', (1, 1), [full], ORIGIN_FULL)
    store.put('k', (1, 1), [exif], ORIGIN_EXIF)
    store.put('j', (1, 1), [exif], ORIGIN_EXIF)
    store.put('j', (1, 1), [full], ORIGIN_FULL)
    if flush:
        cache.flush()
        store._recent.clear()
    assert store.lookup([('k', 64)])[0].data == b'F' * 64
    assert store.lookup([('j', 64)])[0].data == b'F' * 64


def bomb_jpeg(tmp_path, thumb):
    base = (pyvips.Image.black(300, 200, bands=3) + 70).cast('uchar').jpegsave_buffer()
    return write(tmp_path, 'bomb.jpg', insert_app1(base, build_exif_app1(1, thumb)))


def huge_sof(jpeg):
    sof = jpeg.index(b'\xff\xc0')
    return jpeg[:sof + 5] + struct.pack('>HH', 20000, 20000) + jpeg[sof + 9:]


@pytest.mark.parametrize('kind', ['svg', 'huge-jpeg'])
def test_hostile_previews_fall_back_to_the_full_image(tmp_path, kind):
    import time
    if kind == 'svg':
        thumb = b'<svg xmlns="http://www.w3.org/2000/svg" width="100000" height="100000"/>'
    else:
        thumb = huge_sof((pyvips.Image.black(16, 16, bands=3)).cast('uchar').jpegsave_buffer())[:400]
    src = bomb_jpeg(tmp_path, thumb)
    t0 = time.perf_counter()
    result = thumbs.make_thumbs(ThumbJob(src, 64))
    assert time.perf_counter() - t0 < 2
    assert result.origin == ORIGIN_FULL and result.tiles[0].width == 64


def test_oversized_source_is_refused(tmp_path):
    big = huge_sof((pyvips.Image.black(16, 16, bands=3)).cast('uchar').jpegsave_buffer())
    src = write(tmp_path, 'huge.jpg', big)
    result = thumbs.make_thumbs(ThumbJob(src, 128))
    assert isinstance(result, thumbs.JobError) and result.kind == thumbs.ERR_DECODE
