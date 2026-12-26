"""Whole discs when something goes wrong half way: a task that is killed, a
move that is refused; and folders that look like something they are not."""

import json
import os
import shutil
import subprocess

import pytest
from test_pipeline import needs_tools, settings_for
from test_play import image
from test_spares import sweep, tone
from test_wholes import (  # noqa: F401  (a fixture)
    ONE,  # fmt: skip
    TWO,
    Net,
    bring,
    disc,
    do,
    filed,
    medium,
    pick,
    release,
    run,
    subprocess_flac,
    waiting,
)

from yamlo import db, picks, review
from yamlo.wholes import file as filing
from yamlo.wholes import later, parts, store
from yamlo.wholes import match as matching
from yamlo.wholes import review as whole_review

THREE = "33333333-3333-4333-8333-333333333333"
pytestmark = needs_tools


@pytest.fixture
def s(tmp_path):
    down = tmp_path / "music" / "downloads"
    down.mkdir(parents=True)
    (tmp_path / "torrents").mkdir()
    return settings_for(tmp_path, downloads_dir=down)


def tree(p):
    return sorted(str(x.relative_to(p)) for x in p.rglob("*") if x.is_file()) if p.exists() else []


def killed_at(monkeypatch, name, nth, after=False):
    """The nth call of filing's function dies as a killed process does."""
    owner, attr = (filing.os, name[3:]) if name.startswith("os.") else (filing, name)
    real, n = getattr(owner, attr), []

    def dies(*a, **k):
        n.append(1)
        if len(n) == nth:
            if after:
                real(*a, **k)
            raise KeyboardInterrupt
        return real(*a, **k)

    monkeypatch.setattr(owner, attr, dies)
    return lambda: monkeypatch.setattr(owner, attr, real)


def unlock(s):
    if (s.work_dir / "lock").exists():
        os.unlink(s.work_dir / "lock")


def notes(s):
    return tree(s.work_dir / "Band" / "wholes")


def mixed(s):
    """A disc in one file and a loose track, and their release."""
    disc(s.downloads_dir / "Rip" / "CD1")
    image(s.downloads_dir / "Rip" / "CD2" / "01.wav", 4)
    subprocess_flac(s.downloads_dir / "Rip" / "CD2" / "01.wav")
    bring(s, "Rip")
    return release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)), medium(2, ("Bonus",), (4,))])


# --- into the library ------------------------------------------------------------------------------


def test_a_pick_killed_between_two_discs_ends_as_one_album(s, monkeypatch):
    folder = s.inbox_dir / "Band" / "Rip"
    for n in (1, 2):
        disc(s.downloads_dir / "Rip" / f"CD{n}")
        (folder / f"CD{n}").mkdir(parents=True)
        for p in (s.downloads_dir / "Rip" / f"CD{n}").iterdir():
            os.link(p, folder / f"CD{n}" / p.name)
    c = db.open_db(s.app_db)
    aid = review.ensure_album(c, str(folder), rel="inbox/Band/Rip", artist_folder="Band")
    rel = release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)), medium(2, ("X", "Y", "Z"), (3, 3, 3))])
    monkeypatch.setattr(picks, "mb_release", lambda client, mbid: rel)
    monkeypatch.setattr(filing, "cover", lambda *a: None)
    pick(c, aid, ONE)
    from test_beets import OFFLINE

    tid = picks.queue(c, [aid], plugins=OFFLINE)
    again = killed_at(monkeypatch, "_move", 2)
    with pytest.raises(KeyboardInterrupt):
        do(s, c, tid)
    again()
    assert len(tree(folder)) == 3 and notes(s)
    do(s, c, tid)
    (a,) = store.all_there(c)
    assert [d["file"] for d in a["discs"]] == ["CD1.wav", "CD2.wav"] and not filing.verify(a)
    assert not notes(s) and not any(f.endswith(".wav") for f in tree(folder))
    assert c.execute("SELECT status FROM results ORDER BY id DESC LIMIT 1").fetchone()[0] == "imported"


def test_a_mixed_release_killed_half_way_stays_one_album(s, monkeypatch):
    rel = mixed(s)
    again = killed_at(monkeypatch, "_move", 2)
    with pytest.raises(KeyboardInterrupt):
        run(s, Net(rel))
    again()
    unlock(s)
    status, _ = run(s, Net(rel), as_is=True)
    (a,) = store.all_there(db.open_db(s.app_db))
    assert status == "ok" and len(a["discs"]) == 2 and not filing.verify(a) and not notes(s)
    assert len([f for f in tree(s.library_dir) if f.endswith((".wav", ".flac"))]) == 2


