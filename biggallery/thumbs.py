"""Thumbnail generation. Runs only inside worker processes (see :mod:`biggallery.pool`)."""
import os

import pyvips

from biggallery import vfs
from biggallery.config import EXIF_MAX_TIER, MAX_SOURCE_PIXELS, RAW_STORAGE_MAX_TIER, TIERS
from biggallery.jobs import (ERR_DECODE, ERR_IO, FMT_RAW, FMT_WEBP, ORIGIN_EXIF, JobError, ThumbJob, ThumbResult,
                             Tile)
from biggallery.utils import jpeg_info


_ASPECT_TOLERANCE = 0.02
_BAR_MEAN = 24
_BAR_MAX = 96
_BAR_DEVIATION = 8
_MAX_PREVIEW_PIXELS = 1024 * 1024


def _to_srgb_rgba(img):
    if img.get_typeof('icc-profile-data'):
        try:
            img = img.icc_transform('srgb', embedded=True)
        except pyvips.Error:
            pass
    if img.interpretation not in ('srgb', 'rgb') or img.format != 'uchar':
        img = img.colourspace('srgb')
    if img.format != 'uchar':
        img = img.cast('uchar')
    if img.bands == 3:
        img = img.bandjoin(255)
    elif img.bands > 4:
        img = img.extract_band(0, n=4)
    return img


def _encode(tile_img, tier):
    rgba = bytes(tile_img.write_to_memory())
    if tier <= RAW_STORAGE_MAX_TIER:
        return rgba, FMT_RAW, rgba
    return rgba, FMT_WEBP, tile_img.webpsave_buffer(Q=80, keep='none')


def tiles_from_image(img, max_tier):
    """Derive every tier <= ``max_tier`` from an image already at most ``max_tier`` on its long side.

    :param pyvips.Image img: decoded sRGB RGBA image in memory
    :param int max_tier: largest tier requested
    :return: tiles, largest first
    :rtype: list[Tile]
    """
    tiles = []
    for tier in sorted((t for t in TIERS if t <= max_tier), reverse=True):
        if max(img.width, img.height) > tier:
            tile_img = img.thumbnail_image(tier, height=tier, size='down').copy_memory()
        else:
            tile_img = img
        rgba, fmt, stored = _encode(tile_img, tier)
        tiles.append(Tile(tier, tile_img.width, tile_img.height, rgba, fmt, stored))
    return tiles


def _is_bar(region):
    return region.avg() < _BAR_MEAN and region.max() < _BAR_MAX and region.deviate() < _BAR_DEVIATION


def _letterboxed(img, bars, inside):
    return all(_is_bar(img.crop(*b)) for b in bars) and not _is_bar(img.crop(*inside))


def fix_preview_aspect(img, width, height):
    """Give an EXIF preview the aspect ratio of the full image (both in stored orientation).

    Camera previews are a fixed size (often 160x120): images of another aspect are either letterboxed with
    near-black bars, which are cropped off, or stretched, which is undone by resampling.

    :param pyvips.Image img: the decoded preview
    :param int width: stored width of the full image
    :param int height: stored height of the full image
    :rtype: pyvips.Image
    """
    target = width / height
    tw, th = img.width, img.height
    if abs(tw / th - target) / target < _ASPECT_TOLERANCE:
        return img
    if target > tw / th:
        ch = max(1, round(tw / target))
        bar = (th - ch) // 2
        if bar and ch > 2 and _letterboxed(img, [(0, 0, tw, bar), (0, th - bar, tw, bar)], (0, bar + 1, tw, 1)):
            return img.crop(0, (th - ch) // 2, tw, ch)
        return img.resize(1, vscale=ch / th)
    cw = max(1, round(th * target))
    bar = (tw - cw) // 2
    if bar and cw > 2 and _letterboxed(img, [(0, 0, bar, th), (tw - bar, 0, bar, th)], (bar + 1, 0, 1, th)):
        return img.crop((tw - cw) // 2, 0, cw, th)
    return img.resize(cw / tw, vscale=1)


def _exif_preview(read):
    """Return the EXIF preview oriented and at the full image's aspect, or None (any problem -> full decode)."""
    try:
        info = jpeg_info(read)
        thumb = info and info['thumbnail']
        if not thumb or thumb[:2] != b'\xff\xd8' or not info['width'] or not info['height']:
            return None
        img = pyvips.Image.jpegload_buffer(thumb)
        if img.width * img.height > _MAX_PREVIEW_PIXELS:
            return None
        img = fix_preview_aspect(img.copy_memory(), info['width'], info['height'])
        if info['orientation'] != 1:
            img = img.copy()
            img.set_type(pyvips.GValue.gint_type, 'orientation', info['orientation'])
            img = img.autorot()
        return _to_srgb_rgba(img)
    except (pyvips.Error, OSError):
        return None


def _open(src):
    # Return (validator, read(offset, size), make_vips_source(), close()) for a file or a zip member.
    if isinstance(src, vfs.ZipSource):
        data = vfs.read_member(src)
        return (vfs.validator_of(src), lambda offset, size: data[offset:offset + size],
                lambda: pyvips.Source.new_from_memory(data), lambda: None)
    fd = vfs.open_source(src)
    st = os.fstat(fd)

    def make_source():
        os.lseek(fd, 0, os.SEEK_SET)
        return pyvips.Source.new_from_descriptor(fd)
    return ((st.st_size, st.st_mtime_ns), lambda offset, size: os.pread(fd, size, offset), make_source,
            lambda: os.close(fd))


def make_thumbs(job):
    """Produce every tier up to ``job.max_tier`` for ``job.source`` from a single decode.

    :param ThumbJob job: the job
    :return: the tiles, or an error describing why there are none
    :rtype: ThumbResult | JobError
    """
    try:
        validator, read, make_source, close = _open(job.source)
    except (PermissionError, vfs.SourceError) as exc:
        known = vfs.validator_of(job.source) if isinstance(job.source, vfs.ZipSource) else None
        return JobError(ERR_DECODE, str(exc), known)
    except OSError as exc:
        return JobError(ERR_IO, str(exc))
    try:
        if job.exif_only or job.max_tier <= EXIF_MAX_TIER:
            preview = _exif_preview(read)
            if preview is not None:
                tiles = tiles_from_image(preview, min(job.max_tier, EXIF_MAX_TIER))
                return ThumbResult(validator, tiles, ORIGIN_EXIF)
            if job.exif_only:
                return ThumbResult(validator, [], ORIGIN_EXIF)
        header = pyvips.Image.new_from_source(make_source(), '', access='sequential')
        if header.width * header.height > MAX_SOURCE_PIXELS:
            return JobError(ERR_DECODE, f'{header.width}x{header.height} exceeds the pixel limit', validator)
        img = pyvips.Image.thumbnail_source(make_source(), job.max_tier, height=job.max_tier, size='down')
        img = _to_srgb_rgba(img.copy_memory())
        return ThumbResult(validator, tiles_from_image(img, job.max_tier))
    except pyvips.Error as exc:
        return JobError(ERR_DECODE, str(exc).strip().splitlines()[-1][:200], validator)
    except OSError as exc:
        return JobError(ERR_IO, str(exc), validator)
    finally:
        close()


def run_job(job):
    """Dispatch a job to its handler.

    :param job: a job tuple
    :return: the handler's result
    """
    if isinstance(job, ThumbJob):
        return make_thumbs(job)
    raise TypeError(f'unknown job {type(job).__name__}')
