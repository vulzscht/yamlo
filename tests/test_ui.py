"""What every page shares: the menu, and its main actions in a toolbar above
the text, one of them marked as the main one."""

import re

import pytest
from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo.web import create_app

ME = {"x-authentik-username": "alice"}
PAGES = {
    "/": None,
    "/workflow": None,
    "/skipped": None,
    "/queue": "scan the root for new folders",
    "/review": "look for albums without a card",
    "/review?artist=Band": "import the picked ones (0)",
    "/releases": None,
    "/downloads": None,
    "/cleanup": None,
    "/audit": "Audit all",
    "/covers": "scan the library",
    "/covers/bulk": "apply the ticked (0)",
    "/doubles": "plan the doubles again",
    "/deletes": None,
    "/library": "search",
    "/navidrome": None,
    "/play": None,
    "/settings/tokens": "make a token",
}


@pytest.mark.parametrize(("path", "main"), PAGES.items())
def test_each_page_has_the_menu_and_its_main_action_on_top(tmp_path, path, main):
    r = TestClient(create_app(settings_for(tmp_path))).get(path, headers=ME)
    assert r.status_code == 200
    # said when a request ends at the sign-in page; it must be in place before the page's own script
    assert r.text.count("Your sign-in ran out.") == 1
    assert r.text.index("window.fetch = ") < r.text.index("<main>")
    menu = re.search(r'<nav class="menu".*?</nav>', r.text, re.S).group(0)
    assert menu.count("<a ") == 16
    here = re.findall(r'<a href="([^"]+)" aria-current="page"', menu)
    assert here == ([] if path.startswith("/settings") else ["/" + path[1:].split("?")[0].split("/")[0]])
    body = r.text[r.text.index("<main>") :].split("<script>\n  const")[0]
    buttons = re.findall(r'<button[^>]*class="main"[^>]*>(.*?)</button>', body, re.S)
    assert [re.sub(r"<[^>]+>", "", b).strip() for b in buttons] == ([main] if main else [])
    if main and path != "/settings/tokens":
        assert body.index('class="tools') < body.index('class="main"') < body.index('<details class="how"')
