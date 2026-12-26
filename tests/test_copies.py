"""Copies of one album in the downloads: which releases hold the same album,
whether two are the same master, and the one that is taken."""

import shutil
import wave

import numpy as np
import pytest

from yamlo import bring, copies, db, sound, tasks

SONGS = [("Alpha", 200), ("Beta", 240), ("Gamma", 310), ("Delta", 150), ("Epsilon", 420)]


def release(folder, *songs, image=False, lossless=True, master=None, dr=12.0, unfinished=False, unsplit=False):
    """A release as bring.read gives it. A folder in a title: "CD2/Song"."""
    tracks, at = [], 0
    for title, seconds in songs:
        disc, _, name = title.rpartition("/")
        path = f"/{folder}/{disc}/" + ("disc" if image else name)
        f = {"path": path, "size": 1, "ino": path, "md5": 0, "lossless": lossless, "dr": dr,
             "master": master or int((dr or 0) * 10)}  # fmt: skip
        tracks.append({"title": name, "key": bring.title_key(name), "seconds": seconds, "file": f,
                       "at": at if image else 0.0})  # fmt: skip
        at += seconds
    return {"folder": folder, "tracks": tracks, "unfinished": unfinished, "unsplit": unsplit}


def compared(monkeypatch, *releases, library=(), here=(), cache=None):
    files = {t["file"]["path"]: t["file"] for r in releases for t in r["tracks"]}
    asked = []

    def passage(path, at):
        asked.append(path)
        noise = np.random.default_rng(files[path]["master"]).integers(-9000, 9000, (sound.RATE * 2, 2), dtype=np.int16)
        return None if files[path]["dr"] is None else noise

    monkeypatch.setattr(sound, "passage", passage)
    monkeypatch.setattr(sound, "dynamic_range", lambda path, at, seconds: files[path]["dr"])
    # the library: titles, or titles with the folders that have them
    places = library if isinstance(library, dict) else {t: {0} for t in library}
    said, taken = copies.compare(
        list(releases), lambda t: places.get(t["title"], ()), set(here), cache or copies.Cache()
    )
    return said, sorted(taken), asked


def test_the_copy_with_most_range_is_taken(monkeypatch):
    said, taken, _ = compared(
        monkeypatch,
        release("Loud (2006)", *SONGS, ("Alpha (live)", 200), dr=9.2, master=2),
        release("First CD", *SONGS, image=True),
        release("The same CD", *SONGS),
    )
    assert taken == [2]  # the files of a CD before its image
    loud, first, same = (s[0] for s in said)
    assert (loud["same"], loud["range"], loud["than"], loud["than_range"]) == (False, 9.2, 2, 12.0)
    assert loud["more"] == ["Alpha (live)"] and first["same"] is True and first["copies"] == 3
    assert (same["than"], same["same"]) == (2, None)
    # one master only: nothing to choose by, so its range is not measured
    said, _, _ = compared(monkeypatch, release("a", *SONGS), release("b", *SONGS))
    assert [s[0]["range"] for s in said] == [None, None] and said[1][0]["same"] is True


def test_what_goes_before_range(monkeypatch):
    lossy, vinyl = release("a", *SONGS, dr=15, lossless=False), release("b [LP 24-192]", *SONGS, dr=14)
    short = release("c", *[(t, n * 0.97) for t, n in SONGS], dr=13)
    said, taken, _ = compared(monkeypatch, lossy, vinyl, short, release("d (Mini LP)", *SONGS, dr=9))
    assert taken == [3] and said[2][0]["short"] == 40 and said[1][0]["vinyl"] and not said[3][0]["vinyl"]
    assert compared(monkeypatch, lossy, vinyl, short)[1] == [2]
    assert compared(monkeypatch, lossy, vinyl)[1] == [1]
    # nearly the same range: the one with more on it
    more = release("e", *SONGS, ("Bonus", 99), dr=11.7)
    assert compared(monkeypatch, release("d", *SONGS), more)[1] == [1]
    # one that cannot be measured is still a copy; an unfinished one is not taken
    assert compared(monkeypatch, release("d", *SONGS, dr=None), release("e", *SONGS, unfinished=True))[1] == [0]


