"""A thumbnail of one image, with as little memory as Pillow allows.

A JPEG is decoded at a fraction of its size (`draft`), so even a 120 Mpx
scan costs a few MB. Any other format is decoded whole: a 100 Mpx PNG is
300-400 MB. So the image is shrunk before anything else copies it (the
rotation from EXIF only when there is one, the conversion to RGB after the
shrink), and a big non-JPEG is rendered in a child process with a cap on
its address space: when it does not fit, that child gets a MemoryError
and the page says "too big to preview", where a decode in the server
itself would have the container killed (Kubernetes kills every process in
a container that runs out of memory).

`python -m yamlo.thumbs PATH SIZE SIDE CAP TURN` writes the JPEG to stdout (the
child's side)."""

import io
import subprocess
import sys

BIG_PX = 20_000_000  # a non-JPEG over this is rendered in a capped child
CHILD_BYTES = 768 << 20  # the child's address space
CHILD_TIMEOUT = 120


JPEG_START, JPEG_END = b"\xff\xd8", b"\xff\xd9"


class TooBig(Exception):
    """The image does not fit in the child's memory cap."""


def crop_box(width: int, height: int, side: str = "left") -> tuple[int, int, int, int]:
    from .covers import crop_box as box

    return box(width, height, side)


def mended(data: bytes) -> bytes:
    """A JPEG that does not end with its end mark gets one; anything else is
    returned as it is. A scan cut short by its last bytes shows in a browser,
    but Pillow refuses it whole. A decoder stops at the first end mark, so
    one more changes nothing in a JPEG that has its own."""
    return data + JPEG_END if data[:2] == JPEG_START and data[-2:] != JPEG_END else data


def source(path: str):
    """What Pillow opens for the image at `path`: the path, or its mended bytes."""
    with open(path, "rb") as fh:
        if fh.read(2) != JPEG_START:
            return path
        fh.seek(-2, io.SEEK_END)
        if fh.read(2) == JPEG_END:
            return path
        fh.seek(0)
        return io.BytesIO(mended(fh.read()))


def render(path_or_data, size: int | None, side: str | None, turn: int = 0) -> bytes:
    from PIL import Image, ImageOps

    from .covers import turned

    src = io.BytesIO(mended(path_or_data)) if isinstance(path_or_data, bytes) else source(path_or_data)
    with Image.open(src) as im:
        want = (size or 1200) * 2
        im.draft("RGB", (want, want))
        if im.getexif().get(0x0112, 1) != 1:
            im = ImageOps.exif_transpose(im)
        im = turned(im, turn)
        if side:
            im = im.crop(crop_box(im.size[0], im.size[1], side))
        if im.mode in ("P", "1"):  # a palette resizes only by nearest neighbour
            im = im.convert("RGB")
        im.thumbnail((size or 1200, size or 1200))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
    return out.getvalue()


def needs_child(path: str, size: int | None) -> tuple[bool, int]:
    """(render in a child?, the pixels a decode here holds: a JPEG's at the
    scale its draft decodes)."""
    from PIL import Image

    with Image.open(path) as im:
        want = (size or 1200) * 2
        im.draft("RGB", (want, want))
        px = im.size[0] * im.size[1]
        return im.format != "JPEG" and px > BIG_PX, px


def in_child(path: str, size: int | None, side: str | None, turn: int = 0) -> bytes:
    p = subprocess.run([sys.executable, "-m", "yamlo.thumbs", path, str(size or 0), side or "", str(CHILD_BYTES),
                        str(turn)], capture_output=True, timeout=CHILD_TIMEOUT)  # fmt: skip
    if p.returncode == 3:
        raise TooBig(path)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"thumbnail child exited {p.returncode}")
    return p.stdout


def main(argv: list[str]) -> int:
    import resource

    cap = int(argv[3]) if len(argv) > 3 else CHILD_BYTES
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    path, size, side = argv[0], int(argv[1]) or None, argv[2] or None
    turn = int(argv[4]) if len(argv) > 4 else 0
    try:
        data = render(path, size, side, turn)
    except MemoryError:
        return 3
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