def test_a_refused_release_is_put_back_and_blocks_nothing(s, monkeypatch):
    rel = mixed(s)
    real = picks.write_all
    monkeypatch.setattr(picks, "write_all", lambda *a: ("failed", "the tag write was refused"))
    _, log = run(s, Net(rel))
    assert any("the tag write was refused" in x for x in log)
    assert not notes(s) and not tree(s.library_dir)
    monkeypatch.setattr(picks, "write_all", real)
    disc(s.downloads_dir / "Next")
    bring(s, "Next")
    run(s, Net(release(THREE)))
    assert [a["release_id"] for a in store.all_there(db.open_db(s.app_db))] == [THREE]


def test_a_move_that_fails_takes_back_what_was_moved(s, monkeypatch):
    for n in (1, 2):
        disc(s.downloads_dir / "Rip" / f"CD{n}")
    bring(s, "Rip")
    rel = release(media=[medium(1, "abc", (3, 3, 3)), medium(2, "xyz", (3, 3, 3))])
    real = os.rename

    def rename(a, b):
        if str(b).endswith("CD2.wav"):
            raise OSError(18, "Invalid cross-device link")
        return real(a, b)

    monkeypatch.setattr(filing.os, "rename", rename)
    _, log = run(s, Net(rel))
    assert not notes(s) and not tree(s.library_dir) and any("cross-device" in x for x in log)
    left = tree(s.inbox_dir) + tree(s.music_root / "Band")
    assert len([f for f in left if f.endswith(".wav")]) == 2


def test_a_loose_file_that_takes_no_tags_waits_for_a_person(s):
    disc(s.downloads_dir / "Rip" / "CD1")
    (s.downloads_dir / "Rip" / "CD2").mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:r=44100:d=4",
                    str(s.downloads_dir / "Rip" / "CD2" / "01.ac3")], check=True)  # fmt: skip
    assert "takes no tags" in parts.read(str(s.downloads_dir / "Rip")).why[0]


def test_a_failed_pick_of_gathered_discs_is_put_back_under_its_names(s, monkeypatch):
    c, ids = db.open_db(s.app_db), []
    for n in (1, 2):
        folder = s.inbox_dir / "Band" / f"Rip CD{n}"
        disc(folder)
        ids.append(review.ensure_album(c, str(folder), rel=f"inbox/Band/Rip CD{n}", artist_folder="Band"))
    rel = release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)), medium(2, ("X", "Y", "Z"), (3, 3, 3))])
    monkeypatch.setattr(picks, "mb_release", lambda client, mbid: rel)
    before = tree(s.inbox_dir)
    for i in ids:
        pick(c, i, ONE)
    real = os.rename

    def rename(a, b):
        if str(b).endswith("CD2.wav") and str(b).startswith(str(s.library_dir)):
            raise OSError(5, "Input/output error")
        return real(a, b)

    monkeypatch.setattr(filing.os, "rename", rename)
    from test_beets import OFFLINE

    do(s, c, picks.queue(c, ids, plugins=OFFLINE))
    assert tree(s.inbox_dir) == before and not store.all_there(c) and not notes(s)


# --- out of it, and onto another release -----------------------------------------------------------


@pytest.mark.parametrize("name,nth,after", [("os.rename", 1, True), ("os.rename", 2, True), ("os.remove", 1, False)])
def test_an_undo_killed_is_finished_by_the_next(s, filed, monkeypatch, name, nth, after):  # noqa: F811
    c, aid, _ = filed
    before = store.get(c, aid)
    again = killed_at(monkeypatch, name, nth, after)
    with pytest.raises(KeyboardInterrupt):
        filing.take_out(c, s, aid, "me")
    again()
    out = filing.take_out(c, s, aid, "me")
    assert store.get(c, aid) is None and out["files"] == len(store.files(before))
    assert not tree(s.library_dir) and not notes(s)
    undone = picks.read_tsv(str(s.work_dir / "Band" / "undone.tsv"))
    assert len(undone) == len({tuple(r[1:]) for r in undone}) >= 2


@pytest.mark.parametrize("nth", range(1, 4))
def test_a_re_match_killed_is_finished_by_the_next(s, filed, monkeypatch, nth):  # noqa: F811
    c, aid, rel = filed
    new = {**rel, "id": TWO, "title": "Other", "media": [{**m, "position": 3 - m["position"]} for m in rel["media"]]}
    again = killed_at(monkeypatch, "os.rename", nth, after=True)
    try:
        filing.rematch(c, s, aid, new, "me", 7)
    except KeyboardInterrupt:
        again()
        filing.rematch(c, s, aid, new, "me", 7)
    again()
    a = store.get(c, aid)
    assert a["release_id"] == TWO and a["folder"].endswith("Other") and not filing.verify(a)
    assert not notes(s) and not any("yamlo-tmp" in f for f in tree(s.library_dir))
    filing.take_out(c, s, aid, "me")
    assert not tree(s.library_dir)


