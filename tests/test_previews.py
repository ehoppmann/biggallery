import asyncio
import os
import time
import zipfile

import pytest

from biggallery import vfs
from biggallery.executors import DeviceDown, Executors
from biggallery.listing import ListingService
from biggallery.previews import PreviewService


class CountingExecutors(Executors):
    """Counts run_io calls by function name, optionally slowing directory scans or failing them."""

    def __init__(self, scan_delay=0.0, scan_down=False):
        super().__init__()
        self.calls = []
        self.scan_delay = scan_delay
        self.scan_down = scan_down

    async def run_io(self, dev, fn, *args):
        self.calls.append(fn.__name__)
        if fn is vfs.scan_dir and self.scan_delay:
            await asyncio.sleep(self.scan_delay)
        if fn is vfs.scan_dir and self.scan_down:
            raise DeviceDown('down')
        return await super().run_io(dev, fn, *args)


def files(base, *names):
    for name in names:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x')


def archive(path, *names):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as z:
        for name in names:
            z.writestr(name, b'x')


def service(root, ex=None, cache=None):
    ex = ex or Executors()
    listings = ListingService(vfs.canonical_root(str(root)), ex, os.stat(root).st_dev, lambda *a: None, cache=cache)
    return PreviewService(listings.root, ex, listings, cache)


def names(sources):
    return ['/'.join(s.rel + ((s.member.name,) if isinstance(s, vfs.ZipSource) else ())) for s in sources]


def pick(svc, rel, inner=None, wanted=lambda: True):
    root = svc._root
    return asyncio.run(svc.sources(vfs.Location(tuple(rel), inner), os.stat(root).st_dev, wanted))


def test_own_images_then_children_depth_first_one_level(tmp_path):
    files(tmp_path / 'top', 'z.jpg', 'a_empty/deeper/x.jpg', 'b/b2.jpg', 'b/b1.jpg', 'd/d1.jpg')
    archive(tmp_path / 'top' / 'c.zip', 'c1.jpg')
    assert names(pick(service(tmp_path), ['top'])) == ['top/z.jpg', 'top/b/b1.jpg', 'top/b/b2.jpg', 'top/c.zip/c1.jpg']


def test_an_archive_child_gives_what_its_own_tile_shows(tmp_path):
    archive(tmp_path / 'Comics' / 'one.cbz', *[f'Vol 1/p{i}.jpg' for i in range(1, 6)])
    assert names(pick(service(tmp_path), ['Comics'])) == [f'Comics/one.cbz/Vol 1/p{i}.jpg' for i in range(1, 5)]


def test_archives_use_inner_folders_and_skip_nested_archives(tmp_path):
    archive(tmp_path / 'a.zip', 'a_nested.cbz', 'pages/p1.jpg', 'pages/deeper/x.jpg', 'top.jpg')
    assert names(pick(service(tmp_path), ['a.zip'], ())) == ['a.zip/top.jpg', 'a.zip/pages/p1.jpg']


def test_at_most_16_children_are_read_one_call_each(tmp_path):
    for i in range(1, 18):
        (tmp_path / 'top' / f's{i:02d}').mkdir(parents=True)
    files(tmp_path / 'top', 's17/late.jpg')
    ex = CountingExecutors()
    assert pick(service(tmp_path, ex), ['top']) == []
    assert ex.calls.count('scan_dir') == 16 and ex.calls.count('scan') == 1
    files(tmp_path / 'top', 's16/in_reach.jpg')
    assert names(pick(service(tmp_path), ['top'])) == ['top/s16/in_reach.jpg']


def test_a_child_on_another_device_keeps_its_device(tmp_path, monkeypatch):
    files(tmp_path / 'top', 'mnt/m.jpg')
    real = vfs.scan_dir

    def scan_dir(root, rel, progress=None):
        dev, mtime_ns, entries = real(root, rel, progress)
        return (4242 if rel[-1:] == ('mnt',) else dev), mtime_ns, entries
    monkeypatch.setattr(vfs, 'scan_dir', scan_dir)
    [source] = pick(service(tmp_path), ['top'])
    assert source.dev == 4242


def test_an_unreadable_child_is_skipped_until_it_can_be_read(tmp_path):
    files(tmp_path / 'top', 'a/a1.jpg', 'b/b1.jpg')
    os.chmod(tmp_path / 'top' / 'a', 0)
    svc = service(tmp_path)
    try:
        assert names(pick(svc, ['top'])) == ['top/b/b1.jpg']
        assert names(pick(svc, ['top'])) == ['top/b/b1.jpg']
    finally:
        os.chmod(tmp_path / 'top' / 'a', 0o755)
    assert names(pick(svc, ['top'])) == ['top/a/a1.jpg', 'top/b/b1.jpg']


def test_a_damaged_archive_child_is_retried(tmp_path):
    files(tmp_path / 'top', 'b/b1.jpg')
    (tmp_path / 'top' / 'a.zip').write_bytes(b'PK not really')
    svc = service(tmp_path)
    assert names(pick(svc, ['top'])) == ['top/b/b1.jpg']
    archive(tmp_path / 'top' / 'a.zip', 'a1.jpg')
    assert names(pick(svc, ['top'])) == ['top/a.zip/a1.jpg', 'top/b/b1.jpg']


