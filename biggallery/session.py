"""One WebSocket connection: the client's current want, its window, flow-control credits and frame building.

A *stream* is ``(loc_id, gen, tier)``. Wants within one stream share bookkeeping (what is queued, what was sent
in which frame), so scrolling does not resend tiles; a change of stream starts the bookkeeping afresh.
"""
import asyncio
import base64
import binascii
import collections
import contextlib
import logging
import math
from typing import NamedTuple

from biggallery import protocol, vfs
from biggallery.config import CREDIT_BYTES, DECODE_SPLIT, FRAME_MAX_BYTES, READY_BUFFER_BYTES, TIERS, VALIDATE_BATCH
from biggallery.executors import DeviceDown
from biggallery.tiles import FMT_COUNT, FMT_ERROR, FMT_INVALIDATE, INVALIDATE_RECORD, to_rgba
from biggallery.utils import bitmap_indices, forward_from

log = logging.getLogger(__name__)
_MAX_RECORDS = 65535
_WANTED_KINDS = vfs.OPENABLE_KINDS | {vfs.KIND_IMAGE}


class Want(NamedTuple):
    """A validated want message."""

    id: int
    stream: tuple
    listing: object
    visible: tuple
    window: tuple
    seq: int


def clamp_window(n, cols, visible, lookahead_screens):
    """Return the row-aligned window the server will serve: the visible rows plus look-ahead above and below.

    :param int n: number of items
    :param int cols: grid columns
    :param tuple visible: ``(first, end)`` visible item range
    :param float lookahead_screens: screens of look-ahead per side
    :return: ``(start, end)``
    :rtype: tuple
    """
    a = max(0, min(visible[0], n))
    b = max(a, min(visible[1], n))
    rows = max(1, math.ceil(b / cols) - a // cols)
    extra = math.ceil(rows * lookahead_screens) * cols
    return max(0, (a // cols) * cols - extra), min(n, math.ceil(b / cols) * cols + extra)


class Session:
    """State and sending loop for one browser connection.

    :param listings: :class:`biggallery.listing.ListingService`
    :param tiles: :class:`biggallery.tiles.TileStore` (to drop tiles whose files changed)
    :param executors: :class:`biggallery.executors.Executors`
    :param send_bytes: coroutine function sending a binary message
    :param send_json: coroutine function sending a JSON message
    :param float lookahead_screens: look-ahead per side, in screens
    :param on_room: called when the session can accept more ready tiles (wakes the scheduler)
    :param on_fail: called if the sender loop fails (closes the connection)
    """

    def __init__(self, listings, tiles, executors, send_bytes, send_json, lookahead_screens, on_room, on_fail=None):
        self._listings = listings
        self._tiles = tiles
        self._ex = executors
        self._send_bytes = send_bytes
        self._send_json = send_json
        self._lookahead = lookahead_screens
        self._on_room = on_room
        self._on_fail = on_fail
        self._send_lock = asyncio.Lock()
        self._event = asyncio.Event()
        self.want = None
        self.fresh = False
        self.viewing = None
        self.closed = False
        self.credits = CREDIT_BYTES
        self.frames_sent = 0
        self._seq = 0
        self._order = iter(())
        self._queued = set()
        self._sent_seq = {}
        self._ready = collections.deque()
        self._ready_bytes = 0
        self._known = {}
        self._to_validate = collections.deque()
        self._validated = set()
        self._validate_event = asyncio.Event()

    # --- messages from the client ---------------------------------------------------------------------

    def on_want(self, msg):
        """Validate and apply a want message; returns False if it was ignored.

        :param dict msg: decoded JSON message
        :rtype: bool
        """
        try:
            want_id, loc_id, gen = int(msg['id']), str(msg['loc']), str(msg['gen'])
            tier, cols = int(msg['tier']), int(msg['cols'])
            visible = (int(msg['visible'][0]), int(msg['visible'][1]))
            win = (int(msg['window'][0]), int(msg['window'][1]))
            missing = base64.b64decode(msg['missing'], validate=True)
            seq = int(msg.get('seq', 0))
        except (KeyError, TypeError, ValueError, IndexError, binascii.Error):
            return False
        listing = self._listings.peek(loc_id)
        if listing is None or listing.gen != gen or tier not in TIERS or cols < 1:
            return False
        lo, hi = clamp_window(len(listing), cols, visible, self._lookahead)
        window = (max(lo, win[0]), min(hi, win[1]))
        stream = (loc_id, gen, tier)
        if self.want is None or self.want.stream[:2] != stream[:2]:
            self._known = {}
            self._validated = set()
            self._to_validate.clear()
        if self.want is None or self.want.stream != stream:
            self._queued = set()
            self._sent_seq = {}
            self._drop_ready(lambda index: True)
        else:
            self._queued = {i for i in self._queued if window[0] <= i < window[1]}
            self._drop_ready(lambda index: not window[0] <= index < window[1])
        self.want = Want(want_id, stream, listing, visible, window, seq)
        candidates = bitmap_indices(missing, win[0], window[0], window[1])
        self._order = (i for i in forward_from(candidates, visible[0]) if self._needs(i))
        self.fresh = True
        self._on_room()
        return True

    def on_ack(self, nbytes):
        """Return ``nbytes`` of credit (the client processed or dropped a frame of that size).

        :param int nbytes: frame size being acknowledged
        """
        self.credits = min(CREDIT_BYTES, self.credits + max(0, int(nbytes)))
        self._event.set()

    # --- scheduler side -------------------------------------------------------------------------------

    def has_room(self):
        """Return whether the scheduler may pull more work for this session.

        :rtype: bool
        """
        return not self.closed and self.want is not None and self._ready_bytes < READY_BUFFER_BYTES

    def next_misses(self, k):
        """Take up to ``k`` item indices that the client is missing, in the order of :meth:`rank`.

        :param int k: maximum number of indices
        :return: indices; each is marked queued until offered or released
        :rtype: list[int]
        """
        self.fresh = False
        out = []
        for index in self._order:
            self._queued.add(index)
            out.append(index)
            if len(out) >= k:
                break
        return out

    def wants(self, stream, index):
        """Return whether ``index`` of ``stream`` is still wanted.

        :param tuple stream: ``(loc_id, gen, tier)``
        :param int index: item index
        :rtype: bool
        """
        want = self.want
        return (not self.closed and want is not None and want.stream == stream
                and want.window[0] <= index < want.window[1])

    def rank(self, index):
        """Return ``(not visible, position in the sweep)`` for prioritising work on ``index``.

        Work moves only forward through the listing, so a folder's files (or an archive's members, when it was
        written in listing order) are read in one direction, which suits disks with slow seeks: from the top-left
        visible item to the end of the window, then on from the window's start up to the view.

        :param int index: item index
        :rtype: tuple
        """
        want = self.want
        if want is None:
            return 1, 1 << 62
        offset = index - want.visible[0]
        return not want.visible[0] <= index < want.visible[1], offset if offset >= 0 else offset + len(want.listing)

    def offer(self, stream, index, record, tier=None, sub=0):
        """Queue a tile (or cached error, or a container's preview count) for sending if it is still wanted.

        :param tuple stream: stream the tile was requested for
        :param int index: item index
        :param record: :class:`biggallery.tiles.Record`
        :param int tier: tier of ``record`` if it differs from the stream's tier
        :param int sub: 0 for the item itself, 1-4 for a container's preview children
        :return: whether it was queued
        :rtype: bool
        """
        if not self.wants(stream, index):
            return False
        self._ready.append((index, sub, tier or stream[2], record))
        self._ready_bytes += record.wire_size
        self._event.set()
        return True

    def note_served(self, stream, index, source, validator, check):
        """Remember the validator of a tile served for ``index`` and optionally schedule checking it.

        Tiles served from the cache are checked once per folder generation; a mismatch drops the stored tiles
        and tells the client to drop every tier it holds (it will then ask again). Re-check (``r``) checks
        every remembered tile again.

        :param tuple stream: stream the tile was served for
        :param int index: item index
        :param source: the item's source descriptor
        :param tuple validator: validator stored with (or produced alongside) the tile
        :param bool check: whether to check it now (cache hits) or only remember it (fresh results)
        """
        want = self.want
        if validator is None or want is None or want.stream[:2] != stream[:2]:
            return
        self._known[index] = (source, validator)
        if check and index not in self._validated:
            self._validated.add(index)
            self._to_validate.append(index)
            self._validate_event.set()

    def reset_validation(self):
        """Check every tile served in this folder generation again (the user asked to re-check)."""
        self._validated = set(self._known)
        self._to_validate.extend(sorted(self._known))  # forward through the folder, like the thumbnails
        self._validate_event.set()

    async def run_validator(self):
        """Check served tiles against their files, in batches, until the session closes."""
        while not self.closed:
            await self._validate_event.wait()
            self._validate_event.clear()
            while self._to_validate and not self.closed:
                want = self.want
                batch = [self._to_validate.popleft() for _ in range(min(VALIDATE_BATCH, len(self._to_validate)))]
                entries = [(i, self._known[i]) for i in batch if i in self._known]
                if not entries:
                    continue
                try:
                    now = await self._ex.run_io(want.listing.dev, vfs.validators, [src for _, (src, _) in entries])
                except DeviceDown:
                    self._to_validate.extendleft(reversed(batch))
                    await asyncio.sleep(2)
                    continue
                changed = [(i, src) for (i, (src, old)), new in zip(entries, now) if new != old]
                if not changed:
                    continue
                self._tiles.invalidate([vfs.source_key(src) for _, src in changed])
                if self.want is not None and self.want.stream[:2] == want.stream[:2]:
                    for index, _ in changed:
                        self._invalidate(index)

    def _invalidate(self, index):
        self._drop_ready(lambda i: i == index)
        self._sent_seq.pop(index, None)
        self._queued.discard(index)
        self._validated.discard(index)
        self._known.pop(index, None)
        self._ready.append((index, 0, self.want.stream[2], INVALIDATE_RECORD))
        self._ready_bytes += INVALIDATE_RECORD.wire_size
        self._event.set()
        self._on_room()

    def release(self, stream, index):
        """Forget that ``index`` was queued, so a later want may request it again.

        :param tuple stream: stream the index was requested for
        :param int index: item index
        """
        if self.want is not None and self.want.stream == stream:
            self._queued.discard(index)

    def close(self):
        """Mark the session closed and wake the sender and validator so they exit."""
        self.closed = True
        self._event.set()
        self._validate_event.set()

    # --- sending --------------------------------------------------------------------------------------

    async def send_json(self, msg):
        """Send a JSON message, serialised with frame sends.

        :param dict msg: message
        """
        if self.closed:
            return
        async with self._send_lock:
            with contextlib.suppress(Exception):
                await self._send_json(msg)

    async def run_sender(self):
        """Send ready tiles as frames while credit allows, until the session closes or sending fails."""
        try:
            while not self.closed:
                await self._event.wait()
                self._event.clear()
                while self._ready and self.credits > 0 and not self.closed:
                    frame = await self._build_frame()
                    if frame is None:
                        continue
                    async with self._send_lock:
                        await self._send_bytes(frame)
                    self.credits -= len(frame)
                    self.frames_sent += 1
                if self.has_room():
                    self._on_room()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a dead sender must not leave the connection open and silent
            log.exception('tile sender failed; closing the connection')
            self.close()
            if self._on_fail is not None:
                await self._on_fail()

    def _needs(self, index):
        want = self.want
        if index in self._queued or want.listing.kinds[index] not in _WANTED_KINDS:
            return False
        return self._sent_seq.get(index, 0) <= want.seq

    def _drop_ready(self, predicate):
        kept = collections.deque()
        for item in self._ready:
            if predicate(item[0]):
                self._ready_bytes -= item[3].wire_size
            else:
                kept.append(item)
        self._ready = kept

    async def _build_frame(self):
        want, queued, sent_seq = self.want, self._queued, self._sent_seq
        budget = min(FRAME_MAX_BYTES, self.credits)
        batch, size, tier = [], protocol.HEADER.size, None
        while self._ready and len(batch) < _MAX_RECORDS:
            index, sub, rec_tier, record = self._ready[0]
            if record.fmt != FMT_INVALIDATE and not want.window[0] <= index < want.window[1]:
                self._ready.popleft()
                self._ready_bytes -= record.wire_size
                queued.discard(index)
                continue
            if batch and (rec_tier != tier or size + record.wire_size > budget):
                break
            self._ready.popleft()
            self._ready_bytes -= record.wire_size
            batch.append((index, sub, record))
            size += record.wire_size
            tier = rec_tier
        if not batch:
            return None
        # Decoding stored WebP tiles dominates frame building; Pillow releases the GIL, so split it across threads.
        stored = [r for _, _, r in batch if r.fmt < FMT_ERROR]
        step = max(1, math.ceil(len(stored) / DECODE_SPLIT))
        parts = await asyncio.gather(*(self._ex.run_cpu(to_rgba, stored[i:i + step])
                                       for i in range(0, len(stored), step)))
        pixels = iter([px for part in parts for px in part])
        if self.want is not None and self.want.stream == want.stream:
            queued, sent_seq = self._queued, self._sent_seq
        self._seq += 1
        records = []
        for index, sub, record in batch:
            if record.fmt == FMT_ERROR:
                records.append((index, sub, protocol.REC_ERROR, 0, 0, b''))
            elif record.fmt == FMT_INVALIDATE:
                records.append((index, 0, protocol.REC_INVALIDATE, 0, 0, b''))
                continue
            elif record.fmt == FMT_COUNT:
                records.append((index, 0, protocol.REC_COUNT, record.width, 0, b''))
            else:
                records.append((index, sub, protocol.REC_PIXELS, record.width, record.height, next(pixels)))
            if sub == 0 and tier == want.stream[2] and (record.fmt == FMT_COUNT
                                                        or want.listing.kinds[index] not in vfs.OPENABLE_KINDS):
                queued.discard(index)
                sent_seq[index] = self._seq
        return protocol.pack_frame(want.id, self._seq, tier, records)
