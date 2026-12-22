import os
import threading

import pytest

from biggallery import vfs


def names(entries):
    return {n: k for n, k in entries}


def test_scan_filters_and_classifies(tree):
    _, _, entries = vfs.scan_dir(str(tree), ())
    got = names(entries)
    for hidden in ('.hidden', '.dotfile.jpg', '._top_1.jpg', '.DS_Store', 'notes.txt', 'link.jpg', 'linkdir',
                   'outside.jpg'):
        assert hidden not in got
    assert got['albums'] == vfs.KIND_DIR
    assert got['comic.cbz'] == vfs.KIND_ZIP and got['flat.zip'] == vfs.KIND_ZIP
    for image in ('top_1.jpg', 'UPPER.JPG', 'anim.gif', 'pic.webp', 'pic.avif', 'corrupt.jpg'):
        assert got[image] == vfs.KIND_IMAGE


def test_canonical_root_fixes_case(tmp_path):
    (tmp_path / 'Photos').mkdir()
    if not (tmp_path / 'photos').exists():
        pytest.skip('the temporary directory is on a case-sensitive filesystem')
    assert vfs.canonical_root(str(tmp_path / 'photos')).endswith('/Photos')


def test_canonical_root_resolves_a_symlinked_root(tmp_path):
    (tmp_path / 'Photos').mkdir()
    (tmp_path / 'link').symlink_to('Photos')
    root = vfs.canonical_root(str(tmp_path / 'link'))
    assert root.endswith('/Photos') and root == vfs.canonical_root(str(tmp_path / 'Photos'))


@pytest.mark.parametrize('rel', [('link.jpg',), ('linkdir', 'alpha.png'), ('outside.jpg',)])
def test_open_below_refuses_symlinks(tree, rel):
    with pytest.raises(OSError):
        os.close(vfs.open_below(str(tree), rel, directory=False))


@pytest.mark.parametrize('rel', [('..', 'x.jpg'), ('.hidden', 'secret.jpg'), ('',), ('a/b',)])
def test_open_below_refuses_bad_components(tree, rel):
    with pytest.raises(PermissionError):
        vfs.open_below(str(tree), rel, directory=False)


def test_open_below_rejects_fifo_without_blocking(tmp_path):
    os.mkfifo(tmp_path / 'pipe.jpg')
    result = []
    t = threading.Thread(target=lambda: result.append(pytest.raises(PermissionError, vfs.open_below, str(tmp_path),
                                                                    ('pipe.jpg',), False)))
    t.start()
    t.join(5)
    assert not t.is_alive() and result


def test_location_ids_are_deterministic_and_distinct(tree):
    a = vfs.location_id(str(tree), vfs.Location(('albums',)))
    assert a == vfs.location_id(str(tree), vfs.Location(('albums',)))
    assert a != vfs.location_id(str(tree), vfs.Location(('albums',), ()))
    assert len(a) == 32


def test_display_name_replaces_undecodable_bytes():
    assert vfs.display_name('bad\udcff.jpg') == 'bad\ufffd.jpg'
