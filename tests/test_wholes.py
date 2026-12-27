"""Whole discs: never cut. A folder read as parts, the release found from the
rip itself, the discs into the library as the links they were with one cue
each, what waits for a person and why, the Review import, the cut, undo,
another release, and the delete."""

import csv
import json
import os
import shutil

import pytest
from test_beets import OFFLINE
from test_pipeline import NoNet, needs_tools, rows, settings_for
from test_play import image, picture, sheet

from yamlo import db, deletes, picks, review, tasks
from yamlo.audio import audio_hash
from yamlo.normalise.cue import parse_cue_text
from yamlo.pipeline import Options, Pipeline, read_held, run_artist
from yamlo.wholes import file as filing
from yamlo.wholes import match as matching
from yamlo.wholes import parts, store
from yamlo.wholes import review as whole_review
from yamlo.worker import Worker

ONE, TWO = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
quiet = lambda m: None  # noqa: E731


def medium(pos, names, lengths, fmt="CD"):
    return {"position": pos, "format": fmt, "tracks": [
        {"id": f"t{pos}-{n}", "position": n, "title": t, "length": int(s * 1000), "recording": {"id": f"r{pos}-{n}"}}
        for n, (t, s) in enumerate(zip(names, lengths, strict=True), 1)]}  # fmt: skip


def release(rid=ONE, media=None, title="Real Title", catno="ABC-12345", **kw):
    return {"id": rid, "title": title, "artist-credit": [{"name": "The Band"}], "date": "2010-05-01", "country": "GB",
            "release-group": {"id": TWO, "first-release-date": "1975-10-10"},
            "label-info": [{"catalog-number": catno, "label": {"name": "Label"}}],
            "media": media or [medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3))], **kw}  # fmt: skip


class Net(NoNet):
    """MusicBrainz as far as the matching asks it."""

    def __init__(self, *releases, exact=True, toc=None):
        self.all = {r["id"]: r for r in releases}
        self.exact, self.toc = exact, toc

    def releases_for_toc(self, discid, toc):
        ids = set(self.all) if self.toc is None else self.toc(toc)
        return ids, self.exact and bool(ids)

    def full(self, rid):
        return self.all[rid]


def disc(folder, name="disc", **kw):
    image(folder / f"{name}.wav")
    sheet(folder / f"{name}.cue", f"{name}.wav", **kw)
    return folder / f"{name}.wav"


# --- what a folder holds --------------------------------------------------------------------------


def test_read_tells_whole_discs_from_tracks(tmp_path):
    u = tmp_path / "Album"
    disc(u / "CD2")
    disc(u / "CD10")
    image(u / "bonus" / "01 x.wav", 2)
    r = parts.read(str(u))
    assert [(p.image, os.path.basename(p.folder), len(p.seconds)) for p in r.parts] == [
        (False, "bonus", 1), (True, "CD2", 3), (True, "CD10", 3)]  # fmt: skip
    assert r.tracks == 7 and not r.why
    assert [round(x, 1) for x in r.images[0].seconds] == [3.0, 3.0, 2.9]
    # the own tracks beside one of the images: a person sees to it, the other stays whole
    for n in range(1, 4):
        image(u / "CD2" / f"0{n}.wav", 3)
    assert "beside it already" in parts.read(str(u)).why[0]
    # beside each of them: those are the release
    for n in range(1, 4):
        image(u / "CD10" / f"0{n}.wav", 3)
    assert parts.read(str(u)) is None
    plain = tmp_path / "Plain"
    image(plain / "01.wav", 2)
    assert parts.read(str(plain)) is None


def test_a_cue_that_does_not_fit_says_so(tmp_path):
    disc(tmp_path / "A", at=(0, 3, 40))
    assert parts.read(str(tmp_path / "A")).why == ["disc.wav: its cue does not fit it"]


def part(*seconds, image=True, folder="/x/CD1"):
    return parts.Part(folder, ["a.flac"] if image else [f"{n}.flac" for n in range(len(seconds))], image,
                      list(seconds), [0] * len(seconds))  # fmt: skip


