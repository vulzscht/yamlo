"""The Workflow page: how a download becomes an album of the library, drawn as
boxes in the order things happen.

  GET  /workflow

The drawing is the text below and plain HTML and CSS, nothing is read for it.
A box is a link to the page where its step is done or seen, where there is
one, so nothing inside a box may be a link."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def box(n: str, title: str, text: str, page: str = "") -> dict:
    return {"n": n, "title": title, "text": text, "page": page}


# Each part is a way of drawing its boxes: one under the other, or side by
# side, each column with a heading and its own boxes.
SCHEME = [
    {"boxes": [
        box("1", "Pick", "Every downloads folder stands under its artist and says whether it was compared; one button"
            " compares them all.", "/downloads"),
        box("2", "Bring in", "The releases you tick are hard-linked into the artist's folder, and the old copies they"
            " replace are set aside.", "/downloads"),
        box("3", "Start", "One artist runs at a time, and only with enough free space on the disk.", "/queue"),
        box("4", "Spare copies", "ALAC, MP3 and other lossy files beside a sound FLAC of the same track are not"
            " needed; where a file came from says what happens to it.", "/downloads"),
    ]},
    {"columns": [
        {"title": "From a torrent, or not sure", "boxes": [
            box("4a", "Mark as skipped", "The file stays as it is and is left out of every import and scan until you"
                " unmark it.", "/skipped")]},
        {"title": "From anywhere else", "boxes": [
            box("4b", "Remove", "The file goes during the import, and is listed with the FLAC that replaces it.",
                "/skipped")]},
    ]},
    {"boxes": [
        box("5", "Damage check", "Every file is decoded in full, and a damaged one stops the run.", "/queue"),
        box("6", "Fake lossless", "A lossless file whose spectrum ends in a sharp cut-off sends its release to Review"
            " with a picture of it; nothing is deleted for that.", "/review"),
        box("7", "Sort each release", "Each release goes one of two ways: one file per track, or one file per disc with"
            " a cue sheet."),
    ]},
    {"columns": [
        {"title": "One file per track", "boxes": [
            box("8", "Prepare", "Garbled text in the tags is fixed, and formats the library does not keep are"
                " converted."),
            box("9", "Own copy", "A linked file gets a copy of its own, so the download never changes, and a"
                " fingerprint of its audio is kept."),
            box("10", "Find the release", "The tagger looks for the release; the rip logs, cue sheets, track lengths"
                " and scans help where it is not sure."),
            box("11", "Tag and move", "The files are tagged and move into the library.", "/library"),
        ]},
        {"title": "One file per disc", "boxes": [
            box("8", "Prepare", "The best cue sheet is chosen, its text is fixed, and discs and record sides are put in"
                " order."),
            box("9", "Stay a link", "The disc is never cut or written to: it stays a link, and a fingerprint of its"
                " audio is kept."),
            box("10", "Find the release", "The rip log, cue sheet, track lengths and scans name the release, without"
                " the tagger."),
            box("11", "Link into the library", "The whole disc is linked into the library with one new cue sheet, a"
                " cover and yamlo's own track list.", "/library"),
        ]},
    ]},
    {"boxes": [
        box("12", "Check", "The audio is the same, nothing is lost, and each track starts where the cue sheet says.",
            "/audit"),
        box("13", "Extras", "Scans, rip logs and the original cue sheets go with the album, and .torrent files into"
            " their store."),
        box("14", "Review", "With no sure match, a possible fake or a disc that cannot play whole, you decide; then"
            " steps 11 to 13 run.", "/review"),
        box("15", "Tidy", "Empty folders go, and so do leftover files in the artist's folder that your downloads"
            " still have.", "/queue"),
        box("16", "Navidrome", "The music server scans the library and the album is there to play.", "/navidrome"),
    ]},
]  # fmt: skip

# What can be done with an album once it is in: the page, and what it does.
AFTER = [
    ("/library", "Library", "see an album, or match it to another release"),
    ("/covers", "Covers", "fix or replace a cover"),
    ("/doubles", "Doubles", "keep one of two copies of a release"),
    ("/audit", "Audit", "where every file is now, and what disagrees"),
    ("/deletes", "Deletes", "what is planned to go; you run the deletes"),
]


def register(app: FastAPI, settings, status, who) -> None:
    @app.get("/workflow", response_class=HTMLResponse, include_in_schema=False)
    def workflow_page(request: Request):
        return TEMPLATES.TemplateResponse(request, "workflow.html", {"scheme": SCHEME, "after": AFTER})
