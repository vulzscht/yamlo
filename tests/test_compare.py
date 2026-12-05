"""Comparing the copies of a double: where each came from (the move logs,
followed through moves inside the library; parked.tsv for an inbox folder),
what its rip log says, a lossy source's low-pass, the DR value, the same
audio shifted by a read offset, and which copy the checks call better."""

import dataclasses
import json
import os

import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_doubles import JSON, ME, M, add, lib_of, make_settings, needs_tools, tones

from yamlo import compare, db, doubles, fixtures, tasks
from yamlo.web import create_app
from yamlo.worker import Worker

RATE = 44100

EAC_LOG = """Exact Audio Copy V1.6 from 23. October 2020

Read offset correction                      : 6

Track  1

     Filename C:\\rip\\01.wav

     Peak level 98.1 %
     Test CRC 1A2B3C4D
     Copy CRC 1A2B3C4D
     Accurately ripped (confidence 12)  [AAAA1111]  (AR v2)
     Copy OK

Track  2

     Filename C:\\rip\\02.wav

     Suspicious position 0:01:23

     Test CRC 0BADF00D
     Copy CRC 0BADBEEF
     Track not present in AccurateRip database
     Copy finished

All tracks accurately ripped

==== Log checksum 0123456789ABCDEF ====
"""

XLD_LOG = """X Lossless Decoder version 20230627 (156.2)

Track 01
    CRC32 hash (test run)  : 11111111
    CRC32 hash             : 11111111
    AccurateRip v1 signature : 22222222
        ->Accurately ripped (v1+v2, confidence 3+2/5)
    Statistics
        Read error                           : 0
        Damaged sector count                 : 0

Track 02
    CRC32 hash (test run)  : 33333333
    CRC32 hash             : 33333333
        ->Accurately ripped (v2, confidence 5/5)
    Statistics
        Read error                           : 2
        Damaged sector count                 : 0

-----BEGIN XLD SIGNATURE-----
"""


def test_a_rip_log_says_what_it_verified():
    eac = compare.parse_log(EAC_LOG)
    assert eac == {"ripper": "EAC", "tracks": 2, "accurate": 1, "not_in_ar": 1, "errors": 1, "crc_mismatch": 1,
                   "checksum": True}  # fmt: skip
    xld = compare.parse_log(XLD_LOG)
    assert (xld["ripper"], xld["tracks"], xld["accurate"], xld["errors"], xld["crc_mismatch"]) == ("XLD", 2, 2, 2, 0)
    assert xld["checksum"]


OLD_EAC_LOG = """EAC extraction logfile from 23. November 2007, 21:23 for CD
Band / Record

Range status and errors

Selected range

     Peak level 100.0 %
     Range quality 100.0 %
     CRC 5F3E2A1B
     Copy OK

No errors occured
"""


def test_an_old_range_log_is_still_an_eac_log():
    p = compare.parse_log(OLD_EAC_LOG)
    assert (p["ripper"], p["tracks"], p["accurate"], p["errors"]) == ("EAC", 1, 0, 0)
    # a Japanese log read as CP1251: the header's "EAC" runs into other letters
    assert compare.parse_log("EAC\u0425\u2116\u0439 from 8. 2005\n     CRC 5F3E2A1B\n")["ripper"] == "EAC"


def test_rip_logs_are_found_in_rip_and_read_as_utf16(tmp_path):
    (tmp_path / "rip").mkdir()
    (tmp_path / "rip" / "disc.log").write_bytes(EAC_LOG.encode("utf-16"))
    (tmp_path / "beets.log").write_text("import started\n")  # not a rip log
    s = compare.log_summary(str(tmp_path))
    assert (s["found"], s["accurate"], s["errors"], s["ripper"], s["files"]) == (1, 1, 1, "EAC", ["disc.log"])
    assert compare.log_summary(str(tmp_path / "missing"))["found"] == 0


def noise(seconds=20.0, seed=1, amp=0.3):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal((int(RATE * seconds), 2)) * amp * 32767).clip(-32767, 32767).astype("<i2")


