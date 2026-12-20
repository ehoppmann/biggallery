"""Command line entry point: ``python -m biggallery [PATH]``."""
import argparse
import os
import sys

os.environ.setdefault('VIPS_CONCURRENCY', '1')

import uvicorn  # noqa: E402

from biggallery import configfile, vfs  # noqa: E402
from biggallery.config import (  # noqa: E402
    DEFAULT_CACHE_MAX, DEFAULT_LOOKAHEAD_SCREENS, DEFAULT_NAMES_FROM, DEFAULT_PORT, Settings)
from biggallery.server import create_app  # noqa: E402
from biggallery.utils import bind_free_port, parse_size  # noqa: E402

CONFIG_PATH = os.path.join(os.path.expanduser('~/Library/Preferences'), 'biggallery', 'config.yaml')


def _non_negative(kind):
    def parse(text):
        try:
            value = kind(text)
        except ValueError:
            raise ValueError(f'not a number: {text!r}') from None
        if value < 0:
            raise ValueError(f'must not be negative: {text!r}')
        return value
    return parse


# Every option can also be set in the config file under its name with underscores (``cache_max: 20G``); a value
# given on the command line wins, and the built-in default applies to whatever neither sets. The key is also the
# Settings field. config.yaml.example and README.md document every option (a test keeps them in step).
OPTIONS = (
    ('--cache-max', parse_size, DEFAULT_CACHE_MAX, 'thumbnail cache cap, e.g. 20G (default 20G)'),
    ('--lookahead-screens', _non_negative(float), DEFAULT_LOOKAHEAD_SCREENS,
     'screens of thumbnails prepared above and below the viewport (default 1)'),
    ('--names-from', _non_negative(int), DEFAULT_NAMES_FROM,
     'show file names under thumbnails from this cell size, in CSS px (default 120; above 256, never)'),
)


def option_key(flag):
    """Return the config-file key (and Settings field) of a command-line option.

    :param str flag: e.g. ``--cache-max``
    :return: e.g. ``cache_max``
    :rtype: str
    """
    return flag[2:].replace('-', '_')


def settings_from_args(argv, config_path):
    """Resolve the settings from the command line, then the config file, then the built-in defaults.

    :param list argv: arguments (``None`` for ``sys.argv[1:]``)
    :param str config_path: config file (it need not exist)
    :return: the settings
    :rtype: Settings
    """
    ap = argparse.ArgumentParser(prog='biggallery', description='Browse a folder tree of images in the browser.',
                                 epilog=f'Every option can also be set in {config_path} (see config.yaml.example).')
    ap.add_argument('path', nargs='?', default='.', help='root folder (default: current directory)')
    for flag, _, _, help_text in OPTIONS:
        ap.add_argument(flag, help=help_text)
    args = ap.parse_args(argv)
    try:
        config = configfile.load(config_path)
    except configfile.ConfigError as exc:
        ap.error(str(exc))
    known = [option_key(flag) for flag, *_ in OPTIONS]
    unknown = sorted(set(config) - set(known))
    if unknown:
        ap.error(f'{config_path}: unknown settings {", ".join(unknown)} (known: {", ".join(known)})')
    values = {}
    for flag, parse, default, _ in OPTIONS:
        key = option_key(flag)
        given = getattr(args, key)
        source, text = (flag, given) if given is not None else (f'{config_path}: {key}', config.get(key))
        if text is None:
            values[key] = default
            continue
        try:
            values[key] = parse(str(text))  # str(): a hand-written list or mapping fails as text
        except ValueError as exc:
            ap.error(f'{source}: {exc}')
    try:
        root = vfs.canonical_root(args.path)
    except OSError as exc:
        ap.error(f'cannot open {args.path}: {exc.strerror}')
    cache_dir = os.path.join(os.path.expanduser('~/Library/Caches'), 'biggallery')
    return Settings(root=root, cache_dir=cache_dir, **values)


def main(argv=None):
    """Parse arguments and serve the gallery until interrupted.

    :param list argv: arguments (defaults to ``sys.argv[1:]``)
    :return: exit status
    :rtype: int
    """
    settings = settings_from_args(argv, CONFIG_PATH)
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
