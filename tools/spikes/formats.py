"""Spike: check that pyvips-binary loads, saves and thumbnails every supported format.

Usage: python -m tools.spikes.formats
"""
import os
import sys

os.environ.setdefault('VIPS_CONCURRENCY', '1')
import pyvips  # noqa: E402


def main():
    """Round-trip a small image through each format and print the outcome."""
    print('libvips', '.'.join(str(pyvips.version(i)) for i in range(3)))
    img = (pyvips.Image.black(64, 48, bands=3) + 128).cast('uchar')
    failed = 0
    for suffix in ('.jpg', '.png', '.gif', '.webp', '.avif'):
        try:
            buf = img.write_to_buffer(suffix)
            thumb = pyvips.Image.thumbnail_buffer(buf, 16)
            print(f'ok   {suffix:6s} {len(buf):5d} bytes -> {thumb.width}x{thumb.height}')
        except pyvips.Error as exc:
            failed += 1
            print(f'FAIL {suffix:6s} {str(exc).splitlines()[0]}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
