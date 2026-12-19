import asyncio

import pytest

from biggallery import vfs
from biggallery.executors import Executors
from biggallery.listing import Listing, ListingService, StaleListing


def make(entries):
    return Listing('id', vfs.Location(()), 1, 0, entries, [])


def test_containers_first_then_images_naturally():
    listing = make([('b10.jpg', 'i'), ('b2.jpg', 'i'), ('zz', 'd'), ('a.zip', 'z'), ('Album 3', 'd')])
    assert listing.names == ['a.zip', 'Album 3', 'zz', 'b2.jpg', 'b10.jpg']
    assert listing.n_containers == 3 and listing.is_image(3) and not listing.is_image(0)


def test_gen_depends_only_on_entries():
    a = make([('x.jpg', 'i'), ('y.jpg', 'i')])
    b = make([('y.jpg', 'i'), ('x.jpg', 'i')])
    c = make([('x.jpg', 'i'), ('z.jpg', 'i')])
    assert a.gen == b.gen != c.gen


def test_body_is_json_with_display_names():
    import json
    body = json.loads(make([('bad\udcff.jpg', 'i')]).body)
    assert body['entries'] == [['bad\ufffd.jpg', 'i']] and body['gen']


def run(coro):
    return asyncio.run(coro)


def test_service_scans_navigates_and_detects_change(tmp_path):
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'a.jpg').write_bytes(b'x')
    root = vfs.canonical_root(str(tmp_path))
    notes = []

    async def scenario():
        svc = ListingService(root, Executors(), 1, lambda loc, msg: notes.append(msg))
        top = await svc.get(svc.root_id)
        assert top.names == ['sub', 'a.jpg']
        child = svc.child(svc.root_id, top.gen, 0)
        assert svc.resolve(child) == vfs.Location(('sub',))
        with pytest.raises(StaleListing):
            svc.child(svc.root_id, 'stale', 0)
        with pytest.raises(LookupError):
            svc.child(svc.root_id, top.gen, 1)
        (tmp_path / 'b.jpg').write_bytes(b'x')
        same = await svc.get(svc.root_id, recheck=True)
        assert same is top
        await asyncio.sleep(0.2)
        assert svc.peek(svc.root_id).names == ['sub', 'a.jpg', 'b.jpg']
        assert notes and notes[0]['t'] == 'listing_changed'
        body = __import__('json').loads((await svc.get(child)).body)
        assert [c[0] for c in body['crumbs']] == [tmp_path.name, 'sub']
    run(scenario())


def test_unregistered_ids_do_not_resolve(tmp_path):
    svc = ListingService(str(tmp_path), Executors(), 1, lambda *a: None)
    assert svc.resolve(vfs.location_id(str(tmp_path), vfs.Location(('x',)))) is None
