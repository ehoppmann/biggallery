"""Command line entry point: ``python -m biggallery [PATH]``."""
import argparse
import os
import sys
from typing import Callable, NamedTuple

if sys.platform == 'win32':
    sys.exit('biggallery runs on macOS and Linux; on Windows, try it under WSL2 (untested).')

os.environ.setdefault('VIPS_CONCURRENCY', '1')

import uvicorn  # noqa: E402

from biggallery import configfile, vfs  # noqa: E402
from biggallery.config import DEFAULT_PORT, Settings  # noqa: E402
from biggallery.server import create_app  # noqa: E402
from biggallery.utils import at_least, bind_address, bind_free_port, parse_address, parse_size, user_dirs  # noqa: E402

_config_home, _cache_home = user_dirs()
CONFIG_PATH = os.path.join(_config_home, 'biggallery', 'config.yaml')
CACHE_DIR = os.path.join(_cache_home, 'biggallery')


class Option(NamedTuple):
    """A command-line option; the config file may set it under :attr:`key`, which is also the Settings field."""

    flag: str
    metavar: str
    parse: Callable
    default: str  # written as in the config file
    help: str

    @property
    def key(self):
        """The config-file key: the flag's name with underscores (``--cache-max`` -> ``cache_max``).

        :rtype: str
        """
        return self.flag[2:].replace('-', '_')


# config.yaml.example and README.md document every option with its default (a test keeps them in step).
OPTIONS = (
    Option('--cache-max', 'SIZE', parse_size, '20G', 'thumbnail cache cap (K/M/G/T, binary)'),
    Option('--lookahead-screens', 'N', at_least(float), '1', 'screens of thumbnails prepared above and below the view'),
    Option('--names-from', 'PX', at_least(int, 32), '120',
           'show file names under thumbnails from this cell size in CSS px, at least 32 (above 256: never)'),
)


def settings_from_args(argv, config_path):
    """Resolve the settings: the command line wins over the config file, which wins over the defaults.

    :param list argv: arguments (``None`` for ``sys.argv[1:]``)
    :param str config_path: config file (it need not exist; it is only ever read)
    :return: the settings
    :rtype: Settings
    """
    ap = argparse.ArgumentParser(prog='biggallery', description='Browse a folder tree of images in the browser.',
                                 epilog=f'Every option except --listen can also be set in {config_path} '
                                        '(see config.yaml.example).')
    ap.add_argument('path', nargs='?', default='.', help='root folder (default: current directory)')
    for option in OPTIONS:
        ap.add_argument(option.flag, metavar=option.metavar, help=f'{option.help} (default {option.default})')
    ap.add_argument('--listen', metavar='IP:PORT',
                    help='IPv4 address and port to listen on, e.g. 0.0.0.0:20000 for every network interface; there is '
                         f'no password (default: 127.0.0.1, first free port from {DEFAULT_PORT})')
    args = ap.parse_args(argv)
    try:
        from_file = configfile.load(config_path)
    except configfile.ConfigError as exc:
        ap.error(str(exc))
    known = [option.key for option in OPTIONS]
    unknown = sorted(set(from_file) - set(known))
    if unknown:
        ap.error(f'{config_path}: unknown settings {", ".join(unknown)} (known: {", ".join(known)})')
    values = {}
    for option in OPTIONS:
        # Later sources win; every value given is checked, even one the command line overrides.
        for source, text in (('default', option.default), (f'{config_path}: {option.key}', from_file.get(option.key)),
                             (option.flag, getattr(args, option.key))):
            if text is None:
                continue
            try:
                values[option.key] = option.parse(text)
            except ValueError as exc:
                ap.error(f'{source}: {exc}')
    if args.listen is not None:
        try:
            values['listen'] = parse_address(args.listen)
        except ValueError as exc:
            ap.error(f'--listen: {exc}')
    try:
        root = vfs.canonical_root(args.path)
    except OSError as exc:
        ap.error(f'cannot open {args.path}: {exc.strerror}')
    return Settings(root=root, cache_dir=CACHE_DIR, **values)


def main(argv=None):
    """Parse arguments and serve the gallery until interrupted.

    :param list argv: arguments (defaults to ``sys.argv[1:]``)
    :return: exit status
    :rtype: int
    """
    settings = settings_from_args(argv, CONFIG_PATH)
    try:
        sock = bind_address(*settings.listen) if settings.listen else bind_free_port(DEFAULT_PORT)
    except OSError as exc:
        sys.exit(f'biggallery: {exc.strerror}')
    ip, port = sock.getsockname()
    app = create_app(settings)
    print(f'biggallery: serving {vfs.display_name(settings.root)} '
          f'(thumbnail cache cap {settings.cache_max / 1024 ** 3:.1f} GiB)\n'
          f'  open http://{ip}:{port}/', flush=True)
    if not ip.startswith('127.'):
        print(f'  warning: anyone who can reach {ip}:{port} can view and download these photos; there is no password',
              flush=True)
    server_config = uvicorn.Config(app, ws_per_message_deflate=False, log_level='warning', lifespan='on')
    uvicorn.Server(server_config).run(sockets=[sock])
    return 0


if __name__ == '__main__':
    sys.exit(main())
