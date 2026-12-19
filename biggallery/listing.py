"""Sorted container listings, location ids, and the service that scans and caches them."""
import asyncio
import collections
import json

from biggallery import vfs
from biggallery.config import LISTING_MEMORY_BYTES
from biggallery.executors import DeviceDown
from biggallery.utils import content_hash, natural_sort_key


class StaleListing(LookupError):
    """Raised when a request names a listing generation that is no longer current."""


class Listing:
    """An immutable, sorted listing of one container.

    Containers (folders, zips, nested archives) come first, then images, each in natural order. Items are
    addressed by index; ``gen`` changes whenever names or kinds change.
    """

    __slots__ = ('loc_id', 'loc', 'dev', 'names', 'kinds', 'gen', 'body', 'nbytes')

    def __init__(self, loc_id, loc, dev, entries, crumbs, presorted=False):
        if presorted:
            ordered = [tuple(e) for e in entries]
        else:
            containers = sorted((e for e in entries if e[1] in vfs.CONTAINER_KINDS),
                                key=lambda e: natural_sort_key(e[0]))
            images = sorted((e for e in entries if e[1] == vfs.KIND_IMAGE), key=lambda e: natural_sort_key(e[0]))
            ordered = containers + images
        self.loc_id = loc_id
        self.loc = loc
        self.dev = dev
        self.names = [e[0] for e in ordered]
        self.kinds = ''.join(e[1] for e in ordered)
        entries_json = json.dumps([[vfs.display_name(n), k] for n, k in ordered], ensure_ascii=False,
                                  separators=(',', ':')).encode()
        self.gen = content_hash(entries_json)
        head = json.dumps({'loc': loc_id, 'gen': self.gen, 'crumbs': crumbs}, separators=(',', ':')).encode()
        self.body = head[:-1] + b',"entries":' + entries_json + b'}'
        self.nbytes = len(self.body) * 3 + 100 * len(ordered)

    def __len__(self):
        return len(self.names)

    def payload(self):
        """Return what :class:`biggallery.cache.Cache` stores to rebuild this listing without rescanning.

        :rtype: dict
        """
        return {'dev': self.dev, 'entries': [[n, k] for n, k in zip(self.names, self.kinds)]}

    def is_image(self, index):
        """Return whether item ``index`` is an image.

        :param int index: item index
        :rtype: bool
        """
        return self.kinds[index] == vfs.KIND_IMAGE

    def source(self, root, index):
        """Return the picklable source descriptor of image ``index``.

        :param str root: canonical root
        :param int index: item index
        :rtype: vfs.FileSource
        """
        return vfs.FileSource(self.dev, root, self.loc.rel + (self.names[index],))


