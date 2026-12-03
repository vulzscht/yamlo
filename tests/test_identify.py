"""Identification: Disc IDs and TOCs, the MusicBrainz lookups, scans, and
both stages. No live network: lookups go to fakes."""

import csv
import shutil

import pytest

from yamlo import fixtures
from yamlo.identify import lookups as lk
from yamlo.identify import scans, stages, toc
from yamlo.net import NetError

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="needs ffmpeg and flac (the image has them)")
needs_zbar = pytest.mark.skipif(not shutil.which("zbarimg"), reason="needs zbarimg (the image has it)")

# MusicBrainz' own example (https://musicbrainz.org/doc/Disc_ID_Calculation)
MB_OFFSETS = [150, 15363, 32314, 46592, 63414, 80489]
MB_LEADOUT = 95462
MB_DISCID = "49HHV7Eb8UKF3aQiNmu1GR8vKTY-"


def test_disc_id_of_musicbrainz_example():
    assert toc.disc_id(1, 6, MB_LEADOUT, MB_OFFSETS) == MB_DISCID


def eac_log(rows):
    head = "     Track |   Start  |  Length  | Start sector | End sector \n" + "    " + "-" * 57 + "\n"
    return head + "".join(f"        {n}  | 0:00.00 | 0:00.00 |    {a}    |   {b}   \n" for n, a, b in rows) + "\n"


def mb_rows(extra=()):
    starts = [o - 150 for o in MB_OFFSETS]
    ends = [s - 1 for s in starts[1:]] + [MB_LEADOUT - 150 - 1]
    return [(i + 1, a, b) for i, (a, b) in enumerate(zip(starts, ends, strict=True))] + list(extra)


def test_eac_log_gives_the_disc_id():
    assert toc.log_text_tocs(eac_log(mb_rows())) == [(MB_DISCID, toc.toc_string(1, 6, MB_LEADOUT, MB_OFFSETS))]


def test_enhanced_cd_data_track_is_left_out():
    data_start = MB_LEADOUT - 150 + toc.SESSION_GAP
    assert toc.log_text_tocs(eac_log(mb_rows([(7, data_start, data_start + 5000)])))[0][0] == MB_DISCID


def test_utf16_log_file(tmp_path):
    p = tmp_path / "rip.log"
    p.write_bytes(eac_log(mb_rows()).encode("utf-16"))
    assert toc.log_tocs(str(p))[0][0] == MB_DISCID


def test_rows_not_numbered_from_one_give_nothing():
    assert toc.log_text_tocs(eac_log(mb_rows()[1:])) == []


@pytest.mark.parametrize("code, ok", [("4006381333931", True), ("036000291452", True), ("4006381333932", False),
                                      ("0000000000000", False), ("12345", False)])  # fmt: skip
def test_valid_barcode(code, ok):
    assert toc.valid_barcode(code) is ok


def test_same_barcode_and_fold():
    assert toc.same_barcode("036000291452", "0036000291452")
    assert toc.norm("vicl-60201").translate(toc.FOLD) == "V1C160201"


# --- TOCs from audio --------------------------------------------------------


@pytest.fixture(scope="module")
def collection(tmp_path_factory):
    return fixtures.make(tmp_path_factory.mktemp("music"))


def fixture_toc():
    sectors = [fixtures._sectors(s) for _, s, _ in fixtures.TRACKS]
    starts = [sum(sectors[:i]) for i in range(len(sectors))]
    return toc.from_sectors(starts, sum(sectors) - 1)


@needs_tools
def test_image_cue_and_its_catalog(collection, tmp_path):
    album = tmp_path / "img"
    shutil.copytree(collection / "2001 - Image Album", album)
    cue = album / "image.cue"
    cue.write_text("CATALOG 4006381333931\r\n" + cue.read_text())
    barcode, t = toc.cue_info(str(cue), [str(album / "image.flac")])
    assert barcode == "4006381333931"
    assert t == fixture_toc()  # the cue names image.wav: found by stem


@needs_tools
def test_whole_sector_tracks_give_a_toc(tmp_path):
    d = tmp_path / "tracks"
    files = fixtures._tracks(d, "flac", fixtures.FLAC)
    assert toc.tracks_toc([str(f) for f in files]) == fixture_toc()
    # lossy tracks give none
    mp3 = fixtures._tracks(tmp_path / "mp3", "mp3", fixtures.MP3)
    assert toc.tracks_toc([str(f) for f in mp3]) is None


# --- lookups ---------------------------------------------------------------


