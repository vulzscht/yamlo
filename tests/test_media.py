"""Discs onto media, the scramble check and the file counts (rules 10 and 14)."""

import pytest

from yamlo.media import (
    Counts,
    Folder,
    count_check,
    disc_fits,
    disc_folders,
    disc_number,
    map_discs,
    map_groups,
    map_sequence,
    scramble_check,
)


def medium(position, lengths, fmt="CD"):
    """A MusicBrainz-shaped medium; a length of None is one the release lacks."""
    return {
        "position": position,
        "format": fmt,
        "tracks": [{"length": None if s is None else s * 1000} for s in lengths],
    }


class Rip:
    """Files named by their length: 'a/01@245.0' lasts 245 s."""

    @staticmethod
    def files(prefix, lengths):
        return [f"{prefix}/{n:02d}@{s}" for n, s in enumerate(lengths, 1)]

    @staticmethod
    def length(f):
        return float(f.rsplit("@", 1)[1])


L = Rip.length

# --- disc_fits -----------------------------------------------------------------


def test_tolerance_is_5_s_or_1_percent():
    assert disc_fits([100.0], medium(1, [104.9])) is not None
    assert disc_fits([100.0], medium(1, [105.1])) is None
    # a 50-minute piece: 1 % is 30 s
    assert disc_fits([3000.0], medium(1, [3029.0])) is not None
    assert disc_fits([3000.0], medium(1, [3031.0])) is None


def test_count_must_match():
    assert disc_fits([100.0, 200.0], medium(1, [100.0])) is None


def test_missing_lengths_are_neutral():
    assert disc_fits([100.0, 999.0], medium(1, [100.0, None])) == 0.0
    # no lengths at all: fits on the count alone, behind any measured fit
    assert disc_fits([1.0, 2.0], medium(1, [None, None])) == 10.0**6


def test_the_last_track_may_carry_the_discs_closing_silence():
    assert disc_fits([100.0, 106.4], medium(1, [100.0, 100.0])) is not None
    assert disc_fits([100.0, 111.0], medium(1, [100.0, 100.0])) is None
    assert disc_fits([106.4, 100.0], medium(1, [100.0, 100.0])) is None


def test_disc_number():
    assert disc_number("CD 2") == 2
    assert disc_number("Disc 3 of 5") == 3
    assert disc_number("Peace Sells (CD4 - Hi-Res)") == 4
    assert disc_number("диск 1") == 1
    assert disc_number("02 - Live") == 2
    assert disc_number("Bonus") is None


# --- map_groups / map_discs: a box --------------------------------------------

BOX_CD1 = [245.0, 300.0, 180.0]
BOX_CD2 = [410.0, 222.0]
BOX = [
    medium(1, BOX_CD1),
    medium(2, BOX_CD2),
    # the vinyl repeats CD1's songs at near-equal lengths
    medium(3, [246.0, 301.0, 181.0], fmt='12" Vinyl'),
    # the live disc repeats CD2's songs, within the tolerance too
    medium(4, [412.0, 224.0], fmt="CD"),
]


def test_box_discs_land_on_their_own_media():
    cd1 = Folder("box/CD1", Rip.files("box/CD1", BOX_CD1))
    cd2 = Folder("box/CD2", Rip.files("box/CD2", BOX_CD2))
    out = map_discs([cd1, cd2], BOX, L)
    # CD1 beats the vinyl (CD over vinyl), CD2 beats the live CD (disc number)
    assert out == {"box/CD1": (1, cd1.files), "box/CD2": (2, cd2.files)}


def test_ties_go_to_the_disc_number_then_cd_over_vinyl():
    # no disc number in "Side A"; the vinyl matches exactly and the CD is
    # 2 s off a track: the CD still wins, on its format alone
    media = [medium(1, [247.0, 300.0, 180.0]), medium(2, BOX_CD1, fmt='12" Vinyl')]
    a = Folder("x/Side A", Rip.files("x/Side A", BOX_CD1))
    assert map_discs([a], media, L) == {"x/Side A": (1, a.files)}
    # "Disc 3" names the vinyl's position: the number wins over the format
    d3 = Folder("x/Disc 3", Rip.files("x/Disc 3", BOX_CD1))
    assert map_discs([d3], BOX, L) == {"x/Disc 3": (3, d3.files)}


def test_a_fit_that_is_not_unique_is_refused():
    # two folders that both fit only medium 1 (no vinyl, no live disc here)
    media = [medium(1, BOX_CD1), medium(2, BOX_CD2)]
    a = Folder("x/A", Rip.files("x/A", BOX_CD1))
    b = Folder("x/B", Rip.files("x/B", BOX_CD1))
    out = map_discs([a, b], media, L)
    assert isinstance(out, str) and "taken by another disc" in out


def test_no_medium_fits():
    a = Folder("x/A", Rip.files("x/A", [10.0, 20.0, 30.0, 40.0]))
    out = map_groups([("x/A", "A", [a.files])], BOX, L)
    assert isinstance(out, str) and "no medium" in out


def test_a_folder_that_fits_no_medium_splits_into_its_leaf_folders():
    # a box of boxes: "Box 1" holds CD 01 and CD 02, two levels down
    cd01 = Folder("u/Box 1/CD1/CD 01", Rip.files("u/Box 1/CD1/CD 01", BOX_CD1))
    cd02 = Folder("u/Box 1/CD1/CD 02", Rip.files("u/Box 1/CD1/CD 02", BOX_CD2))
    box1 = Folder("u/Box 1", subs=[Folder("u/Box 1/CD1", subs=[cd01, cd02])])
    other = Folder("u/Box 2", Rip.files("u/Box 2", [500.0]))
    media = [medium(1, BOX_CD1), medium(2, BOX_CD2), medium(3, [500.0])]
    out = map_discs([box1, other], media, L)
    assert out == {cd01.path: (1, cd01.files), cd02.path: (2, cd02.files), other.path: (3, other.files)}


