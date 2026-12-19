"""Spike: thumbnail throughput, pyvips vs Pillow, through a process pool like the real one.

Usage: python tools/spikes/thumb_bench.py DIR [DIR...] [--workers N] [--tier 512] [--lib vips|pil]
"""
import argparse
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

TIERS = (8, 16, 32, 64, 128, 256, 512)
EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif')


def _init():
    os.environ['VIPS_CONCURRENCY'] = '1'
    os.nice(5)


def _vips_job(path, tier):
    import pyvips
    pyvips.cache_set_max(0)
    img = pyvips.Image.thumbnail(path, tier, height=tier, size='down', export_profile='srgb').copy_memory()
    if img.hasalpha() is False:
        img = img.bandjoin(255)
    out = 0
    for t in reversed([x for x in TIERS if x <= tier]):
        scale = min(1.0, t / max(img.width, img.height))
        tile = img if scale >= 1.0 else img.resize(scale)
        if t <= 32:
            out += len(tile.write_to_memory())
        else:
            out += len(tile.webpsave_buffer(Q=80))
            out += len(tile.write_to_memory())
    return out


def _pil_job(path, tier):
    from PIL import Image
    im = Image.open(path)
    im.draft('RGB', (tier, tier))
    im = im.convert('RGBA')
    im.thumbnail((tier, tier), Image.Resampling.LANCZOS)
    out = 0
    for t in reversed([x for x in TIERS if x <= tier]):
        tile = im.copy()
        tile.thumbnail((t, t), Image.Resampling.LANCZOS)
        if t > 32:
            import io
            b = io.BytesIO()
            tile.save(b, 'WEBP', quality=80)
            out += len(b.getvalue())
        out += len(tile.tobytes())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('dirs', nargs='+')
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--tier', type=int, default=512)
    ap.add_argument('--lib', default='vips')
    ap.add_argument('--repeat', type=int, default=1)
    args = ap.parse_args()
    files = []
    for d in args.dirs:
        for dp, _, fn in os.walk(d):
            files += [os.path.join(dp, f) for f in fn if f.lower().endswith(EXTS) and not f.startswith('.')]
    files = files * args.repeat
    job = _vips_job if args.lib == 'vips' else _pil_job
    with ProcessPoolExecutor(args.workers, initializer=_init) as ex:
        list(ex.map(job, files[: args.workers], [args.tier] * args.workers))  # warm up
        t0 = time.perf_counter()
        total = sum(ex.map(job, files, [args.tier] * len(files), chunksize=1))
        dt = time.perf_counter() - t0
    print(f'{args.lib} tier={args.tier} workers={args.workers} files={len(files)} '
          f'{len(files) / dt:.1f} img/s  {dt:.2f}s  out={total / 1e6:.1f}MB')


if __name__ == '__main__':
    sys.exit(main())
