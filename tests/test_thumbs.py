import os

import pyvips
import pytest

from biggallery import thumbs, vfs
from biggallery.config import TIERS
from tools.fixturelib import camera_jpeg


def job(root, name, tier):
    return thumbs.ThumbJob(vfs.FileSource(0, str(root), (name,)), tier)


@pytest.mark.parametrize('name', ['top_1.jpg', 'UPPER.JPG', 'anim.gif', 'pic.webp', 'pic.avif'])
def test_formats_produce_every_tier(tree, name):
    result = thumbs.make_thumbs(job(tree, name, 256))
    assert isinstance(result, thumbs.ThumbResult)
    assert [t.tier for t in result.tiles] == [t for t in reversed(TIERS) if t <= 256]
    for tile in result.tiles:
        assert max(tile.width, tile.height) <= tile.tier
        assert len(tile.rgba) == tile.width * tile.height * 4
        assert tile.fmt == (thumbs.FMT_RAW if tile.tier <= 32 else thumbs.FMT_WEBP)
        if tile.fmt == thumbs.FMT_RAW:
            assert tile.stored == tile.rgba
    size = os.stat(tree / name)
    assert result.validator == (size.st_size, size.st_mtime_ns)


def test_small_images_are_not_upscaled(tree):
    result = thumbs.make_thumbs(job(tree / 'albums', 'alpha.png', 512))
    assert result.tiles[0].width == 64 and result.tiles[0].height == 64


def test_alpha_is_kept(tree):
    tile = thumbs.make_thumbs(job(tree / 'albums', 'alpha.png', 64)).tiles[0]
    assert set(tile.rgba[3::4]) == {128}


def test_orientation_is_applied(tmp_path):
    (tmp_path / 'o6.jpg').write_bytes(camera_jpeg(6, size=(600, 400)))
    tile = thumbs.make_thumbs(job(tmp_path, 'o6.jpg', 128)).tiles[0]
    assert (tile.width, tile.height) == (85, 128)


def test_corrupt_file_is_a_deterministic_error(tree):
    result = thumbs.make_thumbs(job(tree, 'corrupt.jpg', 64))
    assert isinstance(result, thumbs.JobError) and result.kind == thumbs.ERR_DECODE


def test_symlink_is_refused(tree):
    result = thumbs.make_thumbs(job(tree, 'link.jpg', 64))
    assert isinstance(result, thumbs.JobError)


def test_missing_file_is_transient(tree):
    result = thumbs.make_thumbs(job(tree, 'gone.jpg', 64))
    assert isinstance(result, thumbs.JobError) and result.kind == thumbs.ERR_IO


def test_webp_storage_decodes_back_to_rgba(tree):
    from biggallery.tiles import Record, to_rgba
    tile = thumbs.make_thumbs(job(tree, 'top_1.jpg', 128)).tiles[0]
    decoded = to_rgba([Record(tile.width, tile.height, tile.fmt, tile.stored)])[0]
    assert len(decoded) == len(tile.rgba)
    ref = pyvips.Image.new_from_memory(tile.rgba, tile.width, tile.height, 4, 'uchar')
    got = pyvips.Image.new_from_memory(decoded, tile.width, tile.height, 4, 'uchar')
    assert (ref - got).abs().avg() < 8
