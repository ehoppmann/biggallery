import asyncio
import base64
import json
import shutil
import zipfile

import pytest

from biggallery import protocol, thumbs, vfs
from biggallery.executors import Executors
from biggallery.jobs import ThumbJob, ThumbResult
from biggallery.listing import ListingService
from biggallery.previews import PreviewService
from conftest import ORIGIN, TEST_PORT, decode_frame
from tools.fixturelib import labelled

WS_URL = f'ws://127.0.0.1:{TEST_PORT}/ws'


def tree_of(root, name):
    return {k: [(n, kind) for n, kind, _ in v] for k, v in vfs.zip_tree(str(root), (name,)).folders.items()}


def test_tree_has_implicit_dirs_and_drops_unsafe_members(tree):
    flat = tree_of(tree, 'flat.zip')
    assert flat[()] == [('f_1.jpg', 'i'), ('f_2.jpg', 'i'), ('f_3.jpg', 'i'), ('f_4.jpg', 'i'), ('f_5.jpg', 'i'),
                        ('sub', 'd'), ('nested.cbz', 'n')]
    assert flat[('sub',)] == [('inner.jpg', 'i')]
    comic = tree_of(tree, 'comic.cbz')
    assert comic[()] == [('Comic Vol 1', 'd')] and len(comic[('Comic Vol 1',)]) == 12


def member(root, archive, name):
    archive_tree = vfs.zip_tree(str(root), (archive,))
    return vfs.ZipSource(archive_tree.dev, str(root), (archive,), archive_tree.members[name])


def test_member_reads_are_verified(tree, tmp_path):
    assert member(tree, 'flat.zip', 'sub/inner.jpg').member.name == 'sub/inner.jpg'
    assert vfs.read_member(member(tree, 'flat.zip', 'f_1.jpg'))[:2] == b'\xff\xd8'
    for name, message in (('deflate64.jpg', 'unsupported'), ('encrypted.jpg', 'encrypted')):
        with pytest.raises(vfs.SourceError, match=message):
            vfs.read_member(member(tree, 'odd.zip', name))
    bad = tmp_path / 'bad.zip'
    with zipfile.ZipFile(bad, 'w') as z:
        z.writestr('x.jpg', b'A' * 100)
    data = bytearray(bad.read_bytes())
    data[data.index(b'A' * 100)] = ord('B')
    bad.write_bytes(bytes(data))
    with pytest.raises(vfs.SourceError, match='CRC'):
        vfs.read_member(member(tmp_path, 'bad.zip', 'x.jpg'))


def test_member_validator_notices_a_rewritten_archive(tmp_path):
    path = tmp_path / 'a.zip'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('p.jpg', labelled(1, (64, 48)).jpegsave_buffer())
    src = member(tmp_path, 'a.zip', 'p.jpg')
    assert vfs.validators([src]) == [(src.member.crc, src.member.usize)]
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('p.jpg', labelled(2, (64, 48)).jpegsave_buffer())
    assert vfs.validators([src]) != [(src.member.crc, src.member.usize)]


def test_members_thumbnail(tree):
    result = thumbs.make_thumbs(ThumbJob(member(tree, 'comic.cbz', 'Comic Vol 1/page_3.jpg'), 128))
    assert isinstance(result, ThumbResult) and result.tiles[0].height == 128
    error = thumbs.make_thumbs(ThumbJob(member(tree, 'odd.zip', 'encrypted.jpg'), 64))
    assert error.kind == thumbs.ERR_DECODE


def test_listing_navigates_into_archives(tree):
    async def scenario():
        svc = ListingService(vfs.canonical_root(str(tree)), Executors(), 1, lambda *a: None)
        top = await svc.get(svc.root_id)
        comic = svc.child(svc.root_id, top.gen, top.names.index('comic.cbz'))
        inside = await svc.get(comic)
        vol = svc.child(comic, inside.gen, 0)
        pages = await svc.get(vol)
        assert pages.names[:3] == ['page_1.jpg', 'page_2.jpg', 'page_3.jpg']
        assert [c[0] for c in json.loads(pages.body)['crumbs']] == ['tree', 'comic.cbz', 'Comic Vol 1']
        src = pages.source(svc.root, 2)
        assert isinstance(src, vfs.ZipSource) and vfs.source_key(src).endswith('comic.cbz/Comic Vol 1/page_3.jpg')
        flat = await svc.get(svc.child(svc.root_id, top.gen, top.names.index('flat.zip')))
        with pytest.raises(LookupError):
            svc.child(flat.loc_id, flat.gen, flat.names.index('nested.cbz'))
    asyncio.run(scenario())


def test_members_are_served(tree, client_for):
    client = client_for(tree)
    top = client.get('/api/list').json()
    flat_loc = client.get(f'/api/open?loc={top["loc"]}&gen={top["gen"]}&index=2').json()['loc']
    flat = client.get(f'/api/list?loc={flat_loc}').json()
    i = [e[0] for e in flat['entries']].index('f_2.jpg')
    resp = client.get(f'/api/file?loc={flat_loc}&gen={flat["gen"]}&index={i}')
    assert resp.status_code == 200 and resp.headers['content-type'] == 'image/jpeg'
    with zipfile.ZipFile(tree / 'flat.zip') as z:
        assert resp.content == z.read('f_2.jpg')
    odd_loc = client.get(f'/api/open?loc={top["loc"]}&gen={top["gen"]}&index=3').json()['loc']
    odd = client.get(f'/api/list?loc={odd_loc}').json()
    j = [e[0] for e in odd['entries']].index('encrypted.jpg')
    assert client.get(f'/api/file?loc={odd_loc}&gen={odd["gen"]}&index={j}').status_code == 422