def test_lay_by_lengths_sides_and_counts():
    two = release(media=[medium(1, "ab", (100, 200)), medium(2, "cd", (300, 50))])
    # swapped discs find their medium by the lengths
    assert parts.lay([part(300, 50), part(100, 200, folder="/x/CD2")], two) == [(2, 0), (1, 0)]
    lp = release(media=[medium(1, "abcd", (100, 200, 300, 50), "Vinyl")])
    assert parts.lay([part(100, 200), part(300, 50)], lp) == [(1, 0), (1, 2)]
    assert isinstance(parts.lay([part(100, 200)], two), str)  # a disc is missing
    assert parts.lay([part(100, 200)], two, whole=False) == [(1, 0)]
    dvd = release(media=[medium(1, "ab", (100, 200)), medium(2, "cd", (300, 50), "DVD-Video")])
    assert parts.lay([part(100, 200)], dvd) == [(1, 0)]
    assert isinstance(parts.lay([part(100, 260)], dvd), str)
    assert parts.lay([part(100, 260)], dvd, lengths=False) == [(1, 0)]


# --- which release ----------------------------------------------------------------------------------


def matched(tmp_path, net, name="Album"):
    u = tmp_path / name
    disc(u)
    return matching.match(parts.read(str(u)), net, net.full)


def test_one_release_with_the_disc_and_the_lengths_is_sure(tmp_path):
    m = matched(tmp_path, Net(release(), release(TWO, [medium(1, "ab", (3, 3))])))
    assert m.release["id"] == ONE and m.places == [(1, 0)]


def test_two_that_fit_wait_unless_the_folder_names_one(tmp_path):
    net = Net(release(), release(TWO, catno="XYZ-777 88"))
    m = matched(tmp_path, net)
    assert m.release is None and "2 releases fit" in m.why and m.fits == sorted([ONE, TWO])
    assert matched(tmp_path, net, "Album (2010, Label, XYZ 77788)").release["id"] == TWO


def test_an_exact_disc_id_beats_wrong_listed_lengths_but_a_guess_does_not(tmp_path):
    off = release(media=[medium(1, ("Uno", "Dos", "Tres"), (90, 60, 80))])
    assert matched(tmp_path, Net(off)).release["id"] == ONE
    m = matched(tmp_path, Net(off, exact=False), "B")
    assert m.release is None and "none with these tracks" in m.why
    # right lengths from a loose match only: not proof enough
    assert matched(tmp_path, Net(release(), exact=False), "C").release is None


def test_a_folder_with_another_number_is_another_pressing(tmp_path):
    m = matched(tmp_path, Net(release()), "Album (2010, Label, QQQ-90817)")
    assert m.release is None and "QQQ-90817" in m.why
    assert matched(tmp_path, Net(release()), "Album (2010, Label, ABC-1234S)").release  # a typo


# --- through the import --------------------------------------------------------------------------------


@pytest.fixture
def s(tmp_path):
    s = settings_for(tmp_path, downloads_dir=tmp_path / "music" / "downloads")
    (tmp_path / "music" / "downloads").mkdir(parents=True)
    return s


def bring(s, name, artist="Band"):
    """The download linked into the artist's folder, as `bring` does."""
    src, dst = s.downloads_dir / name, s.music_root / artist / name
    for p in sorted(src.rglob("*")):
        if p.is_file():
            to = dst / p.relative_to(src)
            to.parent.mkdir(parents=True, exist_ok=True)
            os.link(p, to)
    return src, dst


def run(s, net, **kw):
    log = []
    kw = {"plugins": OFFLINE, **kw}
    return run_artist(s, "Band", Options(**kw), say=log.append, lookups=net), log


