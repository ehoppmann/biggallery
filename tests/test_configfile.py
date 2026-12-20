import pathlib
import re

import pytest

from biggallery import configfile
from biggallery.__main__ import OPTIONS, option_key, settings_from_args
from biggallery.config import DEFAULT_CACHE_MAX, Settings

REPO = pathlib.Path(__file__).resolve().parent.parent


def test_missing_and_empty_files_mean_no_settings(tmp_path):
    assert configfile.load(str(tmp_path / 'none.yaml')) == {}
    (tmp_path / 'empty.yaml').write_text('')
    assert configfile.load(str(tmp_path / 'empty.yaml')) == {}


@pytest.mark.parametrize('text', ['cache_max: [unclosed', '- a list\n- of things\n'])
def test_unreadable_files_name_the_file(tmp_path, text):
    path = tmp_path / 'config.yaml'
    path.write_text(text)
    with pytest.raises(configfile.ConfigError, match='config.yaml'):
        configfile.load(str(path))


def test_the_command_line_wins_over_the_file_and_the_file_over_defaults(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('cache_max: 512MiB\nlookahead_screens: 2.5\n')
    settings = settings_from_args([str(tmp_path)], str(path))
    assert (settings.cache_max, settings.lookahead_screens) == (512 * 1024 ** 2, 2.5)
    settings = settings_from_args([str(tmp_path), '--cache-max', '1G'], str(path))
    assert (settings.cache_max, settings.lookahead_screens) == (1024 ** 3, 2.5)
    assert path.read_text() == 'cache_max: 512MiB\nlookahead_screens: 2.5\n'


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
    (['--lookahead-screens', '-1'], '', "--lookahead-screens: must not be negative: '-1'"),
    ([], 'cache_max: lots\n', "config.yaml: cache_max: not a size: 'lots'"),
    ([], 'lookahead_screens: [1, 2]\n', 'config.yaml: lookahead_screens: not a number'),
    ([], 'cache_max: [unclosed', 'config.yaml'),
    ([], 'cache_mx: 2G\n', 'config.yaml: unknown settings cache_mx (known: cache_max, lookahead_screens'),
])
def test_bad_settings_exit_with_an_error_naming_their_source(tmp_path, capsys, argv_extra, content, message):
    path = tmp_path / 'config.yaml'
    path.write_text(content)
    with pytest.raises(SystemExit):
        settings_from_args([str(tmp_path), *argv_extra], str(path))
    assert message in capsys.readouterr().err


def test_every_option_is_a_setting_and_documented():
    example = (REPO / 'config.yaml.example').read_text()
    readme = (REPO / 'README.md').read_text()
    for flag, *_ in OPTIONS:
        key = option_key(flag)
        assert key in Settings.__dataclass_fields__
        assert re.search(rf'^# {key}: \S', example, re.MULTILINE), f'{key} missing from config.yaml.example'
        assert flag in readme and f'`{key}`' in readme, f'{flag} / {key} missing from README.md'


def test_the_example_shows_the_defaults(tmp_path):
    # Uncommenting every setting in the example must not change anything.
    example = (REPO / 'config.yaml.example').read_text()
    path = tmp_path / 'config.yaml'
    path.write_text(re.sub(r'^# (\w+: )', r'\1', example, flags=re.MULTILINE))
    assert settings_from_args([str(tmp_path)], str(path)) == settings_from_args([str(tmp_path)], str(tmp_path / 'x'))
