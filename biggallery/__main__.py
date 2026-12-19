"""Command line entry point: ``python -m biggallery [PATH]``."""
import argparse
import errno
import os
import socket
import sys

os.environ.setdefault('VIPS_CONCURRENCY', '1')

import uvicorn  # noqa: E402

from biggallery import vfs  # noqa: E402
from biggallery.config import DEFAULT_CACHE_MAX, DEFAULT_LOOKAHEAD_SCREENS, DEFAULT_PORT, Settings  # noqa: E402
from biggallery.server import create_app  # noqa: E402
from biggallery.utils import parse_size  # noqa: E402


def bind_free_port(preferred, attempts=50):
    """Bind a listening socket on 127.0.0.1, trying ``preferred`` and the following ports.

    :param int preferred: first port to try
    :param int attempts: how many consecutive ports to try
    :return: the bound socket
    :rtype: socket.socket
    """
    for port in range(preferred, preferred + attempts):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(('127.0.0.1', port))
        except OSError as exc:
            sock.close()
            if exc.errno != errno.EADDRINUSE:
                raise
            continue
        sock.listen(128)
        return sock
    raise OSError(errno.EADDRINUSE, f'no free port in {preferred}-{preferred + attempts - 1}')


def main(argv=None):
    """Parse arguments and serve the gallery until interrupted.

    :param list argv: arguments (defaults to ``sys.argv[1:]``)
    :return: exit status
    :rtype: int
    """
    ap = argparse.ArgumentParser(prog='biggallery', description='Browse a folder tree of images in the browser.')
    ap.add_argument('path', nargs='?', default='.', help='root folder (default: current directory)')
    ap.add_argument('--cache-max', default=str(DEFAULT_CACHE_MAX), type=parse_size,
                    help='thumbnail cache cap, e.g. 10G (default 10 GiB)')
    ap.add_argument('--lookahead-screens', type=float, default=DEFAULT_LOOKAHEAD_SCREENS,
                    help='screens of thumbnails prepared above and below the viewport (default 1)')
    args = ap.parse_args(argv)
    if args.lookahead_screens < 0:
        ap.error('--lookahead-screens must be >= 0')
    try:
        root = vfs.canonical_root(args.path)
    except OSError as exc:
        ap.error(f'cannot open {args.path}: {exc.strerror}')
    cache_dir = os.path.join(os.path.expanduser('~/Library/Caches'), 'biggallery')
    settings = Settings(root=root, cache_dir=cache_dir, cache_max=args.cache_max,
                        lookahead_screens=args.lookahead_screens)
    sock = bind_free_port(DEFAULT_PORT)
    port = sock.getsockname()[1]
    app = create_app(settings, port)
    print(f'biggallery: serving {root}\n  open http://127.0.0.1:{port}/', flush=True)
    config = uvicorn.Config(app, ws_per_message_deflate=False, log_level='warning', lifespan='on')
    uvicorn.Server(config).run(sockets=[sock])
    return 0


if __name__ == '__main__':
    sys.exit(main())
