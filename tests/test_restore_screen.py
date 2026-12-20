"""The restored VM's screen as a picture: PPM from the host's monitor, kept as PNG."""

import base64
import gzip
import struct
import zlib

from app.services.restore_screen import ppm_to_png
from app.services.restore_server import RestoreServer


def _ppm(width: int, height: int) -> bytes:
    body = bytes((x * 7 + y * 3 + c) % 256 for y in range(height) for x in range(width) for c in range(3))
    return b"P6\n%d %d\n255\n" % (width, height) + body


def _decode(png: bytes) -> tuple[int, int, bytes]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, depth, colour = struct.unpack(">IIBB", png[16:26])
    assert (depth, colour) == (8, 2)
    at, data = 8, b""
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at : at + 8])
        body = png[at + 8 : at + 8 + size]
        assert struct.unpack(">I", png[at + 8 + size : at + 12 + size])[0] == zlib.crc32(kind + body)
        if kind == b"IDAT":
            data += body
        at += 12 + size
    raw = zlib.decompress(data)
    line = 1 + width * 3
    return width, height, b"".join(raw[i * line + 1 : (i + 1) * line] for i in range(height))


def test_a_ppm_becomes_a_png_with_the_same_pixels():
    ppm = _ppm(5, 3)
    width, height, pixels = _decode(ppm_to_png(ppm))
    assert (width, height) == (5, 3)
    assert pixels == ppm[len(b"P6\n5 3\n255\n") :]


def test_a_wide_screen_is_thinned_to_every_nth_pixel():
    ppm = _ppm(10, 4)
    width, height, pixels = _decode(ppm_to_png(ppm, max_width=5))
    assert (width, height) == (5, 2)
    body = ppm[len(b"P6\n10 4\n255\n") :]
    assert pixels[:3] == body[:3] and pixels[3:6] == body[6:9]  # pixels 0 and 2 of the first row
    assert pixels[15:18] == body[2 * 30 : 2 * 30 + 3]  # the second kept row is row 2


def test_anything_else_is_no_picture():
    assert ppm_to_png(b"") is None
    assert ppm_to_png(b"P5\n2 2\n255\n" + bytes(4)) is None
    assert ppm_to_png(_ppm(4, 4)[:-1]) is None  # cut off
    assert ppm_to_png(b"P6\n2 2\n65535\n" + bytes(24)) is None


class _Pve:
    def __init__(self):
        self.posts = []

    def get(self, path, timeout=None):
        return [{"node": "r1", "status": "online"}]

    def post(self, path, data):
        self.posts.append((path, data))


class _Ssh:
    def __init__(self, out):
        self.out, self.commands = out, []

    def run(self, command):
        self.commands.append(command)
        return self.out


def _server(out):
    return RestoreServer({"ssh_host": "10.0.0.9", "api_url": "https://10.0.0.9:8006"}, _Pve(), _Ssh(out))


def test_the_screen_is_written_by_the_monitor_read_over_ssh_and_removed():
    srv = _server(base64.b64encode(gzip.compress(_ppm(4, 2))).decode() + "\n")
    png = srv.screen_png(9000)
    assert _decode(png)[:2] == (4, 2)
    assert srv.pve.posts == [("/nodes/r1/qemu/9000/monitor", {"command": "screendump /tmp/bsentinel-screen-9000.ppm"})]
    assert "rm -f /tmp/bsentinel-screen-9000.ppm" in srv.ssh.commands[0]


def test_no_file_on_the_host_is_no_picture_and_no_error():
    assert _server("").screen_png(9000) is None
    assert _server("not base64 at all!").screen_png(9000) is None
