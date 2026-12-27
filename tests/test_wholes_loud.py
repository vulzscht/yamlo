"""Levelling of whole discs: measured per cue track, written into the cues."""

import json
import math
import os
import struct
import wave
from types import SimpleNamespace

import pytest
from test_pipeline import needs_tools
from test_wholes import (  # noqa: F401 -- fixtures
    TWO,
    Net,
    bring,
    disc,
    filed,
    image,
    medium,
    release,
    run,
    s,
    subprocess_flac,
)

from yamlo import db, tasks
from yamlo.wholes import file as filing
from yamlo.wholes import later, loud, store
from yamlo.worker import Worker


def tone(path, levels, seconds=3, rate=44100):
    """One stretch per level, a 1 kHz sine in both channels; 0: silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        for lv in levels:
            w.writeframes(b"".join(struct.pack("<hh", *(int(32767 * lv * math.sin(2 * math.pi * 1000 * i / rate)),) * 2)
                                   for i in range(seconds * rate)))  # fmt: skip
    return str(path)


def album(starts, loose=0):
    discs = [{"disc": 1, "image": True, "tracks": [{"start": x} for x in starts]}]
    discs += [{"disc": 2, "image": False, "tracks": [{"start": 0}]} for _ in range(loose)]
    return {"info": {}, "discs": discs}


@needs_tools
def test_each_stretch_is_measured_as_the_file_of_it_would_be(tmp_path):
    whole = tone(tmp_path / "disc.wav", (0.5, 0.05, 0))
    cut = [tone(tmp_path / f"{n}.wav", (lv,)) for n, lv in enumerate((0.5, 0.05))]
    a = album((0, 225, 450))
    assert loud.level(a, [[whole]], 2)
    one, two, silence = a["discs"][0]["tracks"]
    for t, p in zip((one, two), cut, strict=True):
        m = loud.measure(p)
        assert t["rg_track_gain"] == pytest.approx(m.gain, abs=0.11) and t["rg_track_peak"] == pytest.approx(
            m.peak, abs=0.01)  # fmt: skip
    assert two["rg_track_gain"] - one["rg_track_gain"] == pytest.approx(20, abs=0.2)
    assert silence["rg_track_gain"] is None and loud.rem(silence, "track") == []
    # the album: the power of the blocks that count, so near the loud track
    assert one["rg_track_gain"] < a["info"]["rg_album_gain"] < one["rg_track_gain"] + 3.2
    assert a["info"]["rg_album_peak"] == one["rg_track_peak"]
    assert loud.levelled(a) and not loud.levelled(album((0,)))


@needs_tools
def test_it_is_what_beets_works_out_for_the_same_tracks(tmp_path):
    import logging

    from beets import config
    from beetsplug.replaygain import FfmpegBackend, PeakMethod, RgTask

    whole = tone(tmp_path / "disc.wav", (0.5, 0.2))
    files = [tone(tmp_path / f"{n}.wav", (lv,)) for n, lv in enumerate((0.5, 0.2))]
    log = logging.getLogger("beets-test")
    task = RgTask([SimpleNamespace(filepath=p) for p in files], "x", 89, PeakMethod.true, "ffmpeg", log)
    FfmpegBackend(config["replaygain"], log).compute_album_gain(task)
    a = album((0, 225))
    loud.level(a, [[whole]])
    assert [t["rg_track_gain"] for t in a["discs"][0]["tracks"]] == [
        pytest.approx(g.gain, abs=0.11) for g in task.track_gains]  # fmt: skip
    assert a["info"]["rg_album_gain"] == pytest.approx(task.album_gain.gain, abs=0.11)
    assert a["info"]["rg_album_peak"] == pytest.approx(task.album_gain.peak, abs=0.01)


@needs_tools
def test_what_cannot_be_measured_or_was_stopped_changes_nothing(tmp_path):
    p = tone(tmp_path / "disc.wav", (0.5,))
    (tmp_path / "bad.flac").write_bytes(b"no audio")
    a = album((0,), loose=1)
    with pytest.raises(loud.Unread):
        loud.level(a, [[p], [str(tmp_path / "bad.flac")]])
    assert loud.level(a, [[p], [p]], stop=lambda: True) is False
    assert a == album((0,), loose=1)


@needs_tools
def test_an_import_says_it_in_the_cues_and_another_release_keeps_it(s, filed):  # noqa: F811
    c, aid, rel = filed
    a = store.get(c, aid)
    text = open(os.path.join(a["folder"], "CD1.cue")).read()
    g, t = a["info"]["rg_album_gain"], a["discs"][0]["tracks"][1]
    head, first, second, _ = text.split("  TRACK ")
    assert f"\nREM REPLAYGAIN_ALBUM_GAIN {g:+.2f} dB\nREM REPLAYGAIN_ALBUM_PEAK " in head and "_TRACK_" not in head
    want = f"    REM REPLAYGAIN_TRACK_GAIN {t['rg_track_gain']:+.2f} dB\n    REM REPLAYGAIN_TRACK_PEAK "
    assert want in second and "_ALBUM_" not in second and second.index(want) < second.index("INDEX 01")
    assert not filing.verify(a)
    # the discs swapped: each keeps its own
    a["discs"][0]["tracks"][0]["rg_track_gain"] = 1.25
    store.save_levels(c, a)
    new = {**rel, "id": TWO, "media": [{**rel["media"][1], "position": 1}, {**rel["media"][0], "position": 2}]}
    assert filing.rematch(c, s, aid, new, "me", 7)["problems"] == []
    b = store.get(c, aid)
    levels = [[t["rg_track_gain"] for t in d["tracks"]] for d in b["discs"]]
    at = [d["medium"] for d in b["discs"] if d["tracks"][0]["rg_track_gain"] == 1.25]
    assert b["info"]["rg_album_gain"] == g and len(at) == 1, levels
    assert "GAIN +1.25 dB" in open(os.path.join(b["folder"], f"CD{at[0]}.cue")).read()


@needs_tools
def test_a_loose_track_gets_it_as_tags(s):  # noqa: F811
    from mediafile import MediaFile

    u = s.downloads_dir / "Rip"
    disc(u / "CD1")
    image(u / "CD2" / "01.wav", 4)
    subprocess_flac(u / "CD2" / "01.wav")
    bring(s, "Rip")
    rel = release(media=[medium(1, ("Uno", "Dos", "Tres"), (3, 3, 3)), medium(2, ("Bonus",), (4,))])
    status, log = run(s, Net(rel))
    assert status == "ok", log
    a = store.all_there(db.open_db(s.app_db))[0]
    m, t = MediaFile(os.path.join(a["folder"], "2-01 Bonus.flac")), a["discs"][1]["tracks"][0]
    assert t["rg_track_gain"] is not None
    assert (m.rg_track_gain, m.rg_album_gain) == (t["rg_track_gain"], a["info"]["rg_album_gain"])


@needs_tools
def test_an_import_goes_on_without_it(s, monkeypatch):  # noqa: F811
    def no(*a, **k):
        raise loud.Unread("ffmpeg: exit code 1")

    monkeypatch.setattr(loud, "measure", no)
    disc(s.downloads_dir / "Rip")
    bring(s, "Rip")
    assert run(s, Net(release()))[0] == "ok"
    a = store.all_there(db.open_db(s.app_db))[0]
    assert not loud.levelled(a) and not filing.verify(a)


@needs_tools
def test_albums_of_before_are_measured_once_and_a_stop_goes_on(s, filed, monkeypatch):  # noqa: F811
    c, aid, _ = filed
    a = store.get(c, aid)
    cues = [os.path.join(a["folder"], d["cue"]) for d in a["discs"]]
    now, sound = [open(p).read() for p in cues], [os.stat(p).st_mtime_ns for p in store.files(a)]
    for k in loud.ALBUM:
        del a["info"][k]
    for d in a["discs"]:
        for t in d["tracks"]:
            for k in loud.TRACK:
                del t[k]
    store.save_levels(c, a)
    for p, d in zip(cues, a["discs"], strict=True):
        with open(p, "w") as fh:
            fh.write(filing.cue_text(a, d, 2))
    assert "REPLAYGAIN" not in open(cues[0]).read() and not filing.verify(a)
    # stopped while it measures: nothing is half done, and it is not finished
    calls = []
    r = tasks.Run(c, {"id": 0, "who": "me"}, {}, s, stopping=lambda: len(calls) > 1 or calls.append(1))
    with pytest.raises(tasks.Interrupted):
        later.step_cues(r)
    assert store.get(c, aid) == {**a, "updated": store.get(c, aid)["updated"]}
    for n in (1, 0):
        t = tasks.enqueue(c, later.CUES, {}, who="me")
        Worker(s, name="w").run_once()
        said = json.loads(c.execute("SELECT result FROM task_steps WHERE task_id = ?", (t,)).fetchone()[0])
        assert (said["measured"], said["cues"], said["problems"]) == (n, 2 * n, [])
    assert [open(p).read() for p in cues] == now
    assert [os.stat(p).st_mtime_ns for p in store.files(a)] == sound
