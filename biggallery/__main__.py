"""Command line entry point: ``python -m biggallery [PATH]``."""
import argparse
import os
import sys

os.environ.setdefault('VIPS_CONCURRENCY', '1')

import uvicorn  # noqa: E402

from biggallery import prefs, vfs  # noqa: E402
from biggallery.config import DEFAULT_CACHE_MAX, DEFAULT_LOOKAHEAD_SCREENS, DEFAULT_PORT, Settings  # noqa: E402
from biggallery.server import create_app  # noqa: E402
from biggallery.utils import bind_free_port, parse_size  # noqa: E402

PREFS_PATH = os.path.join(os.path.expanduser('~/Library/Preferences'), 'biggallery', 'config.yaml')


def _cache_max(ap, given, prefs_path):
    if given is not None:
        try:
            value = parse_size(given)
        except ValueError:
            ap.error(f'--cache-max: not a size: {given!r}')
        try:
            prefs.save(prefs_path, {'cache_max': given.strip()})
        except (OSError, prefs.PrefsError) as exc:
            print(f'biggallery: warning: --cache-max not saved for later runs: {exc}', file=sys.stderr)
        return value
    try:
        saved = prefs.load(prefs_path).get('cache_max')
    except prefs.PrefsError as exc:
        ap.error(str(exc))
    if saved is None:
        return DEFAULT_CACHE_MAX
    try:
        return parse_size(str(saved))  # text, or a list or mapping written by hand
    except ValueError:
        ap.error(f'{prefs_path}: cache_max: not a size: {saved!r}')


def settings_from_args(argv, prefs_path):
    """Resolve the settings from the command line and the saved preferences.

    A ``--cache-max`` given on the command line is saved to the preferences file and used by later runs that do not
    pass one.

    :param list argv: arguments (``None`` for ``sys.argv[1:]``)
    :param str prefs_path: preferences file
    :return: the settings
    :rtype: Settings
    """
    ap = argparse.ArgumentParser(prog='biggallery', description='Browse a folder tree of images in the browser.')
    ap.add_argument('path', nargs='?', default='.', help='root folder (default: current directory)')
    ap.add_argument('--cache-max', help='thumbnail cache cap, e.g. 20G; saved for later runs '
                                        f'(default: the saved value, else {DEFAULT_CACHE_MAX // 1024 ** 3}G)')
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
    return Settings(root=root, cache_dir=cache_dir, cache_max=_cache_max(ap, args.cache_max, prefs_path),
                    lookahead_screens=args.lookahead_screens)


def main(argv=None):
    """Parse arguments and serve the gallery until interrupted.

    :param list argv: arguments (defaults to ``sys.argv[1:]``)
    :return: exit status
    :rtype: int
    """
    settings = settings_from_args(argv, PREFS_PATH)
    sock = bind_free_port(DEFAULT_PORT)
    port = sock.getsockname()[1]
    app = create_app(settings, port)
    print(f'biggallery: serving {settings.root} (thumbnail cache cap {settings.cache_max / 1024 ** 3:.1f} GiB)\n'
          f'  open http://127.0.0.1:{port}/', flush=True)
    config = uvicorn.Config(app, ws_per_message_deflate=False, log_level='warning', lifespan='on')
    uvicorn.Server(config).run(sockets=[sock])
    return 0


if __name__ == '__main__':
    sys.exit(main())