def test_a_child_on_a_down_device_fails_the_tile_and_is_not_remembered(tmp_path):
    files(tmp_path / 'top', 'b/b1.jpg')
    svc = service(tmp_path, CountingExecutors(scan_down=True))
    with pytest.raises(DeviceDown):
        pick(svc, ['top'])
    assert not svc._memo


def test_concurrent_requests_share_one_computation(tmp_path):
    files(tmp_path / 'top', 'b/b1.jpg', 'c/c1.jpg')
    ex = CountingExecutors(scan_delay=0.02)
    svc = service(tmp_path, ex)

    async def both():
        loc, dev = vfs.Location(('top',)), os.stat(tmp_path).st_dev
        return await asyncio.gather(svc.sources(loc, dev, lambda: True), svc.sources(loc, dev, lambda: True))
    first, second = asyncio.run(both())
    assert names(first) == names(second) == ['top/b/b1.jpg', 'top/c/c1.jpg'] and ex.calls.count('scan_dir') == 2


def test_choices_are_reused_until_something_read_for_them_changes(tmp_path):
    files(tmp_path / 'top', 'b/b2.jpg')
    archive(tmp_path / 'top' / 'c.zip', 'c1.jpg')
    ex = CountingExecutors()
    svc = service(tmp_path, ex)

    async def scenario():
        loc, dev = vfs.Location(('top',)), os.stat(tmp_path).st_dev
        first = names(await svc.sources(loc, dev, lambda: True))
        ex.calls.clear()
        again = names(await svc.sources(loc, dev, lambda: True))
        reused = list(ex.calls)
        time.sleep(0.01)
        files(tmp_path / 'top', 'b/b1.jpg')
        added = names(await svc.sources(loc, dev, lambda: True))
        archive(tmp_path / 'top' / 'c.zip', 'c0.jpg')
        replaced = names(await svc.sources(loc, dev, lambda: True))
        return first, again, reused, added, replaced
    first, again, reused, added, replaced = asyncio.run(scenario())
    assert first == again == ['top/b/b2.jpg', 'top/c.zip/c1.jpg'] and reused == ['_unchanged']
    assert added == ['top/b/b1.jpg', 'top/b/b2.jpg', 'top/c.zip/c1.jpg']
    assert replaced == ['top/b/b1.jpg', 'top/b/b2.jpg', 'top/c.zip/c0.jpg']


def test_a_new_run_recomputes_folders_but_reuses_stored_archive_choices(tmp_path, cache, monkeypatch):
    files(tmp_path / 'top', 'b/b1.jpg')
    archive(tmp_path / 'a.zip', 'pages/p1.jpg')
    assert names(pick(service(tmp_path, cache=cache), ['top'])) == ['top/b/b1.jpg']
    assert names(pick(service(tmp_path, cache=cache), ['a.zip'], ())) == ['a.zip/pages/p1.jpg']
    assert cache.flush()
    ex = CountingExecutors()
    assert names(pick(service(tmp_path, ex, cache), ['top'])) == ['top/b/b1.jpg']
    # The folder's own stored listing is reused (its mtime is unchanged); its subfolder is read again.
    assert 'scan_dir' in ex.calls and 'scan' not in ex.calls

    def no_parsing(*args):
        raise AssertionError('archive parsed again')
    monkeypatch.setattr(vfs, 'zip_tree', no_parsing)
    [stored] = pick(service(tmp_path, cache=cache), ['a.zip'], ())
    assert stored.member.name == 'pages/p1.jpg' and stored.dev == os.stat(tmp_path).st_dev
    monkeypatch.undo()
    archive(tmp_path / 'a.zip', 'pages/p0.jpg', 'pages/p1.jpg')
    assert names(pick(service(tmp_path, cache=cache), ['a.zip'], ())) == ['a.zip/pages/p0.jpg', 'a.zip/pages/p1.jpg']


def test_a_never_opened_folder_can_be_previewed(tmp_path):
    files(tmp_path / 'top' / 'sub', 'x.jpg')
    assert names(pick(service(tmp_path), ['top', 'sub'])) == ['top/sub/x.jpg']


def test_slow_choices_finish_while_wanted_and_stop_when_not(tmp_path):
    for i in range(4):
        files(tmp_path / 'top', f's{i}/x.jpg')
    ex = CountingExecutors(scan_delay=0.05)
    svc = service(tmp_path, ex)
    loc, dev = vfs.Location(('top',)), os.stat(tmp_path).st_dev

    async def waited_too_long():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(svc.sources(loc, dev, lambda: True), 0.02)
        while svc._work:
            await asyncio.sleep(0.01)
        ex.calls.clear()
        return names(await svc.sources(loc, dev, lambda: True)), list(ex.calls)
    found, calls = asyncio.run(waited_too_long())
    assert len(found) == 4 and calls == ['_unchanged']

    wanted = [True]
    svc = service(tmp_path, ex)

    async def abandoned():
        task = asyncio.ensure_future(svc.sources(loc, dev, lambda: wanted[0]))
        await asyncio.sleep(0.07)
        wanted[0] = False
        return await task
    ex.calls.clear()
    assert asyncio.run(abandoned()) is None
    assert ex.calls.count('scan_dir') < 4 and not svc._memo
