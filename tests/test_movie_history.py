"""Exercise the production XMV seek path without shipping copyrighted media."""
import ctypes as c
from pathlib import Path
import os
import shutil
import struct
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
Visit = c.CFUNCTYPE(c.c_int32, c.c_void_p, c.c_void_p, c.c_uint32, c.c_uint32)


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    if os.name != "nt":
        pytest.skip("Windows movie decoder")
    sys.path.insert(0, str(ROOT / "tools"))
    from common import visual_studio
    _, _, env = visual_studio()
    cwd = tmp_path_factory.mktemp("movie_history")
    compiler = shutil.which("cl", path=env["PATH"])
    subprocess.run([compiler, "/nologo", "/LD", "/O2", str(ROOT / "game/src/movie_history.c"),
                    "/link", "/EXPORT:smt9_movie_history", "/OUT:history.dll"],
                   cwd=cwd, env=env, check=True)
    find = c.CDLL(str(cwd / "history.dll")).smt9_movie_history
    find.restype = c.c_int32
    find.argtypes = [c.c_void_p, c.c_size_t, c.c_uint32, c.c_uint32, c.c_void_p,
                     c.c_uint32, c.c_uint32, c.c_uint32, c.c_uint32, Visit, c.c_void_p]
    return find


def test_restore_before_p_frame_across_audio_and_packet_padding(history):
    # Three four-byte frames. The first packet's video-size field omits four
    # bytes of the second frame, as in the shipped video_08.xmv.
    movie = bytearray(160)
    struct.pack_into("<III4sIII", movie, 0, 64, 96, 96, b"xobX", 2, 16, 16)
    struct.pack_into("<H", movie, 32, 1)  # one 12-byte audio track header
    struct.pack_into("<II", movie, 48, 64, (2 << 23) | 16)
    struct.pack_into("<II", movie, 64, 0, 0x11)
    struct.pack_into("<II", movie, 72, 33 << 17, 0x80000022)
    struct.pack_into("<II", movie, 96, 0, (1 << 23) | 12)
    struct.pack_into("<II", movie, 112, 34 << 17, 0x80000033)
    data = bytes(movie)
    seen = []

    @Visit
    def visit(_, payload, size, pts):
        seen.append((struct.unpack("<I", c.string_at(payload, size))[0], pts))
        return 0

    # Offset is relative to the actual current packet buffer (0 or 96);
    # seeking does not use the file reader's already-advanced position.
    def seek(buf, offset, relative, remaining, pts):
        return history(buf, len(buf), 16, 16, buf[offset:offset+4], 4,
                       pts, relative, remaining, visit, None)

    assert seek(data, 116, 20, 1, 67) == 0
    assert seen == [(0x11, 0), (0x80000022, 33)]
    seen.clear()
    assert seek(data, 68, 68, 2, 0) == 0
    assert not seen
    assert seek(data, 116, 20, 2, 67) < 0
    assert seek(data[:118], 116, 20, 1, 67) < 0
    assert not seen