def test_container_previews_over_the_websocket(tree, client_for):
    client = client_for(tree)
    listing = client.get('/api/list').json()
    names = [e[0] for e in listing['entries']]
    n = 4
    with client.websocket_connect(WS_URL, headers=ORIGIN) as ws:
        ws.receive_text()
        ws.send_text(json.dumps({'t': 'view', 'loc': listing['loc']}))
        ws.send_text(json.dumps({'t': 'want', 'id': 1, 'loc': listing['loc'], 'gen': listing['gen'], 'tier': 64,
                                 'cols': 4, 'visible': [0, n], 'window': [0, n],
                                 'missing': base64.b64encode(bytes([0b1111])).decode(), 'seq': 0}))
        counts, children = {}, {}
        while len(counts) < 4 or sum(counts.values()) > len(children):
            frame = ws.receive_bytes()
            _, _, tier, _ = decode_frame(frame)
            for index, sub, kind, w in raw_records(frame):
                if kind == 2:
                    counts[names[index]] = w
                elif sub:
                    children[(names[index], sub)] = (kind, tier)
            ws.send_text(json.dumps({'t': 'ack', 'bytes': len(frame)}))
    assert counts == {'albums': 4, 'comic.cbz': 4, 'flat.zip': 4, 'odd.zip': 3}
    assert children[('flat.zip', 1)] == (0, 32)
    assert sorted(kind for (name, _), (kind, _) in children.items() if name == 'odd.zip') == [0, 1, 1]


def raw_records(frame):
    count = protocol.HEADER.unpack_from(frame)[-1]
    off = protocol.HEADER.size
    for _ in range(count):
        index, sub, kind, w, h, size = protocol.RECORD.unpack_from(frame, off)
        off += protocol.RECORD.size + size
        yield index, sub, kind, w


def test_preview_listing_rescans_when_the_folder_changes(tmp_path):
    root = tmp_path / 'r'
    (root / 'sub').mkdir(parents=True)
    labelled(1, (40, 30)).jpegsave(str(root / 'sub' / 'b.jpg'))

    async def scenario():
        svc = ListingService(vfs.canonical_root(str(root)), Executors(), 1, lambda *a: None)
        top = await svc.get(svc.root_id)
        sub = svc.child(svc.root_id, top.gen, 0)
        first = await svc.get_validated(sub)
        again = await svc.get_validated(sub)
        await asyncio.sleep(0.05)
        shutil.copy(root / 'sub' / 'b.jpg', root / 'sub' / 'a.jpg')
        changed = await svc.get_validated(sub)
        return first, again, changed
    first, again, changed = asyncio.run(scenario())
    assert again is first and changed.names == ['a.jpg', 'b.jpg']


def test_unexpected_zipfile_errors_become_source_errors(tmp_path, monkeypatch):
    (tmp_path / 'v.zip').write_bytes(b'PK\x05\x06' + b'\0' * 18)

    def boom(*args, **kwargs):
        raise NotImplementedError('zip file version 9.9')
    monkeypatch.setattr(zipfile, 'ZipFile', boom)
    with pytest.raises(vfs.SourceError):
        vfs.zip_tree(str(tmp_path), ('v.zip',))


def test_member_errors_carry_their_validator(tree):
    src = member(tree, 'odd.zip', 'encrypted.jpg')
    error = thumbs.make_thumbs(ThumbJob(src, 64))
    assert error.validator == (src.member.crc, src.member.usize)


def test_member_head_uses_the_directory_size(tree, client_for):
    client = client_for(tree)
    top = client.get('/api/list').json()
    flat_loc = client.get(f'/api/open?loc={top["loc"]}&gen={top["gen"]}&index=2').json()['loc']
    flat = client.get(f'/api/list?loc={flat_loc}').json()
    i = [e[0] for e in flat['entries']].index('f_3.jpg')
    head = client.head(f'/api/file?loc={flat_loc}&gen={flat["gen"]}&index={i}')
    with zipfile.ZipFile(tree / 'flat.zip') as z:
        assert head.status_code == 200 and head.content == b''
        assert head.headers['content-length'] == str(z.getinfo('f_3.jpg').file_size)


def test_viewed_listing_is_not_evicted_by_previews(tmp_path):
    root = tmp_path / 'r'
    for d in range(12):
        (root / f'd{d}').mkdir(parents=True)
        for i in range(300):
            (root / f'd{d}' / f'{i}.jpg').write_bytes(b'x')

    async def scenario():
        pinned = set()
        svc = ListingService(vfs.canonical_root(str(root)), Executors(), 1, lambda *a: None,
                             pinned=lambda: pinned, memory_bytes=200_000)
        previews = PreviewService(svc.root, Executors(), svc)
        top = await svc.get(svc.root_id)
        pinned.add(top.loc_id)
        for d in range(12):
            await previews.sources(top.child_location(d), top.dev, lambda: True)
        return svc.peek(top.loc_id)
    assert asyncio.run(scenario()) is not None
