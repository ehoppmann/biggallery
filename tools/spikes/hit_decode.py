"""Spike: decode cached WebP tiles to raw RGBA in a thread pool while measuring asyncio loop lag.

Usage: python -m tools.spikes.hit_decode [--lib vips|pil] [--source .fixtures/cam/o1_bars_0.jpg]
"""
import argparse
import asyncio
import io
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

os.environ['VIPS_CONCURRENCY'] = '1'
import pyvips  # noqa: E402
from PIL import Image  # noqa: E402

pyvips.cache_set_max(0)


def _vips_rgba(buf):
    img = pyvips.Image.new_from_buffer(buf, '')
    if not img.hasalpha():
        img = img.bandjoin(255)
    return img.write_to_memory()


def _pil_rgba(buf):
    with Image.open(io.BytesIO(buf)) as im:
        return im.convert('RGBA').tobytes()


async def _lag_probe(stop, lags):
    while not stop.is_set():
        t0 = time.perf_counter()
        await asyncio.sleep(0.005)
        lags.append(time.perf_counter() - t0 - 0.005)


async def _run(decode, source, tier, count, threads):
    buf = pyvips.Image.thumbnail(source, tier, height=tier).copy_memory().webpsave_buffer(Q=80)
    pool = ThreadPoolExecutor(threads)
    loop = asyncio.get_running_loop()
    stop, lags = asyncio.Event(), []
    probe = asyncio.create_task(_lag_probe(stop, lags))
    t0 = time.perf_counter()
    for start in range(0, count, 256):
        n = min(256, count - start)
        await asyncio.gather(*(loop.run_in_executor(pool, decode, buf) for _ in range(n)))
    dt = time.perf_counter() - t0
    stop.set()
    await probe
    lags.sort()
    print(f'tier={tier:3d} n={count} threads={threads} {count / dt:8.0f} tiles/s  '
          f'loop lag p99={lags[int(len(lags) * 0.99)] * 1000:.1f}ms max={lags[-1] * 1000:.1f}ms webp={len(buf)}B')


def main():
    """Decode a synthetic tile repeatedly at each tier and print throughput and loop lag."""
    ap = argparse.ArgumentParser()
    ap.add_argument('--lib', choices=('vips', 'pil'), default='pil')
    ap.add_argument('--source', default='.fixtures/cam/o1_bars_0.jpg')
    args = ap.parse_args()
    decode = _pil_rgba if args.lib == 'pil' else _vips_rgba
    print(f'lib={args.lib}')
    for tier, count in ((64, 4700), (128, 1500), (256, 400), (512, 120)):
        for threads in (4, 8):
            asyncio.run(_run(decode, args.source, tier, count, threads))


if __name__ == '__main__':
    sys.exit(main())