def test_a_folder_an_undone_album_had_can_be_taken_again(s, filed):  # noqa: F811
    c, aid, rel = filed
    folder, unit = store.get(c, aid)["folder"], filing.take_out(c, s, aid, "me")["folder"]
    r, other = parts.read(unit), {**rel, "id": TWO, "title": "Wrong"}
    pl = picks.Place("Band", str(s.work_dir / "Band"))
    second = filing.put(c, s, pl, r, parts.lay(r.parts, other), other, "me")
    filing.rematch(c, s, second, rel, "me", 9)
    a = store.get(c, second)
    assert a["folder"] == folder and not filing.verify(a) and later.refusal(c, a, rel) is not None


@pytest.mark.parametrize("what", ["undo", "rematch", "remove"])
def test_the_next_run_of_the_artist_is_not_stopped_by_it(s, what):
    disc(s.downloads_dir / "Rip")
    bring(s, "Rip")
    run(s, Net(release()))
    c = db.open_db(s.app_db)
    aid = store.public(store.all_there(c)[0]["id"])
    if what == "undo":
        filing.take_out(c, s, aid, "me")
    elif what == "rematch":
        filing.rematch(c, s, aid, release(TWO, title="Other"), "me", 5)
    else:
        filing.run_remove(c, s, None, filing.plan_remove(c, s, str(aid)))
        store.set_state(c, aid, "removed")
    disc(s.downloads_dir / "Next")
    bring(s, "Next")
    status, log = run(s, Net(release(THREE, title="Third")))
    assert status == "ok", log[-5:]


# --- killed at any point -----------------------------------------------------------------------------


class Killed(BaseException):
    pass


def killed_at_nth(m, nth):
    """The nth change to the disk, of any kind, is never made."""
    n = []
    for name, real in [(x, getattr(os, x)) for x in ("rename", "replace", "remove", "rmdir", "makedirs")]:

        def change(*a, _real=real, **k):
            n.append(1)
            if len(n) == nth:
                raise Killed
            return _real(*a, **k)

        m.setattr(os, name, change)


@pytest.mark.parametrize("what", ["put", "undo", "rematch"])
def test_killed_at_any_point_nothing_is_lost(tmp_path, monkeypatch, what):
    names = [("Uno", "Dos", "Tres"), ("X", "Y", "Z")]
    rel = release(media=[medium(1, names[0], (3, 3, 3)), medium(2, names[1], (3, 3, 3)), medium(3, ("Bonus",), (4,))])
    swapped = release(TWO, [medium(1, names[1], (3, 3, 3)), medium(2, names[0], (3, 3, 3)), rel["media"][2]], "Other")
    nth, killed = 0, True
    while killed:
        nth, killed = nth + 1, False
        root = tmp_path / str(nth)
        down = root / "music" / "downloads"
        s = settings_for(root, downloads_dir=down)
        for n in (1, 2):
            disc(down / "Rip" / f"CD{n}")
        image(down / "Rip" / "CD3" / "01.wav", 4)
        subprocess_flac(down / "Rip" / "CD3" / "01.wav")
        unit = s.inbox_dir / "Band" / "Rip"
        shutil.copytree(down / "Rip", unit, copy_function=os.link)
        seeded = {p: p.read_bytes() for p in down.rglob("*") if p.is_file()}
        c, pl = db.open_db(s.app_db), picks.Place("Band", str(s.work_dir / "Band"))

        def put(s=s, c=c, pl=pl, unit=unit):
            r = parts.read(str(unit))
            return filing.put(c, s, pl, r, parts.lay(r.parts, rel), rel, "me")

        aid = put() if what != "put" else None
        act = {"put": put, "undo": lambda a=aid, c=c, s=s: filing.take_out(c, s, a),
               "rematch": lambda a=aid, c=c, s=s: filing.rematch(c, s, a, swapped, "me", 3)}[what]  # fmt: skip
        with monkeypatch.context() as m:
            killed_at_nth(m, nth)
            try:
                act()
            except Killed:
                killed = True
        filing.finish(c, s, pl)
        there = store.all_there(c)
        done = {"put": bool(there), "undo": not there, "rematch": bool(there) and there[0]["release_id"] == TWO}[what]
        if not done:  # killed before it had begun
            act()
        there = store.all_there(c)
        full, empty = (s.inbox_dir, s.library_dir) if what == "undo" else (s.library_dir, s.inbox_dir)
        assert len([f for f in tree(full) if f.endswith((".wav", ".flac"))]) == 3, nth
        assert not [f for f in tree(empty) if f.endswith((".wav", ".flac"))], nth
        assert len(there) == (what != "undo") and not any(filing.verify(a) for a in there), nth
        assert not notes(s) and not [f for f in tree(root) if "yamlo-" in f], nth
        assert all(p.read_bytes() == b for p, b in seeded.items()), nth
        c.close()
        shutil.rmtree(root)
    assert nth > 5


