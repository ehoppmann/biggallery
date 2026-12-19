"""Generate benchmark and end-to-end fixtures.

Usage: python -m tools.make_fixture OUT_DIR [--count 100000] [--only a100k|cam|tree]

Creates under OUT_DIR (each part replaces its previous output):
  a100k/  COUNT distinct small JPEGs named img_1.jpg..img_COUNT.jpg (natural order), each showing its number
  cam/    2,000 APFS clones of four ~9.5 MB 24 MP camera-style JPEGs with EXIF orientation 1/6/8 and
          letterboxed or stretched embedded thumbnails (one variant without EXIF)
  tree/   the edge-case tree from :func:`tools.fixturelib.make_tree`
"""
import argparse
import os
import shutil
import subprocess
import sys
from multiprocessing import Pool

os.environ.setdefault('VIPS_CONCURRENCY', '1')

from tools.fixturelib import SHAPES, camera_jpeg, labelled, make_tree  # noqa: E402

CAM_VARIANTS = (('o1_bars', 1, False, True), ('o6_bars', 6, False, True), ('o8_stretch', 8, True, True),
                ('o1_noexif', None, False, False))


def _fresh_dir(path):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)
    return path


def _write_small(args):
    out_dir, start, stop = args
    for n in range(start, stop):
        labelled(n, SHAPES[n % len(SHAPES)]).jpegsave(os.path.join(out_dir, f'img_{n}.jpg'), Q=80, keep='none')
    return stop - start


def make_a100k(out, count):
    """Write ``count`` labelled JPEGs into ``out/a100k`` using every core.

    :param str out: fixtures root
    :param int count: number of images
    """
    path = _fresh_dir(os.path.join(out, 'a100k'))
    jobs = [(path, s, min(s + 1000, count + 1)) for s in range(1, count + 1, 1000)]
    with Pool(os.cpu_count()) as pool:
        done = 0
        for n in pool.imap_unordered(_write_small, jobs):
            done += n
            print(f'\ra100k: {done}/{count}', end='', flush=True)
    print()


def make_cam(out, clones=2000):
    """Write the camera-style JPEG variants into ``out/cam`` and APFS-clone them up to ``clones`` files.

    :param str out: fixtures root
    :param int clones: total number of files
    """
    path = _fresh_dir(os.path.join(out, 'cam'))
    bases = []
    for name, orientation, stretch, exif in CAM_VARIANTS:
        dest = os.path.join(path, f'{name}_0.jpg')
        with open(dest, 'wb') as f:
            f.write(camera_jpeg(orientation, stretch, exif))
        bases.append((name, dest))
    for i in range(1, clones // len(CAM_VARIANTS)):
        for name, src in bases:
            subprocess.run(['cp', '-c', src, os.path.join(path, f'{name}_{i}.jpg')], check=True)
    print(f'cam: {len(os.listdir(path))} files')


def main():
    """Parse arguments and build the requested fixtures."""
    ap = argparse.ArgumentParser()
    ap.add_argument('out')
    ap.add_argument('--count', type=int, default=100000)
    ap.add_argument('--only', choices=('a100k', 'cam', 'tree'))
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    if args.only in (None, 'tree'):
        print(f'tree: {make_tree(os.path.join(args.out, "tree"))}')
    if args.only in (None, 'cam'):
        make_cam(args.out)
    if args.only in (None, 'a100k'):
        make_a100k(args.out, args.count)


if __name__ == '__main__':
    sys.exit(main())
