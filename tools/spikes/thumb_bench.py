"""Spike: thumbnail throughput, pyvips vs Pillow, through a process pool like the real one.

Usage: python -m tools.spikes.thumb_bench DIR [DIR...] [--workers N] [--tier 512] [--lib vips|pil]
       [--profile auto|always] [--repeat N]
"""
import argparse
import io
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

TIERS = (8, 16, 32, 64, 128, 256, 512)
EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif')


def _init():
    os.environ['VIPS_CONCURRENCY'] = '1'
    os.nice(5)


def _vips_job(path, tier, profile):
    import pyvips
    pyvips.cache_set_max(0)
    kwargs = {'export_profile': 'srgb'} if profile == 'always' else {}
    img = pyvips.Image.thumbnail(path, tier, height=tier, size='down', **kwargs).copy_memory()
    if profile == 'auto' and img.get_typeof('icc-profile-data'):
        img = img.icc_transform('srgb', embedded=True)
    if not img.hasalpha():
        img = img.bandjoin(255)
    out = 0
    for t in sorted((x for x in TIERS if x <= tier), reverse=True):
        tile = img if max(img.width, img.height) <= t else img.thumbnail_image(t, height=t).copy_memory()
        out += len(tile.write_to_memory())
        if t > 32:
            out += len(tile.webpsave_buffer(Q=80))
    return out


def _pil_job(path, tier, profile):
    from PIL import Image
    im = Image.open(path)
    im.draft('RGB', (tier, tier))
    im = im.convert('RGBA')
    im.thumbnail((tier, tier), Image.Resampling.LANCZOS)
    out = 0
    for t in sorted((x for x in TIERS if x <= tier), reverse=True):
        tile = im.copy()
        tile.thumbnail((t, t), Image.Resampling.LANCZOS)
        if t > 32:
            buf = io.BytesIO()
            tile.save(buf, 'WEBP', quality=80)
            out += len(buf.getvalue())
        out += len(tile.tobytes())
    return out


def main():
    """Run the benchmark and print images per second."""
    ap = argparse.ArgumentParser()
    ap.add_argument('dirs', nargs='+')
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--tier', type=int, default=512)
    ap.add_argument('--lib', choices=('vips', 'pil'), default='vips')
    ap.add_argument('--profile', choices=('auto', 'always'), default='auto')
    ap.add_argument('--repeat', type=int, default=1)
    ap.add_argument('--limit', type=int, default=0)
    args = ap.parse_args()
    files = []
    for d in args.dirs:
        for dp, _, names in os.walk(d):
            files += [os.path.join(dp, f) for f in names if f.lower().endswith(EXTS) and not f.startswith('.')]
    files = sorted(files)[: args.limit or None] * args.repeat
    job = _vips_job if args.lib == 'vips' else _pil_job
    n = len(files)
    with ProcessPoolExecutor(args.workers, initializer=_init) as ex:
        list(ex.map(job, files[: args.workers], [args.tier] * args.workers, [args.profile] * args.workers))
        t0 = time.perf_counter()
        total = sum(ex.map(job, files, [args.tier] * n, [args.profile] * n, chunksize=1))
        dt = time.perf_counter() - t0
    print(f'{args.lib} profile={args.profile} tier={args.tier} workers={args.workers} files={n} '
          f'{n / dt:.1f} img/s  {dt:.2f}s  out={total / 1e6:.1f}MB')


if __name__ == '__main__':
    sys.exit(main())
