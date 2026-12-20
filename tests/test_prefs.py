import os

import pytest

from biggallery import prefs
from biggallery.__main__ import settings_from_args
from biggallery.config import DEFAULT_CACHE_MAX


def test_missing_and_empty_files_mean_no_preferences(tmp_path):
    assert prefs.load(str(tmp_path / 'none.yaml')) == {}
    (tmp_path / 'empty.yaml').write_text('')
    assert prefs.load(str(tmp_path / 'empty.yaml')) == {}


@pytest.mark.parametrize('text', ['cache_max: [unclosed', '- a list\n- of things\n'])
def test_unreadable_preferences_name_the_file(tmp_path, text):
    path = tmp_path / 'config.yaml'
    path.write_text(text)
    with pytest.raises(prefs.PrefsError, match='config.yaml'):
        prefs.load(str(path))


def test_save_merges_and_creates_the_directory(tmp_path):
    path = str(tmp_path / 'Preferences' / 'biggallery' / 'config.yaml')
    prefs.save(path, {'other': 'kept'})
    prefs.save(path, {'cache_max': '512MiB'})
    assert prefs.load(path) == {'other': 'kept', 'cache_max': '512MiB'}
    assert os.listdir(os.path.dirname(path)) == ['config.yaml']


def test_a_given_cache_max_is_saved_as_typed_and_used_later(tmp_path):
    path = str(tmp_path / 'config.yaml')
    assert settings_from_args([str(tmp_path), '--cache-max', '512MiB'], path).cache_max == 512 * 1024 ** 2
    assert open(path).read() == 'cache_max: 512MiB\n'
    assert settings_from_args([str(tmp_path)], path).cache_max == 512 * 1024 ** 2
    assert settings_from_args([str(tmp_path), '--cache-max', '1G'], path).cache_max == 1024 ** 3
    assert settings_from_args([str(tmp_path)], path).cache_max == 1024 ** 3


def test_default_cap_without_saved_value_is_20_gib(tmp_path):
    settings = settings_from_args([str(tmp_path)], str(tmp_path / 'config.yaml'))
    assert settings.cache_max == DEFAULT_CACHE_MAX == 20 * 1024 ** 3


def test_a_hand_written_number_of_bytes_works(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('cache_max: 1048576\n')
    assert settings_from_args([str(tmp_path)], str(path)).cache_max == 1048576


@pytest.mark.parametrize('argv_extra, saved, message', [
    (['--cache-max', 'lots'], '', "--cache-max: not a size: 'lots'"),
    ([], 'cache_max: lots\n', "config.yaml: cache_max: not a size: 'lots'"),
    ([], 'cache_max: [unclosed', 'config.yaml'),
])
def test_bad_sizes_exit_with_an_error(tmp_path, capsys, argv_extra, saved, message):
    path = tmp_path / 'config.yaml'
    path.write_text(saved)
    with pytest.raises(SystemExit):
        settings_from_args([str(tmp_path), *argv_extra], str(path))
    assert message in capsys.readouterr().err


def test_a_save_failure_only_warns(tmp_path, capsys):
    blocker = tmp_path / 'not-a-dir'
    blocker.write_text('')
    settings = settings_from_args([str(tmp_path), '--cache-max', '2G'], str(blocker / 'config.yaml'))
    assert settings.cache_max == 2 * 1024 ** 3
    assert 'not saved' in capsys.readouterr().err
