"""Sorted container listings, location ids, and the service that scans and caches them."""
import asyncio
import collections
import json
import os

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

    __slots__ = ('loc_id', 'loc', 'dev', 'validator', 'names', 'kinds', 'members', 'n_containers', 'gen', 'body',
                 'nbytes')

    def __init__(self, loc_id, loc, dev, entries, crumbs, presorted=False, validator=None):
        """Sort ``entries`` (``(name, kind)`` or, for zips, ``(name, kind, Member | None)``) into a listing.

        :param str loc_id: location id
        :param vfs.Location loc: the location
        :param int dev: device of the directory or archive
        :param list entries: the entries
        :param list crumbs: breadcrumbs ``[[display_name, loc_id], ...]``
        :param bool presorted: ``entries`` are already in listing order (reloaded from the cache)
        :param tuple validator: directory mtime or archive ``(size, mtime_ns)``, to notice changes cheaply
        """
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
        self.validator = None if validator is None else tuple(validator)
        self.names = [e[0] for e in ordered]
        self.kinds = ''.join(e[1] for e in ordered)
        self.members = None
        if loc.inner is not None:
            self.members = [None if len(e) < 3 or e[2] is None else vfs.Member(*e[2]) for e in ordered]
        self.n_containers = len(ordered) - self.kinds.count(vfs.KIND_IMAGE)
        entries_json = json.dumps([[vfs.display_name(n), k] for n, k, *_ in ordered], ensure_ascii=False,
                                  separators=(',', ':')).encode()
        self.gen = content_hash(entries_json)
        head = json.dumps({'loc': loc_id, 'gen': self.gen, 'crumbs': crumbs}, separators=(',', ':')).encode()
        self.body = head[:-1] + b',"entries":' + entries_json + b'}'
        self.nbytes = len(self.body) * 3 + (100 if self.members is None else 260) * len(ordered)

    def __len__(self):
        return len(self.names)

    def payload(self):
        """Return what :class:`biggallery.cache.Cache` stores to rebuild this listing without rescanning.

        :rtype: dict
        """
        if self.members is None:
            entries = [[n, k] for n, k in zip(self.names, self.kinds)]
        else:
            entries = [[n, k, m] for n, k, m in zip(self.names, self.kinds, self.members)]
        return {'dev': self.dev, 'validator': self.validator, 'entries': entries}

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
        :return: a FileSource, or a ZipSource inside archives
        :rtype: vfs.FileSource | vfs.ZipSource
        """
        if self.members is not None:
            return vfs.ZipSource(self.dev, root, self.loc.rel, self.members[index])
        return vfs.FileSource(self.dev, root, self.loc.rel + (self.names[index],))

    def child_location(self, index):
        """Return the location of openable container ``index``.

        :param int index: item index of a folder or archive
        :rtype: vfs.Location
        """
        name, kind, loc = self.names[index], self.kinds[index], self.loc
        if kind == vfs.KIND_ZIP:
            return vfs.Location(loc.rel + (name,), ())
        if loc.inner is None:
            return vfs.Location(loc.rel + (name,))
        return vfs.Location(loc.rel, loc.inner + (name,))


class ListingService:
    """Scans containers on demand, caches listings in memory and maps opaque ids to locations.

    Ids are only resolvable after the user has navigated to them from the root in this run, so ids minted by
    another instance (or a previous run) are rejected.

    :param str root: canonical root
    :param executors: :class:`biggallery.executors.Executors`
    :param int root_dev: ``st_dev`` of the root directory
    :param notify: ``notify(loc_id, message)`` callback for change and scan-progress notifications
    :param cache: optional :class:`biggallery.cache.Cache` persisting listings across runs
    :param pinned: optional callable returning the ids of listings in use (never evicted from memory)
    :param int memory_bytes: soft cap for listings kept in memory
    """

    def __init__(self, root, executors, root_dev, notify, cache=None, pinned=None, memory_bytes=LISTING_MEMORY_BYTES):
        self.root = root
        self._ex = executors
        self._store = cache
        self._pinned = pinned or set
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
                                         True, payload.get('validator'))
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
        return self.register(listing.child_location(index))

    async def get_preview(self, loc_id):
        """Return a listing for drawing a container tile: cached if its directory or archive is unchanged.

        :param str loc_id: a registered location id
        :rtype: Listing
        """
        listing = self._cache.get(loc_id)
        if listing is None and self._store is not None and loc_id not in self._scans:
            listing = await self._load(loc_id)
        if listing is not None and listing.validator is not None:
            current = await self._ex.run_io(listing.dev, self._validator, listing.loc)
            if current == listing.validator:
                return listing
        return await self._start_scan(loc_id)

    async def preview_sources(self, loc_id):
        """Return the sources of the first four images directly inside a container (its tile's previews).

        :param str loc_id: a registered location id
        :return: up to four image sources, in listing order
        :rtype: list
        """
        child = await self.get_preview(loc_id)
        first = child.n_containers
        return [child.source(self.root, i) for i in range(first, min(len(child), first + 4))]

    def _validator(self, loc):
        fd = vfs.open_below(self.root, loc.rel, directory=loc.inner is None)
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        return (st.st_mtime_ns,) if loc.inner is None else (st.st_size, st.st_mtime_ns)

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
        if isinstance(exc, (OSError, vfs.SourceError)) and not isinstance(exc, DeviceDown):
            gone = self._cache.pop(loc_id, None)
            if gone is not None:
                self._cached_bytes -= gone.nbytes
                self._notify(loc_id, {'t': 'listing_gone', 'loc': loc_id})
            if self._store is not None:
                self._store.delete_listing(loc_id)

    def _crumbs(self, loc):
        crumbs = [[vfs.display_name(self.root.rstrip('/').rsplit('/', 1)[-1] or '/'), self.root_id]]
        for i in range(1, len(loc.rel) + 1):
            archive = loc.inner is not None and i == len(loc.rel)
            sub = vfs.Location(loc.rel, ()) if archive else vfs.Location(loc.rel[:i])
            crumbs.append([vfs.display_name(loc.rel[i - 1]), self.register(sub)])
        for i in range(1, len(loc.inner or ()) + 1):
            crumbs.append([vfs.display_name(loc.inner[i - 1]), self.register(vfs.Location(loc.rel, loc.inner[:i]))])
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
            if loc.inner is None:
                dev, mtime_ns, entries = vfs.scan_dir(self.root, loc.rel, progress)
                return Listing(loc_id, loc, dev, entries, crumbs, validator=(mtime_ns,))
            archive = vfs.zip_tree(self.root, loc.rel)
            if loc.inner not in archive.folders:
                raise FileNotFoundError(f'no folder {"/".join(loc.inner)} in the archive')
            return Listing(loc_id, loc, archive.dev, archive.folders[loc.inner], crumbs, validator=archive.validator)

        listing = await self._ex.run_io(self._dev_hint(loc), scan)
        previous = self._cache.get(loc_id)
        self._put(listing)
        if previous is None or (previous.gen, previous.validator) != (listing.gen, listing.validator):
            if self._store is not None:
                self._store.put_listing(loc_id, listing.payload())
        if previous is not None and previous.gen != listing.gen:
            self._notify(loc_id, {'t': 'listing_changed', 'loc': loc_id, 'gen': listing.gen})
        return listing

    def _put(self, listing):
        old = self._cache.pop(listing.loc_id, None)
        if old is not None:
            self._cached_bytes -= old.nbytes
        self._cache[listing.loc_id] = listing
        self._cached_bytes += listing.nbytes
        if self._cached_bytes <= self._memory_bytes:
            return
        pinned = self._pinned() | {listing.loc_id}
        for loc_id in [k for k in self._cache if k not in pinned]:
            if self._cached_bytes <= self._memory_bytes:
                break
            self._cached_bytes -= self._cache.pop(loc_id).nbytes
