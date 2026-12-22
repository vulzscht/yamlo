"""Finding the WavPack in an .iso.wv: a disc image in front of the audio."""

import os
import struct

import pytest

from yamlo import audio
from yamlo.normalise.plan import file_facts


def wv_blocks(blocks=3, samples=44100, flags=0x04800001):
    """WavPack block headers around noise: enough to be found, not decoded."""
    out = b""
    for i in range(blocks):
        body = os.urandom(500)
        out += struct.pack("<4sIHBBIIIII", b"wvpk", 24 + len(body), 0x410, 0, 0, samples * blocks, i * samples,
                           samples, flags, 0) + body  # fmt: skip
    return out


def write(tmp_path, data, name="a.wv"):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def test_the_audio_is_found_behind_the_image(tmp_path):
    front = (b"\0" * 32768 + b"\x01CD001 wvpk").ljust(55296, b"\0")
    p = write(tmp_path, front + wv_blocks() + b"\0" * 999)
    assert audio.wv_image(p) == (55296, 44100, 2, 16, 3 * 44100)
    assert audio.wv_image(p).seconds == 3
    f = file_facts(p)
    assert (f.codec, f.lossless, f.duration, f.error) == ("wavpack", True, 3, "")
    mono = write(tmp_path, front + wv_blocks(flags=0x04800001 | 4), "mono.wv")
    assert audio.wv_image(mono).channels == 1


@pytest.mark.parametrize("what", ["plain", "other name", "no audio", "too far", "float", "cut", "empty"])
def test_anything_else_is_not_one(tmp_path, what):
    front, name = b"\0" * 40000, "a.wv"
    data = front + wv_blocks()
    if what == "plain":
        data = wv_blocks()
    elif what == "other name":
        name = "a.flac"
    elif what == "no audio":
        data = front + b"wvpk" * 40
    elif what == "too far":
        data = b"\0" * (2 << 20) + wv_blocks()
    elif what == "float":
        data = front + wv_blocks(flags=0x04800003 | 0x80)
    elif what == "cut":
        data = data[:40020]
    elif what == "empty":
        data = b""
    assert audio.wv_image(write(tmp_path, data, name)) is None
