import socket
import sys
import unicodedata

import pytest

from biggallery.utils import (bind_address, content_disposition, content_hash, natural_sort_key, parse_address,
                              parse_size, user_dirs)
from biggallery.vfs import display_name


def ordered(names):
    return sorted(names, key=natural_sort_key)


def test_numbers_compare_by_value():
    assert ordered(['img10', 'img2', 'img1']) == ['img1', 'img2', 'img10']


def test_leading_zeros_strip_before_length_prefix():
    assert ordered(['10', '007', '8']) == ['007', '8', '10']
    assert natural_sort_key('7').split('\0')[0] == natural_sort_key('007').split('\0')[0]


def test_case_insensitive_with_total_order():
    assert ordered(['b', 'A', 'a', 'B']) == ['A', 'a', 'B', 'b']


def test_nfc_and_nfd_sort_together():
    nfd = unicodedata.normalize('NFD', 'café')
    assert natural_sort_key(nfd).split('\0')[0] == natural_sort_key('café').split('\0')[0]


def test_non_ascii_digits_are_text():
    assert natural_sort_key('x\u0663').split('\0')[0] == 'x\u0663'


def test_parse_size():
    assert parse_size('10G') == 10 * 1024 ** 3
    assert parse_size('512MiB') == 512 * 1024 ** 2
    assert parse_size('1048576') == 1048576
    with pytest.raises(ValueError):
        parse_size('ten')


def test_content_hash_is_short_and_stable():
    assert content_hash(b'abc') == content_hash(b'abc')
    assert len(content_hash(b'abc')) == 16


def test_content_disposition_escapes_the_fallback_and_encodes_the_name():
    assert content_disposition('a%41"b\\c;\r\n.jpg') == (
        'attachment; filename="a_41_b_c;__.jpg"; filename*=UTF-8\'\'a%2541%22b%5Cc%3B%0D%0A.jpg')
    assert content_disposition(display_name('x\udcff.jpg')).endswith("filename*=UTF-8''x%EF%BF%BD.jpg")


def test_user_dirs_on_macos_are_under_library_and_ignore_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', '/xdg/config')
    monkeypatch.setenv('XDG_CACHE_HOME', '/xdg/cache')
    assert user_dirs() == (f'{tmp_path}/Library/Preferences', f'{tmp_path}/Library/Caches')


@pytest.mark.parametrize('value', [None, '', 'relative/dir'])
def test_user_dirs_elsewhere_default_to_dot_config_and_dot_cache(monkeypatch, tmp_path, value):
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setenv('HOME', str(tmp_path))
    for variable in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME'):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    assert user_dirs() == (f'{tmp_path}/.config', f'{tmp_path}/.cache')


def test_user_dirs_elsewhere_follow_absolute_xdg_variables(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setenv('XDG_CONFIG_HOME', '/xdg/config')
    monkeypatch.setenv('XDG_CACHE_HOME', '/xdg/cache')
    assert user_dirs() == ('/xdg/config', '/xdg/cache')


def test_parse_address():
    assert parse_address('0.0.0.0:20000') == ('0.0.0.0', 20000)
    for bad in ('0.0.0.0', '20000', ':20000', 'nas.local:80', '[::1]:80', '1.2.3:80', '127.0.0.1:65536',
                '127.0.0.1:+80'):
        with pytest.raises(ValueError, match='not an IPv4 address and port'):
            parse_address(bad)


@pytest.mark.parametrize('ip', ['127.0.0.1', '0.0.0.0'])
def test_bind_address_refuses_a_port_another_server_holds(ip):
    with socket.create_server(('127.0.0.1', 0)) as other, pytest.raises(OSError, match='already'):
        bind_address(ip, other.getsockname()[1])