@needs_tools
def test_the_discs_go_in_as_the_links_they_were(s, tmp_path):
    rel = release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)),
                         medium(2, ("Cuatro", "Cinco", "Seis"), (3, 3, 3))])  # fmt: skip
    rel["media"][1]["tracks"][0]["artist-credit"] = [{"name": 'Some "Guest"'}]
    for n in (1, 2):
        disc(s.downloads_dir / "Rip" / f"CD{n}", names=("a", "b", "c"))
    picture(s.downloads_dir / "Rip" / "front.jpg")
    (s.downloads_dir / "Rip" / "rip.log").write_text("log")
    src, _ = bring(s, "Rip")
    before = {p: (p.stat().st_ino, p.read_bytes()) for p in sorted(src.rglob("*")) if p.is_file()}
    status, log = run(s, Net(rel))
    assert status == "ok", log
    album = s.library_dir / "The Band" / "1975 - Real Title"
    assert sorted(os.listdir(album)) == ["CD1.cue", "CD1.wav", "CD2.cue", "CD2.wav", "artwork", "cover.jpg", "rip"]
    assert os.path.samefile(album / "CD1.wav", src / "CD1" / "disc.wav")
    assert {p: (p.stat().st_ino, p.read_bytes()) for p in before} == before
    text = (album / "CD2.cue").read_text()
    assert text.startswith(f'REM MUSICBRAINZ_ALBUMID "{ONE}"\n') and "ALBUMVERSION" not in text
    names = "".join(x for x in text.splitlines(True) if "REPLAYGAIN" not in x)  # test_wholes_loud.py
    assert 'REM DATE "1975"\nREM DISCNUMBER 2\nREM TOTALDISCS 2\nPERFORMER "The Band"\nTITLE "Real Title"\n' in names
    got = parse_cue_text(text)["files"][0]
    assert got["file"] == "CD2.wav"
    assert [(t["title"], t["performer"], t["idx"][1]) for t in got["tracks"]] == [
        ("Cuatro", "Some 'Guest'", 10), ("Cinco", "The Band", 235), ("Seis", "The Band", 460)]  # fmt: skip
    c = db.open_db(s.app_db)
    a = store.all_there(c)[0]
    assert (a["release_id"], a["year"], a["artist_folder"]) == (ONE, 1975, "Band")
    assert not filing.verify(a)
    checked = rows(s.work_dir / "Band" / "beets" / "check.tsv")[1:]
    assert len(checked) == 2 and all(r[2] == "" for r in checked), checked
    # nothing was cut, and the artist's folder is empty
    assert not (s.work_dir / "Band" / "normalise" / "originals").exists()
    assert not list((s.music_root / "Band").rglob("*.wav"))
    # broken afterwards: the check says so
    (album / "CD1.cue").write_text("x")
    assert filing.verify(a) == ["CD1.cue: not the tracks the disc has"]


@needs_tools
def test_a_run_cut_short_is_finished(s, monkeypatch):
    disc(s.downloads_dir / "Rip")
    bring(s, "Rip")
    real, calls = filing._write, []

    def dies(path, data):
        calls.append(path)
        raise KeyboardInterrupt

    monkeypatch.setattr(filing, "_write", dies)
    with pytest.raises(KeyboardInterrupt):
        run(s, Net(release()))
    monkeypatch.setattr(filing, "_write", real)
    assert calls and not store.all_there(db.open_db(s.app_db))
    os.unlink(s.work_dir / "lock") if (s.work_dir / "lock").exists() else None
    status, log = run(s, Net(release()), start="discs")
    assert status == "ok", log
    a = store.all_there(db.open_db(s.app_db))[0]
    assert not filing.verify(a)


@needs_tools
def test_a_mixed_release_is_one_album_and_the_seeded_track_is_not_written(s):
    u = s.downloads_dir / "Rip"
    disc(u / "CD1")
    image(u / "CD2" / "01.wav", 4)
    subprocess_flac(u / "CD2" / "01.wav")
    src, _ = bring(s, "Rip")
    before = (src / "CD2" / "01.flac").read_bytes()
    rel = release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)), medium(2, ("Bonus",), (4,))])
    status, log = run(s, Net(rel))
    assert status == "ok", log
    album = s.library_dir / "The Band" / "1975 - Real Title"
    assert (src / "CD2" / "01.flac").read_bytes() == before
    from mediafile import MediaFile

    m = MediaFile(album / "2-01 Bonus.flac")
    assert (m.title, m.album, m.albumartist, m.disc, m.track, m.year) == ("Bonus", "Real Title", "The Band", 2, 1, 1975)
    assert m.mb_albumid == ONE and not m.albumdisambig  # as the cue beside it says
    assert os.stat(album / "2-01 Bonus.flac").st_nlink == 1


