"""Which images fill a container tile's preview slots, and how long a choice is reused.

A tile shows its container's own images first, in natural order. If there are fewer than PREVIEW_SLOTS, the
container's openable children are read in listing order, at most PREVIEW_SUBFOLDERS of them: a subfolder gives its
direct images and an archive gives what its own tile shows. Inside an archive the children are its inner folders
(nested archives are never opened).

A choice records *stamps* of everything read for it (directory mtimes, archive sizes and mtimes), taken by the reads
themselves, and is reused while a stat of each still matches. Choices for archives are also stored in the cache
database (in the listings table, under PREVIEW_KEY_PREFIX) and survive restarts; choices for folders last for this
run. Each directory read or archive open is its own ``run_io`` call, so the per-device gate only ever sees single
filesystem operations, and a computation stops between reads once nobody wants its tile any more.
"""
import asyncio
import collections
import heapq
from typing import NamedTuple

from biggallery import vfs
from biggallery.config import PREVIEW_MEMO_ENTRIES, PREVIEW_SLOTS, PREVIEW_SUBFOLDERS
from biggallery.executors import DeviceDown
from biggallery.utils import natural_sort_key

PREVIEW_KEY_PREFIX = 'preview/'


class _Picks(NamedTuple):
    sources: tuple
    stamps: tuple  # (rel, is_directory, stamp, ((child name, is_directory, stamp), ...))
    dev: int


class _Work:
    __slots__ = ('task', 'wanted')

    def __init__(self, wanted):
        self.task = None
        self.wanted = [wanted]

    def still_wanted(self):
        return any(wanted() for wanted in self.wanted)


def _first_images(entries, k):
    return heapq.nsmallest(k, (e for e in entries if e[1] == vfs.KIND_IMAGE), key=lambda e: natural_sort_key(e[0]))


def _archive_members(tree, inner):
    entries = tree.folder(inner)
    picked = _first_images(entries, PREVIEW_SLOTS)
    subfolders = sorted((e[0] for e in entries if e[1] == vfs.KIND_DIR), key=natural_sort_key)
    for name in subfolders[:PREVIEW_SUBFOLDERS]:
        if len(picked) >= PREVIEW_SLOTS:
            break
        picked += _first_images(tree.folders.get(inner + (name,), ()), PREVIEW_SLOTS - len(picked))
    return [member for _, _, member in picked]


def _unchanged(root, stamps):
    rel, directory, own, children = stamps
    now, inside = vfs.stamps(root, rel, directory, [(name, is_dir) for name, is_dir, _ in children])
    return now == own and inside == [value for _, _, value in children]