class ListingService:
    """Scans containers on demand, caches listings in memory and maps opaque ids to locations.

    Ids are only resolvable after the user has navigated to them from the root in this run, so ids minted by
    another instance (or a previous run) are rejected.

    :param str root: canonical root
    :param executors: :class:`biggallery.executors.Executors`
    :param int root_dev: ``st_dev`` of the root directory
    :param notify: ``notify(loc_id, message)`` callback for change and scan-progress notifications
    :param cache: optional :class:`biggallery.cache.Cache` persisting listings across runs
    :param int memory_bytes: soft cap for listings kept in memory
    """

    def __init__(self, root, executors, root_dev, notify, cache=None, memory_bytes=LISTING_MEMORY_BYTES):
        self.root = root
        self._ex = executors
        self._store = cache
        self._root_dev = root_dev
        self._notify = notify
        self._memory_bytes = memory_bytes
        self._locations = {}
        self._cache = collections.OrderedDict()
        self._cached_bytes = 0
        self._scans = {}
        self.root_id = self.register(vfs.Location(()))

    def register(self, loc):
        """Make ``loc`` resolvable and return its id.

        :param vfs.Location loc: location below the root
        :return: location id
        :rtype: str
        """
        loc_id = vfs.location_id(self.root, loc)
        self._locations[loc_id] = loc
        return loc_id

    def resolve(self, loc_id):
        """Return the location for ``loc_id``, or None if it was never registered in this run.

        :param str loc_id: location id
        :rtype: vfs.Location | None
        """
        return self._locations.get(loc_id)

    def peek(self, loc_id):
        """Return the cached listing for ``loc_id`` without any I/O, or None.

        :param str loc_id: location id
        :rtype: Listing | None
        """
        return self._cache.get(loc_id)

    async def get(self, loc_id, recheck=False):
        """Return the listing for ``loc_id``, scanning if it is not cached.

        :param str loc_id: a registered location id
        :param bool recheck: if a cached listing is returned, rescan in the background and notify on change
        :rtype: Listing
        """
        cached = self._cache.get(loc_id)
        if cached is None and self._store is not None and loc_id not in self._scans:
            cached = await self._load(loc_id)
        if cached is not None:
            self._cache.move_to_end(loc_id)
            if self._store is not None:
                self._store.touch_listing(loc_id)
            if recheck:
                self._start_scan(loc_id)
            return cached
        return await self._start_scan(loc_id)

    async def _load(self, loc_id):
        payload = await self._ex.run_cpu(self._store.get_listing, loc_id)
        if payload is None or loc_id in self._cache:
            return self._cache.get(loc_id)
        loc = self._locations[loc_id]
        listing = await self._ex.run_cpu(Listing, loc_id, loc, payload['dev'], payload['entries'], self._crumbs(loc),
                                         True)
        self._put(listing)
        return listing

    def child(self, loc_id, gen, index):
        """Register and return the id of container ``index`` in listing ``loc_id``.

        :param str loc_id: parent location id
        :param str gen: generation the client saw
        :param int index: item index of an openable container
        :return: child location id
        :rtype: str
        """
        listing = self._current(loc_id, gen)
        if not 0 <= index < len(listing) or listing.kinds[index] not in vfs.OPENABLE_KINDS:
            raise LookupError('not an openable container')
        if listing.kinds[index] == vfs.KIND_ZIP:
            raise LookupError('zip archives are not supported yet')
        return self.register(vfs.Location(listing.loc.rel + (listing.names[index],)))

    def item_source(self, loc_id, gen, index):
        """Return the source of image ``index`` in listing ``loc_id`` at generation ``gen``.

        :param str loc_id: location id
        :param str gen: generation the client saw
        :param int index: item index
        :return: the source descriptor
        :rtype: vfs.FileSource
        """
        listing = self._current(loc_id, gen)
        if not 0 <= index < len(listing) or not listing.is_image(index):
            raise LookupError('not an image')
        return listing.source(self.root, index)

    def _current(self, loc_id, gen):
        listing = self._cache.get(loc_id)
        if listing is None or listing.gen != gen:
            raise StaleListing(loc_id)
        return listing

    def _start_scan(self, loc_id):
        task = self._scans.get(loc_id)
        if task is None:
            task = asyncio.ensure_future(self._scan(loc_id))
            self._scans[loc_id] = task
            task.add_done_callback(lambda t: self._scan_done(loc_id, t))
        return task

    def _scan_done(self, loc_id, task):
        self._scans.pop(loc_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if isinstance(exc, OSError) and not isinstance(exc, DeviceDown):
            gone = self._cache.pop(loc_id, None)
            if gone is not None:
                self._cached_bytes -= gone.nbytes
                self._notify(loc_id, {'t': 'listing_gone', 'loc': loc_id})
            if self._store is not None:
                self._store.delete_listing(loc_id)

    def _crumbs(self, loc):
        crumbs = [[vfs.display_name(self.root.rstrip('/').rsplit('/', 1)[-1] or '/'), self.root_id]]
        for i in range(1, len(loc.rel) + 1):
            sub = vfs.Location(loc.rel[:i])
            crumbs.append([vfs.display_name(loc.rel[i - 1]), self.register(sub)])
        return crumbs

    def _dev_hint(self, loc):
        for i in range(len(loc.rel), -1, -1):
            parent = self._cache.get(vfs.location_id(self.root, vfs.Location(loc.rel[:i])))
            if parent is not None:
                return parent.dev
        return self._root_dev

    async def _scan(self, loc_id):
        loc = self._locations[loc_id]
        crumbs = self._crumbs(loc)
        loop = asyncio.get_running_loop()

        def progress(seen):
            loop.call_soon_threadsafe(self._notify, loc_id, {'t': 'scan_progress', 'loc': loc_id, 'scanned': seen})

        def scan():
            dev, _, entries = vfs.scan_dir(self.root, loc.rel, progress)
            return Listing(loc_id, loc, dev, entries, crumbs)

        listing = await self._ex.run_io(self._dev_hint(loc), scan)
        previous = self._cache.get(loc_id)
        self._put(listing)
        if previous is None or previous.gen != listing.gen:
            if self._store is not None:
                self._store.put_listing(loc_id, listing.payload())
            if previous is not None:
                self._notify(loc_id, {'t': 'listing_changed', 'loc': loc_id, 'gen': listing.gen})
        return listing

    def _put(self, listing):
        old = self._cache.pop(listing.loc_id, None)
        if old is not None:
            self._cached_bytes -= old.nbytes
        self._cache[listing.loc_id] = listing
        self._cached_bytes += listing.nbytes
        while self._cached_bytes > self._memory_bytes and len(self._cache) > 1:
            _, evicted = self._cache.popitem(last=False)
            self._cached_bytes -= evicted.nbytes