def subprocess_flac(wav):
    import subprocess

    subprocess.run(["flac", "-s", "--delete-input-file", str(wav)], check=True)


@needs_tools
def test_what_is_not_sure_waits_with_its_reason(s):
    disc(s.downloads_dir / "Two")
    bring(s, "Two")
    disc(s.downloads_dir / "Odd", at=(0, 3, 40))
    bring(s, "Odd")
    status, log = run(s, Net(release(), release(TWO, catno="Z 99999")))
    assert status == "ok", log
    held = read_held(str(s.work_dir / "Band" / "beets" / "held.tsv"))
    assert {os.path.basename(u): h["kind"] for u, h in held.items()} == {"Two": "no-match", "Odd": "cannot-play"}
    parked = s.inbox_dir / "Band"
    assert sorted(os.listdir(parked)) == ["Odd", "Two"]
    # still the seeded file: parking is a rename
    assert os.path.samefile(parked / "Two" / "disc.wav", s.downloads_dir / "Two" / "disc.wav")
    c = db.open_db(s.app_db)
    from yamlo import cards

    assert cards.make(c, s, "Band", identify=False)["cards"] == 2
    facts = {r["name"]: json.loads(r["facts"]) for r in c.execute("SELECT name, facts FROM albums")}
    assert facts["Two"]["held"]["why"] == "2 releases fit it equally" and facts["Two"]["found"] == sorted([ONE, TWO])
    assert (facts["Two"]["discs"], facts["Two"]["files"]) == (1, 3)


@needs_tools
def test_a_release_the_library_has_is_not_taken_twice(s):
    for n in ("One", "Two"):
        disc(s.downloads_dir / n)
        bring(s, n)
    status, log = run(s, Net(release()))
    assert status == "ok", log
    held = read_held(str(s.work_dir / "Band" / "beets" / "held.tsv"))
    assert len(held) == 1 and "the library has this release" in next(iter(held.values()))["why"]
    assert len(store.all_there(db.open_db(s.app_db))) == 1


def test_plan_says_what_stays_whole(s, tmp_path):
    disc(s.music_root / "Band" / "Rip")
    p = Pipeline(s, "Band", Options(plan=True), out=str(tmp_path / "plan"), say=quiet, lookups=Net())
    assert p.step_discs() == "1 releases stay one file per disc"
    assert [o for o in json.loads("[]")] == [] and p.sort()[0] == []


# --- a person decides -------------------------------------------------------------------------------------