def test_a_folder_that_fits_stays_whole_in_either_order():
    # one DVD ripped as two subfolders, the second part first by name
    part_b = Folder("m/CD 5/A live", Rip.files("m/CD 5/A live", [60.0, 70.0]))
    part_a = Folder("m/CD 5/B album", Rip.files("m/CD 5/B album", [10.0, 20.0, 30.0]))
    dvd = Folder("m/CD 5", subs=[part_b, part_a])
    media = [medium(5, [10.0, 20.0, 30.0, 60.0, 70.0], fmt="DVD-Video")]
    out = map_discs([dvd], media, L)
    assert out == {"m/CD 5": (5, part_a.files + part_b.files)}


# --- map_sequence: one folder, several media ---------------------------------


def test_one_folder_onto_media_in_order_skipping_what_the_rip_lacks():
    files = Rip.files("live", BOX_CD1 + BOX_CD2)
    media = [medium(1, BOX_CD1), medium(2, [999.0], fmt="DVD-Video"), medium(3, BOX_CD2)]
    assert map_sequence(files, media, L) == [(1, files[:3]), (3, files[3:])]


def test_one_folder_that_fits_no_run():
    files = Rip.files("live", [1.0, 2.0])
    assert isinstance(map_sequence(files, BOX, L), str)


def test_disc_folders():
    a = Folder("r/CD1", ["r/CD1/01@1"])
    b = Folder("r/CD2", ["r/CD2/01@1"])
    scans = Folder("r/Scans")
    assert disc_folders(Folder("r", subs=[a, b, scans])) == [a, b]
    # audio loose beside the subfolders: not a disc layout
    assert disc_folders(Folder("r", ["r/x@1"], subs=[a, b])) == []
    assert disc_folders(Folder("r", subs=[a])) == []


# --- scramble_check -----------------------------------------------------------


def test_per_disc_numbering_passes():
    assert scramble_check([(1, 1), (1, 2), (1, 3), (2, 1), (2, 2)]) == []


def test_numbering_on_across_discs_passes():
    # beets numbers disc 2 as 13..24
    items = [(1, n) for n in range(1, 13)] + [(2, n) for n in range(13, 25)]
    assert scramble_check(items) == []


def test_a_hole_fails():
    assert scramble_check([(1, 1), (1, 2), (1, 4)]) == ["disc 1: holes at positions 3"]


def test_a_hole_on_a_running_disc_fails():
    items = [(1, n) for n in range(1, 6)] + [(2, 6), (2, 8)]
    assert scramble_check(items) == ["disc 2: holes at positions 2"]


def test_a_skipped_disc_fails():
    assert scramble_check([(1, 1), (3, 1)]) == ["disc 2 is missing"]


def test_repeats_fail():
    assert scramble_check([(1, 1), (1, 1), (1, 2)])[0].startswith("disc 1: track numbers repeat")


def test_tracks_the_rip_lacks_are_not_holes():
    # 9 of 10: track 3 missing, as the mapping found it
    items = [(1, n) for n in (1, 2, 4, 5, 6, 7, 8, 9, 10)]
    assert scramble_check(items) == ["disc 1: holes at positions 3"]
    assert scramble_check(items, missing=[(1, 3)]) == []


# --- count_check (rule 14) ----------------------------------------------------


def ok_counts(**over):
    base = dict(before={"f": 10}, moved={"f": 10}, left={"f": 0}, album_before=0, album_after=10)
    base.update(over)
    return Counts(**base)


def test_counts_kept():
    assert count_check(ok_counts()) == []


def test_a_file_left_behind_fails():
    p = count_check(ok_counts(moved={"f": 9}, left={"f": 1}, album_after=9))
    assert "folder f: 10 files before, 9 moved out" in p
    assert "folder f: 1 files left behind" in p
    assert any(x.startswith("album:") for x in p)


def test_a_file_from_elsewhere_fails():
    # the album grew by more than the folder gave it
    assert count_check(ok_counts(album_before=5, album_after=16)) == ["album: 10 files imported, the album grew by 11"]


def test_adding_to_an_existing_album_grows_it_by_exactly_the_files():
    assert count_check(ok_counts(album_before=13, album_after=23)) == []


def test_a_discs_file_on_another_medium_fails():
    c = Counts(
        before={"CD1": 3, "CD6": 2},
        moved={"CD1": 3, "CD6": 2},
        left={},
        album_before=0,
        album_after=5,
        expected={"CD1": 1, "CD6": 6},
        landed={"CD1": {1: 1, 6: 2}, "CD6": {6: 2}},
    )
    assert count_check(c) == ["disc CD1: 3 files for medium 1, landed medium 1: 1, medium 6: 2"]


def test_a_release_with_missing_tracks_passes():
    # the release has 10 tracks, the rip 9: files are counted, not tracks
    assert count_check(ok_counts(before={"f": 9}, moved={"f": 9}, album_after=9)) == []


@pytest.mark.parametrize("bad", [{"left": {"f": 2}}, {"moved": {"f": 11}}])
def test_any_folder_mismatch_is_reported(bad):
    assert count_check(ok_counts(**bad))
