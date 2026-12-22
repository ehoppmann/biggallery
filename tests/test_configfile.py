import contextlib
import dataclasses
import io
import pathlib
import re

import pytest
import uvicorn

from biggallery import configfile
from biggallery.__main__ import OPTIONS, main, settings_from_args
from biggallery.config import DEFAULT_CACHE_MAX, Settings

REPO = pathlib.Path(__file__).resolve().parent.parent


def test_missing_and_empty_files_mean_no_settings(tmp_path):
    assert configfile.load(str(tmp_path / 'none.yaml')) == {}
    (tmp_path / 'empty.yaml').write_text('')
    assert configfile.load(str(tmp_path / 'empty.yaml')) == {}


@pytest.mark.parametrize('text, message', [
    ('cache_max: [unclosed', 'config.yaml'),
    ('- a list\n- of things\n', 'config.yaml: expected settings'),
    ('cache_max: [1, 2]\n', 'config.yaml: cache_max: expected a single value'),
    ('cache_max: 1G\ncache_max: 2G\n', "'cache_max' is set twice"),
])
def test_unreadable_files_name_the_file(tmp_path, text, message):
    path = tmp_path / 'config.yaml'
    path.write_text(text)
    with pytest.raises(configfile.ConfigError, match=re.escape(message)):
        configfile.load(str(path))


def test_the_command_line_wins_over_the_file_and_the_file_over_defaults(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('cache_max: 512MiB\nlookahead_screens: 2.5\nnames_from: 200\n')
    settings = settings_from_args([str(tmp_path)], str(path))
    assert (settings.cache_max, settings.lookahead_screens, settings.names_from) == (512 * 1024 ** 2, 2.5, 200)
    settings = settings_from_args([str(tmp_path), '--cache-max', '1G'], str(path))
    assert (settings.cache_max, settings.lookahead_screens) == (1024 ** 3, 2.5)
    assert path.read_text() == 'cache_max: 512MiB\nlookahead_screens: 2.5\nnames_from: 200\n'


def test_nothing_is_written_and_defaults_apply_without_a_file(tmp_path):
    path = tmp_path / 'config.yaml'
    settings = settings_from_args([str(tmp_path), '--cache-max', '2G'], str(path))
    assert settings.cache_max == 2 * 1024 ** 3 and not path.exists()
    assert settings_from_args([str(tmp_path)], str(path)).cache_max == DEFAULT_CACHE_MAX == 20 * 1024 ** 3


def test_yaml_number_forms_are_read_as_text(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('cache_max: 010\n')
    assert settings_from_args([str(tmp_path)], str(path)).cache_max == 10


@pytest.mark.parametrize('argv_extra, content, message', [
    (['--cache-max', 'lots'], '', "--cache-max: not a size: 'lots'"),
    (['--lookahead-screens', '-1'], '', "--lookahead-screens: must be a number of at least 0: '-1'"),
    (['--lookahead-screens', 'inf'], '', "--lookahead-screens: must be a number of at least 0: 'inf'"),
    (['--names-from', '1.5'], '', "--names-from: not a whole number: '1.5'"),
    (['--names-from', '12'], '', "--names-from: must be a whole number of at least 32: '12'"),
    (['--listen', 'nas.local:80'], '', '--listen: not an IPv4 address and port'),
    ([], 'listen: 0.0.0.0:20000\n', 'config.yaml: unknown settings listen'),
    ([], 'cache_max: lots\n', "config.yaml: cache_max: not a size: 'lots'"),
    ([], 'lookahead_screens: nan\n', "config.yaml: lookahead_screens: must be a number of at least 0: 'nan'"),
    (['--cache-max', '1G'], 'cache_max: lots\n', "config.yaml: cache_max: not a size: 'lots'"),
    ([], 'cache_max: [unclosed', 'config.yaml'),
    ([], 'cache_mx: 2G\n', 'config.yaml: unknown settings cache_mx (known: cache_max, lookahead_screens'),
])
def test_bad_settings_exit_with_an_error_naming_their_source(tmp_path, capsys, argv_extra, content, message):
    path = tmp_path / 'config.yaml'
    path.write_text(content)
    with pytest.raises(SystemExit):
        settings_from_args([str(tmp_path), *argv_extra], str(path))
    assert message in capsys.readouterr().err


def test_every_option_is_a_setting_and_documented_with_its_default():
    example = (REPO / 'config.yaml.example').read_text()
    readme = (REPO / 'README.md').read_text()
    fields = {field.name: field.default for field in dataclasses.fields(Settings)}
    for option in OPTIONS:
        assert option.parse(option.default) == fields[option.key]
        assert re.search(rf'^# {option.key}: {re.escape(option.default)}$', example, re.MULTILINE), option.key
        row = rf'^\| `{option.flag}` \| `{option.key}` \| `{re.escape(option.default)}` \|'
        assert re.search(row, readme, re.MULTILINE), f'README.md has no table row for {option.flag}'


def test_listen_is_set_on_the_command_line_only(tmp_path):
    path = str(tmp_path / 'none.yaml')
    assert settings_from_args([str(tmp_path)], path).listen is None
    assert settings_from_args([str(tmp_path), '--listen', '0.0.0.0:20000'], path).listen == ('0.0.0.0', 20000)


def test_help_lists_exactly_the_documented_options():
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        settings_from_args(['--help'], 'unused.yaml')
    flags = {option.flag for option in OPTIONS} | {'--help', '--listen'}
    assert set(re.findall(r'--[a-z][a-z-]+', out.getvalue())) == flags


def test_the_example_shows_the_defaults(tmp_path):
    # Uncommenting every setting in the example must not change anything.
    example = (REPO / 'config.yaml.example').read_text()
    path = tmp_path / 'config.yaml'
    path.write_text(re.sub(r'^# (\w+: )', r'\1', example, flags=re.MULTILINE))
    assert settings_from_args([str(tmp_path)], str(path)) == settings_from_args([str(tmp_path)], str(tmp_path / 'x'))


def test_the_startup_line_shows_a_root_that_is_not_utf8(monkeypatch, capsys):
    monkeypatch.setattr('biggallery.__main__.settings_from_args',
                        lambda *args: Settings(root='/photos/bad\udcff', cache_dir='unused'))
    monkeypatch.setattr(uvicorn.Server, 'run', lambda self, sockets: sockets[0].close())
    assert main([]) == 0
    assert 'serving /photos/bad\ufffd ' in capsys.readouterr().out