def waiting(s, name="Rip", **kw):
    """A parked whole-disc card, its files still links into the downloads."""
    disc(s.downloads_dir / name, **kw)
    folder = s.inbox_dir / "Band" / name
    folder.mkdir(parents=True)
    for p in (s.downloads_dir / name).iterdir():
        os.link(p, folder / p.name)
    bdir = s.work_dir / "Band" / "beets"
    bdir.mkdir(parents=True, exist_ok=True)
    was = s.music_root / "Band" / name
    with open(s.work_dir / "Band" / "parked.tsv", "a", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerow([db.now(), "album", str(was), str(folder)])
    c = db.open_db(s.app_db)
    aid = review.ensure_album(c, str(folder), rel=f"inbox/Band/{name}", artist_folder="Band")
    return c, aid, folder


def pick(c, aid, value, kind="release"):
    v = c.execute("SELECT version FROM albums WHERE id = ?", (aid,)).fetchone()["version"]
    review.set_pick(c, aid, v, kind, value, "", "me")


def do(s, c, tid):
    Worker(s, "w").run_once()
    t = c.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    return t["state"], t["note"]


@needs_tools
def test_a_pick_files_the_discs_and_undo_brings_them_back(s, monkeypatch):
    c, aid, folder = waiting(s)
    # the listed lengths are off: a person's word is enough
    off = release(media=[medium(1, ("Uno", "Dos", "Tres"), (90, 60, 80))])
    monkeypatch.setattr(picks, "mb_release", lambda client, mbid: off)
    monkeypatch.setattr(filing, "cover", lambda *a: b"\xff\xd8jpeg")
    pick(c, aid, ONE)
    assert do(s, c, picks.queue(c, [aid], plugins=OFFLINE))[0] == "done"
    r = c.execute("SELECT status, detail FROM results ORDER BY id DESC LIMIT 1").fetchone()
    assert r["status"] == "imported" and "lengths are off" in r["detail"], dict(r)
    a = store.all_there(c)[0]
    album = s.library_dir / "The Band" / "1975 - Real Title"
    assert a["folder"] == str(album) and sorted(os.listdir(album)) == [
        "Real Title.cue", "Real Title.wav", "cover.jpg", "rip"]  # fmt: skip
    assert os.path.samefile(album / "Real Title.wav", s.downloads_dir / "Rip" / "disc.wav")
    # back again: the same file, the rip's own cue, and nothing of yamlo's
    state, note = do(s, c, picks.queue_card(c, "undo", aid, plugins=OFFLINE))
    assert state == "done", note
    assert sorted(os.listdir(folder)) == ["cover.jpg", "disc.cue", "disc.wav"]
    assert os.path.samefile(folder / "disc.wav", s.downloads_dir / "Rip" / "disc.wav")
    assert not album.exists() and not store.all_there(c)
    assert c.execute("SELECT status FROM albums").fetchone()["status"] != "imported"


@needs_tools
def test_details_by_hand_and_a_wrong_track_count(s):
    c, aid, _ = waiting(s)
    info = {"artist": "Hand", "album": "Made", "date": "1999", "tracks": [{"title": x} for x in "ab"]}
    pick(c, aid, json.dumps(info), "manual")
    do(s, c, picks.queue(c, [aid], plugins=OFFLINE))
    assert "2 tracks, the discs have 3" in c.execute("SELECT detail FROM results").fetchone()["detail"]
    info["tracks"].append({"title": "c", "artist": "Guest"})
    pick(c, aid, json.dumps(info), "manual")
    do(s, c, picks.queue(c, [aid], plugins=OFFLINE))
    a = store.all_there(c)[0]
    assert a["folder"].endswith("Hand/1999 - Made") and a["discs"][0]["tracks"][2]["artist"] == "Guest"


@needs_tools
def test_a_disc_in_one_mp3_goes_in_uncut(s):
    c, aid, folder = waiting(s)
    os.unlink(folder / "disc.wav")
    import subprocess

    subprocess.run(["ffmpeg", "-v", "error", "-i", str(s.downloads_dir / "Rip" / "disc.wav"), "-b:a", "192k",
                    str(folder / "disc.mp3")], check=True)  # fmt: skip
    want = (folder / "disc.mp3").read_bytes()
    pick(c, aid, json.dumps({"artist": "Hand", "album": "Made", "tracks": [{"title": x} for x in "abc"]}), "manual")
    do(s, c, picks.queue(c, [aid], plugins=OFFLINE))
    r = c.execute("SELECT status, detail FROM results").fetchone()
    assert r["status"] == "imported", r["detail"]
    a = store.all_there(c)[0]
    d = a["discs"][0]
    assert d["file"].endswith(".mp3") and len(d["tracks"]) == 3
    assert open(os.path.join(a["folder"], d["file"]), "rb").read() == want
    assert f'FILE "{d["file"]}" WAVE' in open(os.path.join(a["folder"], d["cue"]), encoding="utf-8").read()
    assert all(t["rg_track_gain"] is not None for t in d["tracks"])


@needs_tools
def test_a_disc_that_cannot_play_is_cut_only_when_asked(s):
    c, aid, folder = waiting(s)
    os.unlink(folder / "disc.wav")
    import subprocess

    subprocess.run(["ffmpeg", "-v", "error", "-i", str(s.downloads_dir / "Rip" / "disc.wav"),
                    str(folder / "disc.tta")], check=True)  # fmt: skip
    pick(c, aid, ONE)
    do(s, c, picks.queue(c, [aid], plugins=OFFLINE))
    r = c.execute("SELECT status, detail FROM results").fetchone()
    assert r["status"] == "not-taken" and "Cut it into tracks" in r["detail"]
    assert (folder / "disc.tta").exists()
    state, note = do(s, c, whole_review.queue_cut(c, aid, "me"))
    assert state == "done", note
    assert len([n for n in os.listdir(folder) if n.endswith(".flac")]) == 3 and not (folder / "disc.tta").exists()
    assert "discs" not in json.loads(c.execute("SELECT facts FROM albums").fetchone()["facts"])
    # their hashes are known under the folder the card came from
    man = [r[0] for r in rows(s.work_dir / "Band" / "beets" / "manifest.tsv")[1:]]
    assert len(man) == 3 and all(p.startswith(str(s.music_root / "Band" / "Rip")) for p in man)


# --- afterwards --------------------------------------------------------------------------------------------


@pytest.fixture
def filed(s, monkeypatch):
    monkeypatch.setattr(filing, "cover", lambda *a: b"\xff\xd8jpeg")
    for n in (1, 2):
        disc(s.downloads_dir / "Rip" / f"CD{n}")
    _, unit = bring(s, "Rip")
    c = db.open_db(s.app_db)
    pl = picks.Place("Band", str(s.work_dir / "Band"))
    rel = release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)), medium(2, ("X", "Y", "Z"), (3, 3, 3))])
    r = parts.read(str(unit))
    return c, filing.put(c, s, pl, r, parts.lay(r.parts, rel), rel, "me"), rel


