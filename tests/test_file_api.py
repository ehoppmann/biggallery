import os
import shutil
import threading
import unicodedata
import urllib.parse

import pytest

from biggallery.executors import DeviceDown, Executors
from biggallery.server import _Descriptor


@pytest.fixture
def app_tree(tmp_path, tree):
    root = tmp_path / 'copy'
    shutil.copytree(tree, root, symlinks=True)
    return root


def image_index(listing, name):
    return [e[0] for e in listing['entries']].index(name)


def test_streams_the_original_with_headers(app_tree, client_for):
    client = client_for(app_tree)
    listing = client.get('/api/list').json()
    for name, mime in (('top_1.jpg', 'image/jpeg'), ('pic.webp', 'image/webp'), ('pic.avif', 'image/avif'),
                       ('anim.gif', 'image/gif')):
        i = image_index(listing, name)
        resp = client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}')
        assert resp.status_code == 200 and resp.headers['content-type'] == mime
        assert resp.content == (app_tree / name).read_bytes()
        assert resp.headers['content-length'] == str(len(resp.content))
        assert resp.headers['x-content-type-options'] == 'nosniff'
        again = client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}',
                           headers={'if-none-match': resp.headers['etag']})
        assert again.status_code == 304


def test_rejects_stale_generations_and_non_images(app_tree, client_for):
    client = client_for(app_tree)
    listing = client.get('/api/list').json()
    i = image_index(listing, 'top_1.jpg')
    assert client.get(f'/api/file?loc={listing["loc"]}&gen=stale&index={i}').status_code == 409
    assert client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index=0').status_code == 400
    assert client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index=x').status_code == 400


def test_file_swapped_for_a_symlink_is_not_followed(app_tree, client_for):
    client = client_for(app_tree)
    listing = client.get('/api/list').json()
    i = image_index(listing, 'top_2.jpg')
    os.remove(app_tree / 'top_2.jpg')
    os.symlink('/etc/hosts', app_tree / 'top_2.jpg')
    assert client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}').status_code == 404


def test_device_down_is_503(app_tree, client_for, monkeypatch):
    client = client_for(app_tree)
    listing = client.get('/api/list').json()
    i = image_index(listing, 'top_1.jpg')

    async def down(*args):
        raise DeviceDown('share not responding')
    monkeypatch.setattr(client.app.state.components.executors, 'run_io', down)
    resp = client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}')
    assert resp.status_code == 503 and resp.headers['retry-after']


def test_head_and_revalidation_headers(app_tree, client_for):
    client = client_for(app_tree)
    listing = client.get('/api/list').json()
    i = image_index(listing, 'top_1.jpg')
    url = f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}'
    head = client.head(url)
    assert head.status_code == 200 and head.content == b''
    assert head.headers['content-length'] == str((app_tree / 'top_1.jpg').stat().st_size)
    assert client.get(url).headers['cache-control'] == 'private, no-cache'


def test_descriptors_close_off_the_event_loop():
    ex = Executors()
    r, w = os.pipe()
    closed_on = []
    real = os.close

    def spy(fd):
        closed_on.append(threading.current_thread().name)
        real(fd)
    os.close = spy
    try:
        d = _Descriptor(r, ex)
        d.close()
        d.close()
        ex.shutdown()
        ex._io.shutdown(wait=True)
    finally:
        os.close = real
        real(w)
    assert len(closed_on) == 1 and closed_on[0].startswith('bg-io')


def test_download_names_the_original_file(tree, client_for):
    client = client_for(tree)
    listing = client.get('/api/list').json()
    name = unicodedata.normalize('NFD', 'café_é.jpg')
    i = image_index(listing, name)
    url = f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}'
    assert 'content-disposition' not in client.get(url).headers
    resp = client.get(f'{url}&download=1')
    assert resp.status_code == 200 and resp.content == (tree / name).read_bytes()
    assert resp.headers['content-type'] == 'application/octet-stream'
    disposition = resp.headers['content-disposition']
    assert disposition.startswith('attachment; filename="cafe__e_.jpg"; filename*=UTF-8\'\'')
    assert urllib.parse.unquote(disposition.split("filename*=UTF-8''")[1]) == name
    head = client.head(f'{url}&download=1')
    assert head.headers['content-disposition'] == disposition and head.content == b''
    flat = client.get(f'/api/open?loc={listing["loc"]}&gen={listing["gen"]}&index=2').json()['loc']
    members = client.get(f'/api/list?loc={flat}').json()
    j = image_index(members, 'f_2.jpg')
    member = client.get(f'/api/file?loc={flat}&gen={members["gen"]}&index={j}&download=1')
    assert member.status_code == 200
    assert member.headers['content-disposition'] == 'attachment; filename="f_2.jpg"; filename*=UTF-8\'\'f_2.jpg'


def test_names_that_are_not_utf8_are_listed_and_served(app_tree, client_for):
    name = os.fsdecode(b'bad\xff.jpg')
    try:
        shutil.copyfile(app_tree / 'top_1.jpg', app_tree / name)
    except OSError:
        pytest.skip('this filesystem refuses names that are not valid UTF-8 (APFS does)')
    client = client_for(app_tree)
    listing = client.get('/api/list').json()
    i = image_index(listing, 'bad\ufffd.jpg')
    resp = client.get(f'/api/file?loc={listing["loc"]}&gen={listing["gen"]}&index={i}&download=1')
    assert resp.status_code == 200 and resp.content == (app_tree / 'top_1.jpg').read_bytes()
    assert resp.headers['content-disposition'].endswith("filename*=UTF-8''bad%EF%BF%BD.jpg")