class FakeClient:
    """Answers by path; records the queries."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def get_json(self, url, params=None, headers=None):
        path = url.split("/ws/2/", 1)[1]
        self.calls.append((path, params))
        a = self.answers.get(path)
        if isinstance(a, Exception):
            raise a
        return a if a is not None else {}


def test_lookups_toc_barcode_catno_release():
    c = FakeClient({
        f"discid/{MB_DISCID}": {"id": MB_DISCID, "releases": [{"id": "r1"}, {"id": "r2"}]},
        "release": {"releases": [
            {"id": "a", "track-count": 10, "label-info": [{"catalog-number": "VICL-60201~2"}]},
            {"id": "b", "track-count": 11, "label-info": [{"catalog-number": "VICL-60201"}]},
            {"id": "c", "track-count": 10, "label-info": [{"catalog-number": "VICL-60202"}]},
        ]},
        "release/r1": {"label-info": [{"catalog-number": "KSLA-0051"}, {"catalog-number": "[none]"}], "barcode": "1"},
    })  # fmt: skip
    m = lk.Lookups(c)
    assert m.releases_for_toc(MB_DISCID, "t") == ({"r1", "r2"}, True)
    assert m.releases_for_catno("VICL-60201", 10) == {"a"}
    m.releases_for_barcode("0036000291452")
    assert "barcode:036000291452" in c.calls[-1][1]["query"]
    assert m.release("r1") == ({"KSLA-0051"}, "1")
    m.release("r1")
    assert sum(1 for p, _ in c.calls if p == "release/r1") == 1  # cached


def test_no_answer_is_counted_not_taken_for_nothing():
    m = lk.Lookups(FakeClient({"discid/x": NetError("musicbrainz.org: HTTP 503 after 4 attempts")}))
    assert m.releases_for_toc("x", "t") == (set(), False)
    assert m.failures == 1


# --- scans -----------------------------------------------------------------

L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
G = ["0100111", "0110011", "0011011", "0100001", "0011101", "0111001", "0000101", "0010001", "0001001", "0010111"]
R = ["".join("1" if b == "0" else "0" for b in c) for c in L]
PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def draw_ean13(code, path):
    """An EAN-13 barcode as a PNG, drawn from the standard's tables."""
    from PIL import Image, ImageDraw

    d = [int(c) for c in code]
    bits = "101" + "".join((L if p == "L" else G)[x] for p, x in zip(PARITY[d[0]], d[1:7], strict=True))
    bits += "01010" + "".join(R[x] for x in d[7:]) + "101"
    module, quiet, height = 4, 12, 220
    im = Image.new("L", ((len(bits) + 2 * quiet) * module, height), 255)
    dr = ImageDraw.Draw(im)
    for i, b in enumerate(bits):
        if b == "1":
            x = (quiet + i) * module
            dr.rectangle([x, 20, x + module - 1, height - 20], fill=0)
    im.save(path)


@needs_zbar
def test_zbar_reads_a_drawn_barcode(tmp_path):
    p = tmp_path / "back.png"
    draw_ean13("4006381333931", p)
    assert scans.zbar(str(p)) == {"4006381333931"}


def test_scan_images_order_and_empties(tmp_path):
    for name in ("front.jpg", "back.jpg", "misc.png", "empty.jpg"):
        (tmp_path / name).write_bytes(b"" if name == "empty.jpg" else b"x")
    (tmp_path / "@eaDir").mkdir()
    (tmp_path / "@eaDir" / "thumb.jpg").write_bytes(b"x")
    images, empty = scans.scan_images(str(tmp_path), 10)
    assert [p.rsplit("/", 1)[1] for p in images] == ["back.jpg", "misc.png", "front.jpg"] and empty == 1


def test_text_catnos_and_barcodes():
    t = "VICL-60201  KSLA 0051  ISBN 12345  CD-123  vizl137\n4 006381 333931"
    assert scans.text_catnos(t) == ["VICL-60201", "KSLA-0051", "VIZL-137"]
    assert scans.text_barcodes(t) == {"4006381333931"}


def test_ocr_text_is_cached(tmp_path, monkeypatch):
    from PIL import Image

    img = tmp_path / "back.png"
    Image.new("L", (800, 600), 255).save(img)
    runs = []

    class R:
        stdout = "VICL-60201"

    monkeypatch.setattr(scans.subprocess, "run", lambda *a, **k: runs.append(a) or R())
    o = scans.Ocr(str(tmp_path / "ocr"))
    assert o.text(str(img), 0) == "VICL-60201" and o.text(str(img), 0) == "VICL-60201"
    assert len(runs) == 1 and o.calls == 1


