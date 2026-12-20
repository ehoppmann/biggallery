import unicodedata

import pytest

from biggallery.utils import content_hash, natural_sort_key, parse_size, write_atomic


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


def test_write_atomic_replaces_the_file_and_leaves_no_temporaries(tmp_path):
    path = tmp_path / 'sub' / 'f.txt'
    write_atomic(str(path), b'one')
    write_atomic(str(path), b'two')
    assert path.read_bytes() == b'two' and [p.name for p in path.parent.iterdir()] == ['f.txt']


def test_write_atomic_cleans_up_when_the_replace_fails(tmp_path):
    (tmp_path / 'taken').mkdir()
    with pytest.raises(OSError):
        write_atomic(str(tmp_path / 'taken'), b'x')
    assert [p.name for p in tmp_path.iterdir()] == ['taken']