def test_another_release_rewrites_the_cues_only(s, filed):
    c, aid, rel = filed
    old = store.get(c, aid)
    inodes = [os.stat(p).st_ino for p in store.files(old)]
    new = {**rel, "id": TWO, "title": "Other", "release-group": {}, "media": [rel["media"][1], rel["media"][0]]}
    new["media"] = [{**new["media"][0], "position": 1}, {**new["media"][1], "position": 2}]
    assert filing.rematch(c, s, aid, new, "me", 7)["problems"] == []
    a = store.get(c, aid)
    assert a["folder"].endswith("The Band/2010 - Other") and not os.path.exists(old["folder"])
    assert [os.stat(p).st_ino for p in store.files(a)] == inodes
    assert 'TITLE "X"' in open(os.path.join(a["folder"], "CD1.cue")).read()
    # and it can still be taken back to where it came from
    filing.take_out(c, s, aid, "me")
    back = s.inbox_dir / "Band" / "Rip"
    assert os.path.samefile(back / "CD1" / "disc.wav", s.downloads_dir / "Rip" / "CD1" / "disc.wav")
    assert (back / "CD2" / "disc.cue").exists()
    from yamlo import cards

    assert [p["folder"] for p in cards.missing(c, s, "Band")] == [str(back)]


def test_two_editions_say_which_they_are(s, filed):
    c, aid, rel = filed
    disc(s.downloads_dir / "Second" / "CD1")
    _, unit = bring(s, "Second")
    r = parts.read(str(unit))
    pl = picks.Place("Band", str(s.work_dir / "Band"))

    def put(rid, catno):
        other = release(rid, catno=catno)
        return store.get(c, filing.put(c, s, pl, r, parts.lay(r.parts, other), other, "me"))

    a = put("discogs:42", "XYZ-9")
    assert a["folder"].endswith("/1975 - Real Title [XYZ-9]")
    text = open(os.path.join(a["folder"], "Real Title.cue")).read()
    assert text.startswith('REM ALBUMVERSION "XYZ-9"\nREM DATE') and "ALBUMID" not in text
    assert "ALBUMVERSION" not in open(os.path.join(store.get(c, aid)["folder"], "CD1.cue")).read()
    # onto a release of MusicBrainz: both lines
    filing.rematch(c, s, store.public(a["id"]), release(TWO, catno="NEW-1"), "me", 7)
    a = store.get(c, store.public(a["id"]))
    text = open(os.path.join(a["folder"], "Real Title.cue")).read()
    assert text.startswith(f'REM MUSICBRAINZ_ALBUMID "{TWO}"\nREM ALBUMVERSION "NEW-1"\n'), text
    assert not filing.verify(a)


