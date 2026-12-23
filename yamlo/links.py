"""Hard links into the downloads folder.

A release brought in from the downloads (bring.py) is hard links: it takes no
space, and the torrent client seeds the same bytes. So nothing here may write
to such a file. What only reads it needs nothing: a disc image is split
straight from its link, and the link then moves to the originals. What the
import tags in place first gets bytes of its own (`own_copy`): the name in
the artist's folder then stands for a copy, and the seeded file is as it was.

A hard link whose other names are not in the downloads belongs to something
this tool does not know: it is left alone, as ever."""

import filecmp
import os
import shutil

from .text import AUDIO_EXTS, SKIP_DIRS, ext_of, junk_name

TMP = ".yamlo-own-"


def inode(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def shared(root: str) -> set[tuple[int, int]]:
    """(device, inode) of every file under a folder that has another name."""
    out = set()
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for n in fns:
            try:
                st = os.lstat(os.path.join(dp, n))
            except OSError:
                continue
            if st.st_nlink > 1:
                out.add(inode(st))
    return out


def linked_audio(top: str) -> dict[str, os.stat_result]:
    """The audio files under a folder that have another name somewhere."""
    out = {}
    for dp, dns, fns in os.walk(top):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for n in sorted(fns):
            if ext_of(n) not in AUDIO_EXTS or junk_name(n) or n.startswith("."):
                continue
            st = os.lstat(os.path.join(dp, n))
            if st.st_nlink > 1:
                out[os.path.join(dp, n)] = st
    return out


def own_copy(path: str) -> None:
    """Give this name bytes of its own; the file's other names keep theirs.
    The copy is read back against the source before it takes the name."""
    before = os.lstat(path)
    if before.st_nlink < 2:
        return
    tmp = os.path.join(os.path.dirname(path), f"{TMP}{before.st_ino}")
    try:
        shutil.copy2(path, tmp)
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        now = os.lstat(path)
        same = (now.st_ino, now.st_size, now.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
        if not same or not filecmp.cmp(path, tmp, shallow=False):
            raise RuntimeError(f"{path}: changed while it was copied")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def drop_leftovers(top: str) -> None:
    """Half-made copies of a run that was killed."""
    for dp, dns, fns in os.walk(top):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for n in fns:
            if n.startswith(TMP):
                os.unlink(os.path.join(dp, n))