# --- stages, with fake lookups ---------------------------------------------


class FakeLookups:
    def __init__(self, toc_answers=None, barcode=None, catno=None, releases=None):
        self.toc_answers = toc_answers or {}
        self.barcode = barcode or {}
        self.catno = catno or {}
        self.releases = releases or {}
        self.failures = 0

    def releases_for_toc(self, discid, t):
        return self.toc_answers.get(discid, (set(), False))

    def releases_for_barcode(self, code):
        return self.barcode.get(code, set())

    def releases_for_catno(self, catno, tracks):
        return self.catno.get((catno, tracks), set())

    def release(self, rid):
        return self.releases.get(rid, (set(), ""))


def disc(folder, name, rows):
    d = folder / name
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"not audio; only the log is read")
    (d / "rip.log").write_text(eac_log(rows))
    return d


def shifted(rows, by):
    return [(n, a + by, b + by) for n, a, b in rows]


def test_discs_are_intersected(tmp_path):
    album = tmp_path / "album"
    disc(album, "CD1", mb_rows())
    disc(album, "CD2", shifted(mb_rows(), 7))
    id1 = toc.log_text_tocs(eac_log(mb_rows()))[0][0]
    id2 = toc.log_text_tocs(eac_log(shifted(mb_rows(), 7)))[0][0]
    mb = FakeLookups({id1: ({"a", "b"}, True), id2: ({"b", "c"}, True)})
    cands, ev, exact = stages.identify(str(album), mb)
    assert cands == ["b"] and exact and len(ev) == 2


def test_stage1_rows_and_resume(tmp_path):
    album = tmp_path / "album"
    disc(album, "CD1", mb_rows())
    mb = FakeLookups({MB_DISCID: ({"r1"}, True)})
    out = tmp_path / "work"
    rows = stages.run_stage1([str(album)], mb, str(out))
    assert rows[str(album)][1:4] == ["1", "r1", "exact"]
    stages.run_stage1([str(album)], mb, str(out))  # resumed: nothing appended
    with open(out / "identify.tsv", encoding="utf-8") as fh:
        assert len(list(csv.reader(fh, delimiter="\t"))) == 1


def test_scan_settles_a_tie_by_catalogue_number(tmp_path, monkeypatch):
    (tmp_path / "back.jpg").write_bytes(b"x")
    monkeypatch.setattr(stages, "zbar", lambda p: set())
    monkeypatch.setattr(stages, "ocr_passes", lambda images, ocr, n: iter([(images[0], 0, "VIZL-137 obi")]))
    mb = FakeLookups(releases={"r1": ({"VICL-61661"}, ""), "r2": ({"VIZL-137"}, "")})
    cands, how, ev = stages.scan(str(tmp_path), ["r1", "r2"], "exact", mb, None, stages.ScanOptions())
    assert cands == ["r2"] and how == "exact" and "scans pick 1 of 2" in ev


def test_scan_without_candidates_searches_the_barcode(tmp_path, monkeypatch):
    (tmp_path / "back.jpg").write_bytes(b"x")
    monkeypatch.setattr(stages, "zbar", lambda p: {"4006381333931"})
    mb = FakeLookups(barcode={"4006381333931": {"r9"}})
    assert stages.scan(str(tmp_path), [], "", mb, None, stages.ScanOptions())[:2] == (["r9"], "exact")


def test_scan_without_candidates_falls_back_to_catalogue_numbers(tmp_path, monkeypatch):
    (tmp_path / "back.jpg").write_bytes(b"x")
    (tmp_path / "01.mp3").write_bytes(b"x")
    (tmp_path / "02.mp3").write_bytes(b"x")
    monkeypatch.setattr(stages, "zbar", lambda p: set())
    monkeypatch.setattr(stages, "ocr_passes", lambda images, ocr, n: iter([(images[0], 0, "KSLA-0051")]))
    mb = FakeLookups(catno={("KSLA-0051", 2): {"r5"}})
    assert stages.scan(str(tmp_path), [], "", mb, None, stages.ScanOptions())[:2] == (["r5"], "catno")


def test_stage2_leaves_out_empty_audio(tmp_path):
    album = tmp_path / "album"
    album.mkdir()
    (album / "01.flac").write_bytes(b"")
    rows = stages.run_stage2([[str(album), "2", "a b", "fuzzy", ""]], FakeLookups(), str(tmp_path / "work"))
    row = rows[str(album)]
    assert row[1] == "0" and row[5] == "yes" and "empty" in row[4]
