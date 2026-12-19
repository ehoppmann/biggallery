"""Generate benchmark and end-to-end fixtures.

Usage: python tools/make_fixture.py OUT_DIR [--count 100000]

Creates under OUT_DIR:
  a100k/  COUNT distinct small JPEGs named img_1.jpg..img_COUNT.jpg (natural order), each showing its number
  cam/    2,000 APFS clones of four 24 MP camera-style JPEGs with EXIF orientation and embedded thumbnails
  tree/   a small browsable tree: subfolders, a CBZ with implicit directories, a nested zip, dot files,
          macOS junk, a symlink, an NFD-named file and a corrupt JPEG
"""
import argparse
import colorsys
import os
import shutil
import subprocess
import sys
import unicodedata
import zipfile
from multiprocessing import Pool

os.environ.setdefault('VIPS_CONCURRENCY', '1')
import pyvips  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fixturelib import DigitStamper, build_exif_app1, exif_thumbnail, insert_app1  # noqa: E402

SHAPES = ((320, 240), (240, 320), (300, 300), (400, 150))
_stamper = None


def _labelled(number, shape):
    global _stamper
    if _stamper is None:
        _stamper = DigitStamper()
    r, g, b = colorsys.hsv_to_rgb((number * 0.618) % 1.0, 0.55, 0.75)
    base = (pyvips.Image.black(*shape, bands=3) + [int(r * 255), int(g * 255), int(b * 255)]).cast('uchar')
    return _stamper.stamp(base, number)


def _write_small(args):
    out_dir, start, stop = args
    for n in range(start, stop):
        img = _labelled(n, SHAPES[n % len(SHAPES)])
        img.jpegsave(os.path.join(out_dir, f'img_{n}.jpg'), Q=80, keep='none')
    return stop - start


def make_a100k(out, count):
    path = os.path.join(out, 'a100k')
    os.makedirs(path, exist_ok=True)
    chunk = 1000
    jobs = [(path, s, min(s + chunk, count + 1)) for s in range(1, count + 1, chunk)]
    with Pool(os.cpu_count()) as pool:
        done = 0
        for n in pool.imap_unordered(_write_small, jobs):
            done += n
            print(f'\ra100k: {done}/{count}', end='', flush=True)
    print()


def _camera_jpeg(orientation, stretch_thumb, with_exif=True):
    rng = pyvips.Image.gaussnoise(6000, 4000, sigma=40, mean=128)
    grad = pyvips.Image.xyz(6000, 4000)
    base = (grad[0] / 6000 * 200 + rng * 0.3).cast('uchar')
    img = base.bandjoin([(grad[1] / 4000 * 255).cast('uchar'), rng.cast('uchar')])
    img = img.copy(interpretation='srgb')
    jpeg = img.jpegsave_buffer(Q=90, keep='none')
    if not with_exif:
        return jpeg
    app1 = build_exif_app1(orientation, exif_thumbnail(img, stretch=stretch_thumb))
    return insert_app1(jpeg, app1)


def make_cam(out, clones=2000):
    path = os.path.join(out, 'cam')
    os.makedirs(path, exist_ok=True)
    variants = [('o1_bars', 1, False, True), ('o6_bars', 6, False, True), ('o8_stretch', 8, True, True),
                ('o1_noexif', None, False, False)]
    bases = []
    for name, orientation, stretch, exif in variants:
        dest = os.path.join(path, f'{name}_0.jpg')
        with open(dest, 'wb') as f:
            f.write(_camera_jpeg(orientation, stretch, exif))
        bases.append((name, dest))
    for i in range(1, clones // len(variants)):
        for name, src in bases:
            subprocess.run(['cp', '-c', src, os.path.join(path, f'{name}_{i}.jpg')], check=True)
    print(f'cam: {len(os.listdir(path))} files')


def make_tree(out):
    path = os.path.join(os.path.abspath(out), 'tree')
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)

    def jpg(rel, n):
        dest = os.path.join(path, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _labelled(n, SHAPES[n % 4]).jpegsave(dest, Q=80, keep='none')

    for i in range(1, 30):
        jpg(f'top_{i}.jpg', i)
    for i in range(1, 6):
        jpg(f'albums/summer/beach_{i}.jpg', 100 + i)
    jpg('albums/one/only.jpg', 200)
    os.makedirs(os.path.join(path, 'albums/empty'))
    jpg('albums/deep/nested/inner.jpg', 300)
    _labelled(400, (64, 64)).pngsave(os.path.join(path, 'albums/alpha.png'))
    os.makedirs(os.path.join(path, '.hidden'))
    jpg('.hidden/secret.jpg', 500)
    jpg('.dotfile.jpg', 501)
    open(os.path.join(path, '._top_1.jpg'), 'wb').write(b'\x00\x05\x16\x07junk')
    open(os.path.join(path, '.DS_Store'), 'wb').write(b'junk')
    open(os.path.join(path, 'notes.txt'), 'w').write('not an image')
    open(os.path.join(path, 'corrupt.jpg'), 'wb').write(b'\xff\xd8\xff\xe0garbage')
    os.symlink(os.path.join(path, 'top_1.jpg'), os.path.join(path, 'link.jpg'))
    os.symlink(os.path.join(path, 'albums'), os.path.join(path, 'linkdir'))
    nfd = unicodedata.normalize('NFD', 'café_é.jpg')
    jpg(nfd, 600)
    with zipfile.ZipFile(os.path.join(path, 'comic.cbz'), 'w') as z:
        for i in range(1, 13):
            z.writestr(f'Comic Vol 1/page_{i}.jpg', _labelled(700 + i, (240, 320)).jpegsave_buffer(Q=80))
        z.writestr('__MACOSX/Comic Vol 1/._page_1.jpg', b'junk')
    with zipfile.ZipFile(os.path.join(path, 'flat.zip'), 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for i in range(1, 6):
            z.writestr(f'f_{i}.jpg', _labelled(800 + i, (320, 240)).jpegsave_buffer(Q=80))
        z.writestr('sub/inner.jpg', _labelled(810, (320, 240)).jpegsave_buffer(Q=80))
        z.write(os.path.join(path, 'comic.cbz'), 'nested.cbz')
    print(f'tree: {path}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('out')
    ap.add_argument('--count', type=int, default=100000)
    ap.add_argument('--only', choices=('a100k', 'cam', 'tree'))
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    if args.only in (None, 'tree'):
        make_tree(args.out)
    if args.only in (None, 'cam'):
        make_cam(args.out)
    if args.only in (None, 'a100k'):
        make_a100k(args.out, args.count)


if __name__ == '__main__':
    sys.exit(main())
