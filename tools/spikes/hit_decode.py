"""Spike: decode cached WebP tiles to raw RGBA in a thread pool while measuring asyncio loop lag."""
import asyncio
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

os.environ['VIPS_CONCURRENCY'] = '1'
import pyvips  # noqa: E402

pyvips.cache_set_max(0)


def to_rgba(buf):
    img = pyvips.Image.new_from_buffer(buf, '')
    if not img.hasalpha():
        img = img.bandjoin(255)
    return img.write_to_memory()


async def lag_probe(stop, lags):
    while not stop.is_set():
        t0 = time.perf_counter()
        await asyncio.sleep(0.005)
        lags.append(time.perf_counter() - t0 - 0.005)


async def main(tier, count, threads):
    src = pyvips.Image.thumbnail('.fixtures/spike/cam/base.jpg', tier, height=tier).copy_memory()
    buf = src.webpsave_buffer(Q=80)
    pool = ThreadPoolExecutor(threads)
    loop = asyncio.get_running_loop()
    stop, lags = asyncio.Event(), []
    probe = asyncio.create_task(lag_probe(stop, lags))
    t0 = time.perf_counter()
    batch = 256
    for start in range(0, count, batch):
        n = min(batch, count - start)
        await asyncio.gather(*(loop.run_in_executor(pool, to_rgba, buf) for _ in range(n)))
    dt = time.perf_counter() - t0
    stop.set()
    await probe
    lags.sort()
    p99 = lags[int(len(lags) * 0.99)] * 1000
    print(f'tier={tier} n={count} threads={threads} {count / dt:8.0f} tiles/s  {dt:.2f}s  '
          f'loop lag p99={p99:.1f}ms max={lags[-1] * 1000:.1f}ms webp={len(buf)}B')


if __name__ == '__main__':
    for tier, count in ((64, 4700), (128, 1500), (256, 400), (512, 120)):
        for threads in (4, 8):
            asyncio.run(main(tier, count, threads))
    sys.exit(0)