def test_an_image_the_import_cannot_split_is_never_taken(monkeypatch):
    dsd = release("DSD", *SONGS, ("Bonus", 99), image=True, dr=14, unsplit=True)
    said, taken, _ = compared(monkeypatch, dsd, release("CD", *SONGS, dr=9))
    assert taken == [1] and (said[0][0]["than"], said[1][0]["than"]) == (1, 1)
    assert compared(monkeypatch, dsd, release("MP3", *SONGS, dr=9, lossless=False))[1] == [1]
    assert compared(monkeypatch, dsd)[1] == []  # the only copy either
    assert compared(monkeypatch, dsd, release("CD", *SONGS, dr=9), here=[0])[1] == [1]


def test_what_a_folder_name_says_of_vinyl():
    for name in ("Album [LP 24-192]", "Album 2LP Reissue", "Artist (4LP)", "Album 3xLP", "12inch vinyl rip"):
        assert copies.VINYL.search(name), name
    for name in ("Album (Mini LP)", "Album (mini-LP)", "Album", "Help", "ABCLP30"):
        assert not copies.VINYL.search(name), name


def test_a_set_with_a_disc_of_its_own_comes_in_too(monkeypatch):
    second = [("CD2/Live one", 300), ("CD2/Live two", 290), ("CD2/Live three", 280)]
    first = [(f"CD1/{t}", n) for t, n in SONGS]
    both = release("Legacy", *first, *second, dr=11.5)
    assert compared(monkeypatch, release("CD", *SONGS), both)[1] == [1]
    both = release("Legacy", *first, *second, dr=10.5)
    assert compared(monkeypatch, release("CD", *SONGS), both)[1] == [0, 1]
    # a box of albums that are all there one by one is left
    box = release("Box", *first, *second)
    said, taken, _ = compared(
        monkeypatch, box, release("CD", *SONGS), release("Live", *[(t[4:], n) for t, n in second])
    )
    assert taken == [1, 2] and [c["than"] for c in said[0]] == [1, 2]


def test_a_box_stands_for_no_album_there_is_on_its_own(monkeypatch):
    live = [("Live one", 300), ("Live two", 290), ("Live three", 280)]
    cd, concert = release("CD", *SONGS, dr=9), release("Live", *live, dr=9)
    own = [("CD3/Only here", 100), ("CD3/Nor there", 110), ("CD3/Or there", 120)]
    both = [*[(f"CD1/{t}", n) for t, n in SONGS], *[(f"CD2/{t}", n) for t, n in live]]
    box = release("Box", *both, *own)
    # it comes in for its third disc and sounds better: the two albums come in too
    assert compared(monkeypatch, box, cd, concert)[1] == [0, 1, 2]
    # one album with more discs is not a box: it has the album
    assert compared(monkeypatch, box, cd)[1] == [0]
    # brought in before, or in the library
    assert compared(monkeypatch, release("Box", *both), cd, concert, here=[0])[1] == [0, 1, 2]
    there = {t: {"box"} for t, _ in [*SONGS, *live]}
    said, taken, _ = compared(monkeypatch, cd, release("CD again", *SONGS, dr=9), concert, library=there)
    assert taken == [0, 2] and said[0][0]["boxed"]
    # each in a folder of its own, or one of them: that one is not needed
    apart = {**{t: {"a"} for t, _ in SONGS}, **{t: {"b"} for t, _ in live}}
    assert compared(monkeypatch, cd, concert, library=apart)[1] == []
    assert compared(monkeypatch, cd, concert, library={t: {"box", "a"} if t in dict(SONGS) else p
                                                       for t, p in there.items()})[1] == [1]  # fmt: skip


def test_a_concert_that_shares_only_songs_comes_in(monkeypatch):
    # the second joins the other two, which have little in common; and it has less range
    songs = [(f"Song {c}", 200 + 7 * i) for i, c in enumerate("abcdefghijklmno")]
    first, middle, last = songs[:8], songs[3:11], songs[6:14]
    full = release("Best", *first), release("Chain", *middle, dr=7), release("Worst", *last, dr=6)
    assert compared(monkeypatch, *full)[1] in ([0, 2], [0, 1, 2])


def test_one_concert_cut_into_other_discs(monkeypatch):
    songs = [(f"Song {c}", 200 + 7 * i) for i, c in enumerate("abcdefghijkl")]
    three = release("3CD", *[(f"CD{1 + i // 4}/{t}", n) for i, (t, n) in enumerate(songs)])
    two = release("2CD", *[(f"CD{1 + i // 6}/{t}", n) for i, (t, n) in enumerate(songs)], dr=9.0)
    assert compared(monkeypatch, two, three)[1] == [1]


