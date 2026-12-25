"""The cover requests that are asked again: against a real server on
localhost, through beets' own fetchart."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

requests = pytest.importorskip("requests")
fetchart = pytest.importorskip("beetsplug.fetchart")

from yamlo.beets import PLUGINS, base_config  # noqa: E402
from yamlo.beetsplug import coverretry  # noqa: E402

JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"x" * 5000


@pytest.fixture
def archive(monkeypatch):
    """A cover archive that answers each path from a script: a status, "drop"
    (half an image, then the line goes), or a body."""
    script, asked = {}, []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            todo = script.get(self.path, [])
            step = todo.pop(0) if len(todo) > 1 else (todo[0] if todo else 404)
            body = b"" if isinstance(step, int) else JPG if step == "drop" else step
            self.send_response(step if isinstance(step, int) else 200)
            self.send_header("Content-Type", "image/jpeg" if body[:2] == JPG[:2] else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[: len(body) // 2] if step == "drop" else body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)

    waits = []

    class Source(fetchart.CoverArtArchive):
        URL = url + "/release/{mbid}"
        GROUP_URL = url + "/group/{mbid}"

        def __init__(self):
            self._log = Log()
            self.match_by = ["release", "releasegroup"]

    coverretry.install(Source)
    Source.retry.sleep = waits.append
    yield SimpleNamespace(source=Source(), script=script, asked=asked, waits=waits, url=url)
    srv.shutdown()
    srv.server_close()


class Log:
    def __init__(self):
        self.lines = []

    def debug(self, *a):
        pass

    def warning(self, msg, *a):
        self.lines.append(msg.format(*a))


def cover(a) -> bytes | None:
    """What fetchart downloads for the release r1."""
    plugin = SimpleNamespace(maxwidth=0)
    for c in a.source.get(SimpleNamespace(mb_albumid="r1", mb_releasegroupid="g1"), plugin, None):
        a.source.fetch_image(c, plugin)
        if c.path:
            with open(c.path, "rb") as fh:
                return fh.read()
    return None


def images(a) -> bytes:
    return json.dumps({"images": [{"types": ["Front"], "image": a.url + "/front.jpg"}]}).encode()


def test_a_failing_archive_is_asked_again(archive):
    archive.script.update({"/release/r1": [503, 503, images(archive)], "/front.jpg": ["drop", 502, JPG]})
    assert cover(archive) == JPG
    assert archive.asked == ["/release/r1"] * 3 + ["/front.jpg"] * 3
    assert archive.waits == [2, 5, 2, 5]
    assert (
        archive.source._log.lines[0] == "Cover Art Archive: HTTP 503, try 1 of 4"
        and len(archive.source._log.lines) == 4
    )


def test_no_cover_is_an_answer(archive):
    assert cover(archive) is None  # 404 for the release and for its group
    assert archive.asked == ["/release/r1", "/group/g1"] and archive.waits == []


def test_an_archive_that_is_down_gets_one_try_until_it_answers(archive):
    archive.script.update({"/release/r1": [503], "/group/g1": [503]})
    assert cover(archive) is None and len(archive.asked) == 8  # four tries each, then fetchart moves on
    archive.asked.clear()
    assert cover(archive) is None
    assert archive.asked == ["/release/r1"] * 4 + ["/group/g1"]  # the third in a row, then one try
    archive.asked.clear()
    archive.script["/release/r1"] = [images(archive)]
    archive.script["/front.jpg"] = [503, JPG]
    assert cover(archive) == JPG  # answered: the tries are back


def test_a_connection_error_goes_on_to_the_caller(archive):
    def refuse(source, *a, **kw):
        assert kw["timeout"] == coverretry.TIMEOUT
        raise requests.ConnectionError("refused")

    waits = []
    with pytest.raises(requests.ConnectionError):
        coverretry.Retry(refuse, waits.append)(archive.source, "http://x")
    assert waits == list(coverretry.WAITS)


def test_the_plugin_is_on_and_installs_once():
    assert "coverretry" in PLUGINS and "coverretry" in base_config("/lib", "/lib.db")["plugins"]

    class Source(fetchart.CoverArtArchive):
        pass

    coverretry.install(Source)
    first = Source.request
    coverretry.install(Source)
    assert Source.request is first