# --- what a folder holds, and which release it is --------------------------------------------------


def test_one_disc_split_beside_itself_never_gets_the_other_cut(tmp_path):
    for n in (1, 2):
        disc(tmp_path / "Rip" / f"CD{n}")
    for n in (1, 2, 3):
        image(tmp_path / "Rip" / "CD1" / f"0{n}.wav", 3)
    r = parts.read(str(tmp_path / "Rip"))
    assert r is not None and len(r.images) == 2 and "beside it already" in r.why[0]


def test_a_video_beside_the_discs_is_no_track_of_theirs(s):
    disc(s.downloads_dir / "Rip" / "CD1")
    film = s.downloads_dir / "Rip" / "CD1" / "Extra" / "Film.mp4"
    film.parent.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=2:s=64x64:r=5", "-f", "lavfi", "-i",
                    "sine=d=2", "-c:v", "mpeg4", str(film)], check=True)  # fmt: skip
    was = film.read_bytes()
    bring(s, "Rip")
    run(s, Net(release()))
    (a,) = store.all_there(db.open_db(s.app_db))
    assert not filing.verify(a) and [d["file"] for d in a["discs"]] == ["Real Title.wav"]
    # it stays where it was brought to, as it was
    left = s.music_root / "Band" / "Rip" / "CD1" / "Extra" / "Film.mp4"
    assert os.path.samefile(left, film) and film.read_bytes() == was


def test_loose_tracks_go_by_their_own_numbers(tmp_path):
    disc(tmp_path / "Rip" / "CD1")
    tone(tmp_path / "Rip" / "CD2" / "Alpha.flac", 4, 440, title="Alpha", n=2)
    tone(tmp_path / "Rip" / "CD2" / "Beta.flac", 5, 880, title="Beta", n=1)
    assert parts.read(str(tmp_path / "Rip")).parts[1].files == ["Beta.flac", "Alpha.flac"]


def test_more_releases_than_are_looked_at_is_not_sure(tmp_path):
    ids = [f"{i:08d}-1111-4111-8111-111111111111" for i in range(matching.MAX_FETCHED + 4)]
    net = Net(release(ids[0]), *(release(i, [medium(1, "xy", (50, 50))]) for i in ids[1:-1]), release(ids[-1]))
    disc(tmp_path / "Album")
    m = matching.match(parts.read(str(tmp_path / "Album")), net, net.full)
    assert m.release is None and "too many" in m.why


def test_a_disc_still_seeded_can_be_cut(s):
    c, aid, folder = waiting(s)
    d = s.downloads_dir / "Rip"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(d / "disc.wav"), "-b:a", "192k", str(d / "disc.mp3")], check=True
    )
    os.unlink(d / "disc.wav")
    os.unlink(folder / "disc.wav")
    os.link(d / "disc.mp3", folder / "disc.mp3")
    want = (d / "disc.mp3").read_bytes()
    out = do(s, c, whole_review.queue_cut(c, aid, "me"))
    assert "done" in json.dumps(out, default=str), out
    assert (d / "disc.mp3").read_bytes() == want


# --- spare copies ------------------------------------------------------------------------------------


def test_a_number_alone_does_not_make_the_same_track(s):
    c, b = db.open_db(s.app_db), s.music_root / "Band"
    tone(b / "Album" / "1-01 Alpha.flac", 4, 440)
    keep = [tone(b / "Album" / "1-07 Omega.mp3", 4, 880)]
    tone(b / "Hits" / "4 Non Bands - One.flac", 5, 440)
    keep.append(tone(b / "Hits" / "4 Non Bands - Two.mp3", 6, 880))
    tone(b / "Skits" / "01.flac", 4, 440, title="Untitled", n=1)
    keep.append(tone(b / "Skits" / "09.mp3", 5, 880, title="Untitled", n=9))
    same = tone(b / "Album" / "1-01 Alpha.mp3", 4, 440)
    assert sweep(c, s).removed == [str(same)] and all(p.exists() for p in keep)


@pytest.mark.parametrize("how", ["unreadable", "not there"])
def test_a_torrent_store_that_cannot_be_read_marks_instead(s, how):
    c, a = db.open_db(s.app_db), s.music_root / "Band" / "Album"
    tone(a / "01.flac")
    tone(a / "01.mp3")
    shutil.rmtree(s.torrents_dir, ignore_errors=True)
    if how == "unreadable":
        s.torrents_dir.mkdir(parents=True)
        (s.torrents_dir / "x.torrent").write_bytes(b"garbage")
    w = sweep(c, s)
    assert not w.removed and len(w.marked) == 1
