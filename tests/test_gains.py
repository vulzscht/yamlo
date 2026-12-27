"""Levelling: what beets worked out for an import as is reaches the files."""

import json
import os
import sqlite3
from types import SimpleNamespace

from test_beets import OFFLINE
from test_picks import card, manual, results
from test_pipeline import needs_tools, settings_for

from yamlo import fixtures, gains, picks
from yamlo import library_files as lf
from yamlo.audio import audio_hash
from yamlo.worker import Worker


def rg(path):
    from mediafile import MediaFile

    m = MediaFile(str(path))
    return tuple(getattr(m, f) for f in gains.FIELDS)


@needs_tools
def test_a_file_gets_what_it_lacks_and_keeps_what_it_has(tmp_path):
    from mediafile import MediaFile

    lib = tmp_path / "library"
    fixtures._tracks(lib / "A" / "Album", "flac", fixtures.FLAC)
    one, two, three = sorted((lib / "A" / "Album").glob("*.flac"))
    m = MediaFile(str(two))
    m.rg_track_gain = -1.5
    m.save()
    os.link(three, tmp_path / "seeding.flac")
    db = tmp_path / "library.db"
    c = sqlite3.connect(db)
    c.execute(f"CREATE TABLE items (id INTEGER, path BLOB, {', '.join(f'{f} REAL' for f in gains.FIELDS)})")
    for n, p in enumerate((one, two, three)):
        c.execute("INSERT INTO items VALUES (?, ?, 4.5, 0.6, 4.2, 0.9)", (n, os.fsencode(os.path.relpath(p, lib))))
    c.commit()
    beets = SimpleNamespace(library_db=str(db), library_dir=str(lib))
    before = [audio_hash(str(p)) for p in (one, two, three)]
    log = []
    stray = lib / "A" / "Album" / "gone.flac"
    n, refused = gains.save(beets, [str(p) for p in (one, two, three, stray)], log.append)
    assert n == 2 and [e["path"] for e in log] == [str(one), str(two)]
    assert refused[0] == "03 Three.flac: hard-linked" and refused[1].startswith("gone.flac: ")
    assert rg(one) == (4.5, 0.6, 4.2, 0.9) and rg(two) == (-1.5, 0.6, 4.2, 0.9) and rg(three) == (None,) * 4
    assert [audio_hash(str(p)) for p in (one, two, three)] == before
    assert gains.save(beets, [str(one), str(two)])[0] == 0  # nothing lacks: nothing written


@needs_tools
def test_an_import_from_typed_details_is_levelled(tmp_path):
    w = Worker(settings_for(tmp_path), name="w")
    folder = tmp_path / "inbox" / "A" / "Album"
    fixtures._tracks(folder, "flac", fixtures.FLAC)
    lf.manifest(list(lf.walk([str(folder)])), str(tmp_path / "work" / "A" / "beets" / "manifest.tsv"))
    aid = card(w.conn, folder, "manual", manual())
    picks.queue(w.conn, plugins=[*OFFLINE, "replaygain"], sets={"wave": "test"})
    assert w.run_once() == "done"
    r = results(w.conn, aid)[-1]
    assert (r["status"], r["files"]) == ("imported", 3), json.dumps(r)
    files = sorted((tmp_path / "library").rglob("*.flac"))
    assert len(files) == 3 and all(None not in rg(f) for f in files)
    assert len({rg(f)[2] for f in files}) == 1  # one album, one album gain