class PreviewService:
    """Chooses (and remembers) the images shown on container tiles.

    :param str root: canonical root
    :param executors: :class:`biggallery.executors.Executors`
    :param listings: :class:`biggallery.listing.ListingService` (folder listings, location ids)
    :param cache: optional :class:`biggallery.cache.Cache` keeping archive choices across runs
    """

    def __init__(self, root, executors, listings, cache=None):
        self._root = root
        self._ex = executors
        self._listings = listings
        self._cache = cache
        self._memo = collections.OrderedDict()
        self._work = {}

    async def sources(self, loc, dev, wanted):
        """Return the sources of the images to show on the tile of container ``loc``.

        :param vfs.Location loc: a folder or archive (or a folder inside one)
        :param int dev: device of the directory holding ``loc``; folders find their own device
        :param wanted: callable returning whether the tile is still wanted; once no caller wants it, the
            computation stops between reads
        :return: up to PREVIEW_SLOTS sources in display order, or None if the computation was abandoned
        :rtype: list | None
        :raises DeviceDown: if the container's device is down
        :raises OSError: if the container cannot be read
        """
        picks = await self._picks(loc, dev, wanted)
        return None if picks is None else list(picks.sources)

    async def _picks(self, loc, dev, wanted):
        loc_id = self._listings.register(loc)
        work = self._work.get(loc_id)
        if work is not None and not work.task.done():
            if self._ex.is_down(dev):
                raise DeviceDown(f'device {dev} is not responding')
            work.wanted.append(wanted)
        else:
            work = self._work[loc_id] = _Work(wanted)
            work.task = asyncio.ensure_future(self._compute(loc_id, loc, dev, work))
            work.task.add_done_callback(lambda task: self._finished(loc_id, work, task))
        return await asyncio.shield(work.task)

    def _finished(self, loc_id, work, task):
        if self._work.get(loc_id) is work:
            del self._work[loc_id]
        if not task.cancelled():
            task.exception()  # retrieved here, raised to every waiter

    async def _compute(self, loc_id, loc, dev, work):
        known = self._memo.get(loc_id)
        if known is not None:
            if await self._ex.run_io(known.dev, _unchanged, self._root, known.stamps):
                self._memo.move_to_end(loc_id)
                if loc.inner is not None and self._cache is not None:
                    self._cache.touch_listing(PREVIEW_KEY_PREFIX + loc_id)
                return known
            if not work.still_wanted():
                return None
        if loc.inner is None:
            picks = await self._folder(loc_id, work)
        else:
            picks = await self._archive(loc_id, loc, dev, work, try_stored=known is None)
        if picks is not None:
            self._memo[loc_id] = picks
            self._memo.move_to_end(loc_id)
            while len(self._memo) > PREVIEW_MEMO_ENTRIES:
                self._memo.popitem(last=False)
        return picks

    async def _folder(self, loc_id, work):
        listing = await self._listings.get_validated(loc_id)
        first = listing.n_containers
        sources = [listing.source(self._root, i) for i in range(first, min(len(listing), first + PREVIEW_SLOTS))]
        children = []
        for index in [i for i in range(first) if listing.kinds[i] in vfs.OPENABLE_KINDS][:PREVIEW_SUBFOLDERS]:
            if len(sources) >= PREVIEW_SLOTS:
                break
            if not work.still_wanted():
                return None
            child, is_dir = listing.child_location(index), listing.kinds[index] == vfs.KIND_DIR
            try:
                if is_dir:
                    dev, mtime_ns, entries = await self._ex.run_io(listing.dev, vfs.scan_dir, self._root, child.rel)
                    sources += [vfs.FileSource(dev, self._root, child.rel + (name,))
                                for name, _ in _first_images(entries, PREVIEW_SLOTS - len(sources))]
                    stamp = (mtime_ns,)
                else:
                    picks = await self._picks(child, listing.dev, work.still_wanted)
                    if picks is None:
                        return None
                    sources += picks.sources[:PREVIEW_SLOTS - len(sources)]
                    stamp = picks.stamps[2]
            except DeviceDown:
                raise
            except (OSError, vfs.SourceError):
                stamp = None  # retried once it can be opened (or, for a damaged archive, on every request)
            children.append((listing.names[index], is_dir, stamp))
        return _Picks(tuple(sources), (listing.loc.rel, True, listing.validator, tuple(children)), listing.dev)

    async def _archive(self, loc_id, loc, dev, work, try_stored):
        key = PREVIEW_KEY_PREFIX + loc_id
        if try_stored and self._cache is not None:
            stored = await self._ex.run_cpu(self._cache.get_listing, key)
            if stored is not None:
                stamp = tuple(stored['stamp'])
                if await self._ex.run_io(dev, vfs.stamp, self._root, loc.rel, False) == stamp:
                    self._cache.touch_listing(key)
                    return self._archive_picks(loc, [vfs.Member(*m) for m in stored['members']], stamp, dev)
                if not work.still_wanted():
                    return None
        tree = await self._ex.run_io(dev, vfs.zip_tree, self._root, loc.rel)
        members = _archive_members(tree, loc.inner)
        if self._cache is not None:
            self._cache.put_listing(key, {'stamp': list(tree.validator), 'members': [list(m) for m in members]})
        return self._archive_picks(loc, members, tree.validator, tree.dev)

    def _archive_picks(self, loc, members, stamp, dev):
        sources = tuple(vfs.ZipSource(dev, self._root, loc.rel, member) for member in members)
        return _Picks(sources, (loc.rel, False, stamp, ()), dev)
