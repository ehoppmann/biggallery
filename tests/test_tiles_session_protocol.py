import base64
import struct

from biggallery import protocol
from biggallery.session import clamp_window
from biggallery.thumbs import FMT_RAW, Tile
from biggallery.tiles import ERROR_RECORD
from biggallery.utils import bitmap_indices, forward_from


def test_store_put_lookup_and_persistence(store, cache):
    store.put('a', (1, 1), [Tile(8, 2, 2, b'x' * 16, FMT_RAW, b'x' * 16)])
    cache.flush()
    store._recent.clear()
    rec = store.lookup([('a', 8), ('a', 16), ('b', 8)])
    assert rec[0].width == 2 and rec[0].validator == (1, 1) and rec[1:] == [None, None]


def test_errors_deterministic_and_transient(store, cache):
    assert store.put_error('/d/bad', (1, 2), transient=False)
    assert not store.put_error('/d/flaky', (1, 2), transient=True)
    cache.flush()
    assert store.lookup([('/d/bad', 64)])[0].fmt == ERROR_RECORD.fmt
    assert store.lookup([('/d/flaky', 64)]) == [None] and store.recently_failed('/d/flaky')
    assert not store.put_error('/d/flaky', (1, 2), transient=True, device_healthy=False)
    assert store.put_error('/d/flaky', (1, 2), transient=True)
    store.put_error('/other/bad', (1, 2), transient=False)
    cache.flush()
    assert store.lookup([('/d/flaky', 64)])[0].fmt == ERROR_RECORD.fmt
    store.clear_errors_under('/d')
    assert store.lookup([('/d/flaky', 64), ('/d/bad', 64)]) == [None, None]
    cache.flush()
    assert store.lookup([('/d/flaky', 64), ('/d/bad', 64)]) == [None, None]
    assert store.lookup([('/other/bad', 64)])[0].fmt == ERROR_RECORD.fmt


def test_invalidate_drops_tiles_and_errors(store, cache):
    store.put('a', (1, 1), [Tile(8, 2, 2, b'x' * 16, FMT_RAW, b'x' * 16)])
    store.put_error('b', (1, 1), transient=False)
    store.invalidate(['a', 'b'])
    cache.flush()
    assert store.lookup([('a', 8), ('b', 8)]) == [None, None]


def test_clamp_window_rows_and_lookahead():
    assert clamp_window(1000, 10, (105, 155), 1.0) == (40, 220)
    assert clamp_window(1000, 10, (0, 50), 0) == (0, 50)
    assert clamp_window(60, 10, (40, 60), 2.0) == (0, 60)


def test_forward_from_and_bitmap():
    assert list(forward_from([0, 1, 2, 3, 4], 2)) == [2, 3, 4, 0, 1]
    assert list(forward_from([3, 4, 5], 0)) == [3, 4, 5]
    assert list(forward_from([3, 4, 5], 9)) == [3, 4, 5]
    assert bitmap_indices(bytes([0b101, 0, 0x80]), 100, 101, 200) == [102, 123]


def test_frame_layout():
    frame = protocol.pack_frame(7, 3, 128, [(5, 0, protocol.REC_PIXELS, 1, 1, b'\1\2\3\4'),
                                            (6, 0, protocol.REC_ERROR, 0, 0, b'')])
    head = protocol.HEADER.unpack_from(frame)
    assert head == (protocol.FRAME_TILES, 1, 7, 3, 128, 2)
    rec = protocol.RECORD.unpack_from(frame, protocol.HEADER.size)
    assert rec == (5, 0, protocol.REC_PIXELS, 1, 1, 4)
    assert len(frame) == protocol.HEADER.size + 2 * protocol.RECORD.size + 4
    assert struct.unpack_from('<I', frame, 2)[0] == 7


def bitmap(n, present=()):
    bits = bytearray((n + 7) // 8)
    for i in range(n):
        if i not in present:
            bits[i >> 3] |= 1 << (i & 7)
    return base64.b64encode(bytes(bits)).decode()
