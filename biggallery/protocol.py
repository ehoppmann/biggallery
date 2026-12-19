"""Binary WebSocket frames carrying tiles to the browser.

Frame (little-endian)::

    type u8 (=1), version u8, want_id u32, seq u32, tier u16, count u16
    count x record: index u32, sub u8, kind u8, width u16, height u16, length u32, data[length]

``kind`` is REC_PIXELS (raw straight-alpha RGBA, width x height x 4 bytes), REC_ERROR (no data), REC_COUNT
(``width`` holds the number of preview children of a container) or REC_INVALIDATE (drop every tier held for
``index``). ``sub`` is 0 for the item itself and 1-4 for a container's preview children. ``seq`` increases
by one per frame on a connection; wants echo the last seq the client processed, which tells the server whether
a tile it already sent is still in flight or was evicted by the client.
"""
import struct

from biggallery.config import PROTOCOL_VERSION

FRAME_TILES = 1
REC_PIXELS = 0
REC_ERROR = 1
REC_COUNT = 2
REC_INVALIDATE = 3

HEADER = struct.Struct('<BBIIHH')
RECORD = struct.Struct('<IBBHHI')


def record_size(data_len):
    """Return the encoded size of a record carrying ``data_len`` bytes.

    :param int data_len: payload length
    :rtype: int
    """
    return RECORD.size + data_len


def pack_frame(want_id, seq, tier, records):
    """Encode a tiles frame.

    :param int want_id: id of the want this frame answers
    :param int seq: frame sequence number on this connection
    :param int tier: tier of the pixel records
    :param list records: ``(index, sub, kind, width, height, data)`` tuples
    :return: the frame
    :rtype: bytes
    """
    parts = [HEADER.pack(FRAME_TILES, PROTOCOL_VERSION, want_id, seq, tier, len(records))]
    for index, sub, kind, width, height, data in records:
        parts.append(RECORD.pack(index, sub, kind, width, height, len(data)))
        parts.append(data)
    return b''.join(parts)
