"""Thumbnail generation. Runs only inside worker processes (see :mod:`biggallery.pool`)."""
import os
from typing import NamedTuple

import pyvips

from biggallery import vfs
from biggallery.config import RAW_STORAGE_MAX_TIER, TIERS

FMT_RAW = 0
FMT_WEBP = 1

ERR_DECODE = 'decode'
ERR_IO = 'io'


class Tile(NamedTuple):
    """One tier of one image: raw RGBA to send now and the bytes to store."""

    tier: int
    width: int
    height: int
    rgba: bytes
    fmt: int
    stored: bytes


class JobError(NamedTuple):
    """A failed job. ``kind`` is ERR_DECODE (deterministic, cacheable) or ERR_IO (transient)."""

    kind: str
    message: str


class ThumbJob(NamedTuple):
    """Make tiers up to ``max_tier`` for ``source``."""

    source: vfs.FileSource
    max_tier: int


class ThumbResult(NamedTuple):
    """Tiles for every tier <= the requested one, largest first, with the source's validator."""

    validator: tuple
    tiles: list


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


def make_thumbs(job):
    """Decode ``job.source`` once and produce every tier up to ``job.max_tier``.

    :param ThumbJob job: the job
    :return: the tiles, or an error describing why there are none
    :rtype: ThumbResult | JobError
    """
    try:
        fd = vfs.open_source(job.source)
    except PermissionError as exc:
        return JobError(ERR_DECODE, str(exc))
    except OSError as exc:
        return JobError(ERR_IO, str(exc))
    try:
        st = os.fstat(fd)
        validator = (st.st_size, st.st_mtime_ns)
        source = pyvips.Source.new_from_descriptor(fd)
        img = pyvips.Image.thumbnail_source(source, job.max_tier, height=job.max_tier, size='down')
        img = _to_srgb_rgba(img.copy_memory())
        return ThumbResult(validator, tiles_from_image(img, job.max_tier))
    except pyvips.Error as exc:
        return JobError(ERR_DECODE, str(exc).strip().splitlines()[-1][:200])
    except OSError as exc:
        return JobError(ERR_IO, str(exc))
    finally:
        os.close(fd)


def run_job(job):
    """Dispatch a job to its handler.

    :param job: a job tuple
    :return: the handler's result
    """
    if isinstance(job, ThumbJob):
        return make_thumbs(job)
    raise TypeError(f'unknown job {type(job).__name__}')
