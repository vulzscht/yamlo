"""The Workflow page: every step in its place, every link to a page there is."""

import re
from html.parser import HTMLParser

from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo.web import create_app
from yamlo.workflow_web import SCHEME

LATER = {"/skipped"}  # a page that comes with the steps that need it


class Links(HTMLParser):
    """The links of a page; one inside another is an error."""

    def __init__(self):
        super().__init__()
        self.open, self.found = False, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            assert not self.open, "a link inside a link"
            self.open = True
            self.found.append(dict(attrs)["href"])

    def handle_endtag(self, tag):
        if tag == "a":
            self.open = False


def test_the_scheme_is_drawn_in_order_and_its_links_work(tmp_path):
    app = TestClient(create_app(settings_for(tmp_path)))
    r = app.get("/workflow")
    assert r.status_code == 200
    main = r.text[r.text.index("<main>") : r.text.index("</main>")]
    lane = [str(n) for n in range(8, 12)]
    assert re.findall(r'<span class="n">(\w+)</span>', main) == [
        "1", "2", "3", "4", "4a", "4b", "5", "6", "7", *lane, *lane, "12", "13", "14", "15", "16"]  # fmt: skip
    assert main.index("One file per track") < main.index("One file per disc")
    links = Links()
    links.feed(main)
    pages = set(links.found) - LATER
    assert {"/downloads", "/queue", "/review", "/library", "/covers", "/deletes", "/navidrome"} <= pages
    assert {p: app.get(p).status_code for p in pages} == dict.fromkeys(pages, 200)
    # nothing from elsewhere: no script, picture or style sheet of another host
    assert not re.search(r"(src|href)=[\"']?(https?:)?//", r.text)


def test_each_box_is_a_title_and_one_sentence():
    parts = [p.get("boxes") or [b for c in p["columns"] for b in c["boxes"]] for p in SCHEME]
    for b in (b for boxes in parts for b in boxes):
        assert b["title"] and b["text"].endswith(".") and ". " not in b["text"] and "<" not in b["text"], b["n"]