def test_cues_of_before_are_renewed_once_and_changed_ones_left(s, filed, monkeypatch):
    from yamlo import navidrome
    from yamlo.wholes import later

    c, aid, _ = filed
    a = store.get(c, aid)
    cd1, cd2 = (os.path.join(a["folder"], d["cue"]) for d in a["discs"])
    new = open(cd1).read()
    with open(cd1, "w") as fh:
        fh.write(filing.cue_text(a, a["discs"][0], 2, ids=False))
    with open(cd2, "a") as fh:
        fh.write("REM mine\n")
    mine, sound = open(cd2).read(), [os.stat(p).st_mtime_ns for p in store.files(a)]
    asked = []
    monkeypatch.setattr(navidrome, "request_scan", lambda *a, **k: asked.append(1))
    for n, cues in ((1, 1), (1, 0)):
        t = tasks.enqueue(c, later.CUES, {}, who="me")
        Worker(s, name="w").run_once()
        assert tasks.get(c, t)["state"] == "done" and len(asked) == n
        said = [r["result"] for r in c.execute("SELECT result FROM task_steps WHERE task_id = ?", (t,))]
        assert json.loads(said[0])["cues"] == cues
    assert open(cd1).read() == new and open(cd2).read() == mine
    assert [os.stat(p).st_mtime_ns for p in store.files(a)] == sound


def test_another_release_that_does_not_fit_changes_nothing(s, filed):
    c, aid, rel = filed
    before = store.get(c, aid)
    with pytest.raises(filing.Refused):
        filing.rematch(c, s, aid, release(TWO, [medium(1, "ab", (3, 3))]), "me")
    assert store.get(c, aid) == before and not filing.verify(before)


def test_a_file_yamlo_does_not_know_stops_the_undo(s, filed):
    c, aid, _ = filed
    a = store.get(c, aid)
    with open(os.path.join(a["folder"], "notes.txt"), "w") as fh:
        fh.write("mine")
    with pytest.raises(filing.Refused, match="notes.txt"):
        filing.take_out(c, s, aid)
    assert not filing.verify(a)


def test_the_delete_wants_another_copy(s, filed):
    c, aid, _ = filed
    a = store.get(c, aid)
    did = deletes.plan_now(c, s, filing.REMOVE, str(aid), "me")
    shutil.rmtree(s.downloads_dir / "Rip")
    with pytest.raises(tasks.Stopped, match="no other copy"):
        deletes.plan_now(c, s, filing.REMOVE, str(aid), "me")
    with pytest.raises(tasks.Stopped, match="no other copy"):
        filing.run_remove(c, s, None, json.loads(deletes.get(c, did)["plan"]))
    assert not filing.verify(a)


def test_the_delete_leaves_the_download(s, filed):
    c, aid, _ = filed
    a = store.get(c, aid)
    want = [audio_hash(p) for p in store.files(a)]
    plan = filing.plan_remove(c, s, str(aid))
    filing.after_remove(c, s, None, plan, filing.run_remove(c, s, None, plan))
    assert not os.path.exists(os.path.dirname(a["folder"])) and store.get(c, aid) is None
    assert [audio_hash(str(s.downloads_dir / "Rip" / f"CD{n}" / "disc.wav")) for n in (1, 2)] == want


def test_a_whole_disc_from_discogs_is_named_by_the_albums_own_year():
    from yamlo.wholes import file as filing

    rel = {"id": "discogs:7", "title": "T", "date": "2011", "media": [], "info": {"original_date": "1971"}}
    assert filing.album_of(rel)["year"] == 1971
    assert filing.album_of({**rel, "info": {}})["year"] == 2011
