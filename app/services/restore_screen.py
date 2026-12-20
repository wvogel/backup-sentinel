"""The restored VM's screen as a picture: QEMU writes the console as a PPM file, shown as a PNG.

Pure: bytes in, bytes out. `RestoreServer.screen_png` fetches the file from the restore host."""

from __future__ import annotations

import re
import struct
import zlib

_HEADER = re.compile(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s")
MAX_WIDTH = 1024  # wider screens are thinned to every n-th pixel: readable, and small enough to keep per run
_MAX_SIDE = 8192


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def ppm_to_png(data: bytes, max_width: int = MAX_WIDTH) -> bytes | None:
    """A binary PPM (P6, 8 bit per channel) as a PNG, thinned to at most ``max_width`` pixels across.
    None for anything else (a cut-off file, another format)."""
    head = _HEADER.match(data)
    if head is None:
        return None
    width, height, top = (int(g) for g in head.groups())
    if top != 255 or not (0 < width <= _MAX_SIDE and 0 < height <= _MAX_SIDE):
        return None
    start, line = head.end(), width * 3
    if len(data) < start + line * height:
        return None
    step = max(1, -(-width // max_width))
    out_width = -(-width // step)
    rows = bytearray()
    for y in range(0, height, step):
        row = data[start + y * line : start + (y + 1) * line]
        if step > 1:
            thin = bytearray(out_width * 3)
            for channel in range(3):
                thin[channel::3] = row[channel :: 3 * step]
            row = bytes(thin)
        rows += b"\x00" + row
    out_height = -(-height // step)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", out_width, out_height, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + _chunk(b"IEND", b"")
    )