def test_titles_written_otherwise(monkeypatch):
    guests = [(f"Somebody: {t} (with a guest)", n) for t, n in SONGS]
    # as many tracks of the same lengths; but another song in one place
    other = [*SONGS[:4], ("Wholly different", 420)]
    said, taken, _ = compared(monkeypatch, release("a", *guests), release("b", *SONGS))
    assert len(taken) == 1 and said[0][0]["copies"] == 2
    # one song more, and no title alike in the same order
    assert len(compared(monkeypatch, release("a", *guests, ("Extra", 99)), release("b", *SONGS))[1]) == 1
    there = copies.also_there([release("a", *guests)], [release("b", *other)])
    assert sorted(there) == [(0, i) for i in range(4)] and there[0, 0] == {(0, True)}
    # the same songs at a concert are no copy
    live = release("live", *[(t, n * 1.2) for t, n in SONGS])
    assert compared(monkeypatch, live, release("b", *SONGS))[1] == [0, 1]


def test_the_library_and_what_is_here_count(monkeypatch):
    a, b = release("a", *SONGS), release("b", *SONGS, dr=9)
    said, taken, _ = compared(monkeypatch, a, b, library={t for t, _ in SONGS[:4]})
    assert taken == [] and said[0][0]["shelf"]
    assert compared(monkeypatch, a, release("b", *SONGS, dr=11.4), here=[1])[1] == [1]  # not worth a second one
    # a loose song comes in only when nothing taken has it
    song = release("single", ("Alpha", 200))
    assert compared(monkeypatch, a, song)[1] == [0]
    assert compared(monkeypatch, a, release("single", ("Zeta", 200)))[1] == [0, 1]


def test_a_measurement_is_kept(monkeypatch, settings):
    a, b = release("a", *SONGS), release("b", *SONGS, dr=9)
    c = db.open_db(settings.app_db)
    first = compared(monkeypatch, a, b, cache=copies.Cache(c))
    again = compared(monkeypatch, a, b, cache=copies.Cache(c))
    assert len(first[2]) == 10 and again[2] == [] and first[:2] == again[:2]
    b["tracks"][0]["file"] |= {"ino": "new", "size": 2}
    assert compared(monkeypatch, a, b, cache=copies.Cache(c))[2]
    c.close()
    with pytest.raises(tasks.Interrupted):
        copies.listen(copies.discs([a, b]), copies.Cache(), stopping=lambda: True)


def music(path, seed=1, seconds=40, gain=0.3, late=0, squash=False):
    """Noise that swells and fades, as a 16-bit stereo WAV."""
    n = sound.RATE * seconds
    x = np.random.default_rng(seed).normal(0, 0.2, (n, 2)) * (0.2 + np.sin(np.arange(n) / 90000) ** 2)[:, None]
    x = np.tanh(x * 12) if squash else x
    x = np.concatenate([np.zeros((late, 2)), x * gain])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sound.RATE)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return str(path)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_two_masters_and_two_transfers_of_one(tmp_path):
    def heard(name, **kw):
        path = music(tmp_path / name, **kw)
        return sound.passage(path, 14), sound.dynamic_range(path, 0, 39)

    (one, dr), (late, _) = heard("a.wav"), heard("b.wav", late=3000)
    (quiet, dr_quiet), (loud, dr_loud), (other, _) = (
        heard("c.wav", gain=0.2), heard("d.wav", squash=True), heard("e.wav", seed=2))  # fmt: skip
    assert len(one) == sound.PASSAGE * sound.RATE
    assert sound.left_over(one, late) == -200 and sound.left_over(late, one) == -200
    assert -120 < sound.left_over(one, quiet) < sound.SAME
    assert min(sound.left_over(one, loud), sound.left_over(one, other)) > sound.SAME
    assert dr == pytest.approx(dr_quiet, abs=0.1) and dr > dr_loud + 3
    assert sound.same_master([one, None], [late, one]) is True and sound.same_master([None], [one]) is None
    assert sound.same_master([one, one], [late, other]) is False
    assert sound.same_master([one, one, one], [late, other, late]) is True
    # nothing to decode, or not that far
    (tmp_path / "x.wav").write_bytes(b"no audio")
    assert sound.passage(str(tmp_path / "x.wav"), 0) is None and sound.passage(str(tmp_path / "a.wav"), 35) is None
    assert sound.dynamic_range(str(tmp_path / "a.wav"), 20, 36) is None
