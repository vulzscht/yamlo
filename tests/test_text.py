import pytest

from yamlo.text import decode_text, ext_of, junk_name, mojibake, split_areas


def to_latin(text: str, enc: str) -> str:
    """How a reader that assumed Latin-1 shows `text` stored in `enc`."""
    return text.encode(enc).decode("latin-1")


@pytest.mark.parametrize(
    "shown, kind",
    [
        (to_latin("Клара Румянова", "cp1251"), "cp1251"),
        (to_latin("Кино", "utf-8"), "utf8"),
        ("???? ?????", "lost"),
        ("Björk", ""),
        ("Mötley Crüe", ""),
        ("Кино", ""),
        ("", ""),
    ],
)
def test_mojibake(shown, kind):
    assert mojibake(shown) == kind


def test_decode_text():
    assert decode_text(b"TITLE") == ("TITLE", "ascii")
    assert decode_text(b"\xef\xbb\xbfTITLE") == ("TITLE", "utf-8-bom")
    assert decode_text("Кино".encode("utf-16")) == ("Кино", "utf-16")
    assert decode_text("Кино".encode()) == ("Кино", "utf-8")
    assert decode_text("Кино".encode("cp1251")) == ("Кино", "cp1251")


def test_split_areas_keeps_comma_space_in_names():
    assert split_areas("a,Emerson, Lake & Palmer,b") == ["a", "Emerson, Lake & Palmer", "b"]


def test_names():
    assert ext_of("x.FLAC") == "flac" and ext_of("noext") == ""
    assert junk_name("._01.mp3") and junk_name("x@syno_stream") and junk_name(".DS_Store")
    assert not junk_name("01.mp3")