def lowpass(x, hz):
    f = np.fft.rfft(x.astype(np.float64), axis=0)
    f[np.fft.rfftfreq(len(x), 1 / RATE) > hz] = 0
    return np.fft.irfft(f, n=len(x), axis=0).clip(-32767, 32767).astype("<i2")


def test_a_lowpass_shows_a_lossy_source_and_full_band_does_not():
    x = noise()
    assert compare.cutoff(x, RATE) is None
    c = compare.cutoff(lowpass(x, 16000), RATE)
    assert c is not None and 15500 <= c <= 16250
    assert compare.cutoff(np.zeros((RATE * 5, 2), dtype="<i2"), RATE) is None


def test_dr_is_high_for_dynamics_and_low_for_a_clipped_master():
    quiet = noise(amp=0.05)
    quiet[::RATE] = 30000  # a few loud peaks over a quiet body
    loud = noise(amp=3.0)  # clipped flat at full scale
    assert compare.dr_value(quiet, RATE) > compare.dr_value(loud, RATE) + 8
    a = compare.analyse(loud.tobytes(), RATE)
    assert a["clipped"] > 1000 and a["peak"] == 0.0 and a["seconds"] == 20.0


def test_the_same_audio_shifted_by_a_read_offset_is_found():
    a = noise(10)
    b = np.concatenate([np.zeros((30, 2), dtype="<i2"), a[:-30]])  # b's sample n is a's n - 30
    assert compare.find_shift(a.tobytes(), b.tobytes(), RATE) == {"shift": -30, "overlap": len(a) - 30, "differ": 0}
    c = b.copy()
    c[len(c) // 2 + RATE * 2] += 1  # one sample off, outside the looked-up window
    assert compare.find_shift(a.tobytes(), c.tobytes(), RATE)["differ"] == 1
    assert compare.find_shift(a.tobytes(), noise(10, seed=2).tobytes(), RATE) is None
    assert "shifted -30 samples" in compare.same_text([{"shift": -30, "differ": 0}] * 2)
    assert compare.same_text([{"shift": 5, "differ": 0}, {"shift": 5, "differ": 676}]).endswith(
        "; 676 samples differ, in track 2"
    )
    assert compare.same_text([None, None]) == "other audio in all 2 tracks"


def checked(cid, tracks=10, dr=10, clipped=0, lossy=False, errors=0, log=None):
    lg = {"found": 0, "accurate": 0, "errors": 0, "crc_mismatch": 0} if log is None else {"found": 1, **log}
    audio = {"decode_errors": errors, "lossy_source": lossy, "cutoff_khz": 16.0 if lossy else None,
             "cutoff_tracks": tracks if lossy else 0, "dr": dr, "clipped": clipped, "tracks": tracks}  # fmt: skip
    return {"id": cid, "tracks": tracks,
            "checks": {"audio": audio, "log": {"errors": 0, "crc_mismatch": 0, "accurate": 0, **lg}}}  # fmt: skip


def test_the_first_check_that_separates_the_copies_decides():
    verified = {"accurate": 10, "errors": 0, "crc_mismatch": 0}
    # a log with read errors loses to a clean one, before AccurateRip counts
    erred = checked("a", log={"accurate": 10, "errors": 3, "crc_mismatch": 0})
    clean = checked("b", log={"accurate": 0, "errors": 0, "crc_mismatch": 0})
    best, why = compare.rank([erred, clean], same_audio=True)
    assert best == "b" and why[0].startswith("a rip log without errors")
    # AccurateRip over none; a log that verifies nothing is no better than no log
    assert compare.rank([checked("a"), checked("b", log=verified)], True)[0] == "b"
    unverified = {"accurate": 0, "errors": 0, "crc_mismatch": 0}
    assert compare.rank([checked("a"), checked("b", log=unverified)], True)[0] is None
    best, why = compare.rank([checked("a"), checked("b")], True, "676 samples differ, in track 3")
    assert best is None and "read error" in why[0]
    # a lossy source loses whatever its log says
    assert compare.rank([checked("a", lossy=True, log=verified), checked("b")], True)[0] == "b"
    # the same audio, nothing apart: either can go
    assert compare.rank([checked("a"), checked("b")], True) == (None, ["the same audio: either can go"])
    # other audio: two DR more wins; one is too close to tell
    assert compare.rank([checked("a", dr=12), checked("b", dr=7, clipped=900)], False)[0] == "a"
    best, why = compare.rank([checked("a", dr=11), checked("b", dr=10)], False)
    assert best is None and "listen" in why[0]


def write_moves(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write("\t".join(r) + "\n")


def test_origins_follow_moves_inside_the_library_back_to_the_source(tmp_path):
    old_logs = tmp_path / "old" / "moves.tsv"
    s = make_settings(tmp_path)
    s = dataclasses.replace(s, move_logs=(str(tmp_path / "old" / "*.tsv"),))
    L = str(s.library_dir)
    write_moves(old_logs, [("2026-01-01T00:00:00", "item_moved", "/src/old rip/01.flac", f"{L}/B/R/01 A.flac",
                            "1", M[1])])  # fmt: skip
    # a re-match moved it inside the library later
    write_moves(
        s.work_dir / "rematch" / "7" / "moves.tsv",
        [("2026-02-01T00:00:00", "item_moved", f"{L}/B/R/01 A.flac", f"{L}/B/R [2]/01 A.flac", "1", M[1])],
    )
    write_moves(
        s.work_dir / "Band" / "beets" / "moves.tsv",
        [("2026-03-01T00:00:00", "item_moved", "/src/Band/CD/02.flac", f"{L}/B/R [2]/02 B.flac", "2", M[1])],
    )
    write_moves(
        s.work_dir / "Band" / "parked.tsv", [("2026-03-01T00:00:00", "album", "/src/Band/Odd", "/inbox/Band/Odd")]
    )
    o = compare.Origins(s)
    got = o.of_paths([f"{L}/B/R [2]/01 A.flac", f"{L}/B/R [2]/02 B.flac", f"{L}/B/R [2]/03 C.flac"])
    assert [(x["folder"], x["files"], x["log"]) for x in got] == [
        ("/src/Band/CD", 1, "Band"),
        ("/src/old rip", 1, str(old_logs)),
        ("", 1, "not in a move log"),
    ]
    assert got[1]["at"] == "2026-01-01T00:00:00"
    assert o.of_folder("/inbox/Band/Odd") == [{"folder": "/src/Band/Odd", "files": 0, "at": "2026-03-01T00:00:00",
                                               "log": "Band"}]  # fmt: skip


@needs_tools
def test_compare_marks_the_verified_copy_better_and_the_page_shows_why(tmp_path):
    s = make_settings(tmp_path)
    conn = db.open_db(s.app_db)
    lib = lib_of(s)
    L = s.library_dir / "Band"
    a = add(lib, tones(L / "2002 - Four", "flac", fixtures.FLAC), M[4])
    b = add(lib, tones(L / "2002 - Four [B]", "flac", fixtures.FLAC), M[4])
    (L / "2002 - Four [B]" / "rip").mkdir()
    (L / "2002 - Four [B]" / "rip" / "Four.log").write_text(XLD_LOG.replace(": 2", ": 0"))
    write_moves(s.work_dir / "Band" / "beets" / "moves.tsv",
                [("2026-03-01T00:00:00", "item_moved", f"/src/Band/Four CD/0{n}.flac", str(p), "", M[4])
                 for n, p in enumerate(sorted((L / "2002 - Four [B]").glob("*.flac")), 1)])  # fmt: skip
    doubles.plan(conn, s)
    row = conn.execute("SELECT * FROM doubles WHERE mbid = ?", (M[4],)).fetchone()
    copies = {c["id"]: c for c in json.loads(row["copies"])}
    assert copies[f"album:{b.id}"]["origin"][0]["folder"] == "/src/Band/Four CD"
    assert copies[f"album:{a.id}"]["origin"] == []

    client = TestClient(create_app(s))
    r = client.post("/api/v1/doubles/compare", json={"row": row["id"]}, headers={**ME, **JSON})
    assert r.status_code == 200, r.text
    w = Worker(s, name="w")
    while w.run_once():
        pass
    t = tasks.get(conn, r.json()["task"])
    assert t["state"] == "done", t["note"]
    v = doubles.view(doubles.get(conn, row["id"]))
    assert v["compared"] and v["version"] == row["version"] + 1
    assert v["better"]["id"] == f"album:{b.id}" and "AccurateRip" in v["better"]["why"][0]
    other = next(c for c in v["copies"] if c["id"] == f"album:{a.id}")
    assert other["checks"]["audio"]["decode_errors"] == 0 and other["checks"]["log"]["found"] == 0
    kept = next(c for c in v["copies"] if c["id"] != v["keep"])
    assert kept["checks"]["vs_suggested"]["text"] == "the same audio in 2 of 2 tracks, sample for sample"
    assert v["state"] == "ready"  # the same audio: the plan calls it identical
    page = client.get("/doubles?state=ready", headers=ME).text
    assert "better: <b>" in page and "/src/Band/Four CD" in page and "XLD: 2 of 2 AccurateRip" in page
    # a plan run keeps the comparison while the audio stays the same
    doubles.plan(conn, s)
    assert doubles.view(doubles.get(conn, row["id"]))["better"]["id"] == f"album:{b.id}"


def test_compare_of_a_missing_row_is_refused(tmp_path):
    s = make_settings(tmp_path)
    client = TestClient(create_app(s))
    r = client.post("/api/v1/doubles/compare", json={"row": 99}, headers={**ME, **JSON})
    assert r.status_code == 404
    os.makedirs(s.beets_dir, exist_ok=True)
    with pytest.raises(tasks.Stopped):
        doubles.compare_rows(db.open_db(s.app_db), s, 99)


def test_a_spectrogram_frame_has_its_scale_and_the_lowpass_line():
    import io

    from PIL import Image

    from yamlo import spectrum

    blank = io.BytesIO()
    Image.new("RGB", (spectrum.W, spectrum.H), (0, 0, 0)).save(blank, "PNG")
    out = Image.open(io.BytesIO(spectrum.frame(blank.getvalue(), 44100, "album:1  track 1 of 2", 16000.0)))
    assert out.size == (spectrum.W + spectrum.LEFT + 8, spectrum.H + spectrum.TOP + 8)
    y = spectrum.TOP + round(spectrum.H * (1 - 16000 / 22050))
    assert out.getpixel((spectrum.LEFT + 10, y)) == (255, 60, 60)
    plain = Image.open(io.BytesIO(spectrum.frame(blank.getvalue(), 44100, "album:1", None)))
    assert plain.getpixel((spectrum.LEFT + 10, y)) == (0, 0, 0)


@needs_tools
def test_the_spectrum_endpoint_draws_one_track_of_one_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    os.makedirs(tmp_path / "tmp")
    s = make_settings(tmp_path)
    conn = db.open_db(s.app_db)
    lib = lib_of(s)
    L = s.library_dir / "Band"
    a = add(lib, tones(L / "2002 - Four", "flac", fixtures.FLAC), M[4])
    add(lib, tones(L / "2002 - Four [B]", "flac", fixtures.FLAC, (660, 770)), M[4])
    doubles.plan(conn, s)
    row = conn.execute("SELECT * FROM doubles WHERE mbid = ?", (M[4],)).fetchone()
    copies = json.loads(row["copies"])
    copies[0]["checks"] = {"audio": {"track_cutoffs": [16000.0, None]}}
    conn.execute("UPDATE doubles SET copies = ? WHERE id = ?", (json.dumps(copies), row["id"]))
    client = TestClient(create_app(s))
    url = f"/api/v1/doubles/{row['id']}/spectrum"
    r = client.get(url, params={"copy": f"album:{a.id}", "track": 1}, headers=ME)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png" and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(os.listdir(tmp_path / "tmp" / "yamlo-spectra")) == 1
    assert client.get(url, params={"copy": f"album:{a.id}", "track": 1}, headers=ME).content == r.content  # cached
    assert client.get(url, params={"copy": f"album:{a.id}", "track": 3}, headers=ME).status_code == 404
    assert client.get(url, params={"copy": "album:999", "track": 1}, headers=ME).status_code == 404
    page = client.get("/doubles?state=open", headers=ME).text
    assert 'data-spectra="1"' in page and f"album:{a.id}" in page
