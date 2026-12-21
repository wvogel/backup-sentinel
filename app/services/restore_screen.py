"""The restored guest's screen as a picture: QEMU writes a VM's console as a PPM file, shown as a PNG. A
container has no screen; the last lines of its log are drawn as one instead (an SVG of text).

Pure: bytes in, bytes out. `RestoreServer.screen_png` / `console_svg` fetch them from the restore host."""

from __future__ import annotations

import html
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


SVG_HEAD = b"<svg "
TEXT_LINES, TEXT_COLS = 40, 124  # what a 1024 x 768 picture holds at a readable size
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")
_UNPRINTABLE = re.compile(r"[^\x20-\x7e\u00a0-\uffff]")


def text_to_svg(text: str, lines: int = TEXT_LINES, cols: int = TEXT_COLS) -> bytes | None:
    """The last ``lines`` lines of a text as a picture in the look of a console: light on black, fixed
    width, 1024 x 768 like a VM's screen, the newest line at the bottom. Colour codes and control characters
    are dropped, a long line is cut. None for a text without a line."""
    rows = [_UNPRINTABLE.sub("", _ANSI.sub("", row.replace("\t", "    "))).rstrip() for row in text.splitlines()]
    while rows and not rows[-1]:
        rows.pop()
    rows = rows[-lines:]
    if not any(rows):
        return None
    step, height = 18, 768
    first = height - 14 - step * (len(rows) - 1)  # the last line sits at the bottom, as on a console
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="{height}" viewBox="0 0 1024 {height}">',
        '<rect width="100%" height="100%" fill="#000"/>',
        "<g font-family=\"ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace\""
        ' font-size="13" fill="#d0d0d0" xml:space="preserve">',
    ]
    for i, row in enumerate(rows):
        shown = row if len(row) <= cols else row[: cols - 1] + "\u2026"
        out.append(f'<text x="12" y="{first + step * i}">{html.escape(shown, quote=False)}</text>')
    out.append("</g></svg>")
    return "".join(out).encode()
