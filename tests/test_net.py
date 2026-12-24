"""Retries, backoff and rate limits against a local fake server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from yamlo import net


class Fake:
    def __init__(self):
        self.answers: list[int] = []
        self.seen: list[dict] = []
        self.retry_after: str | None = None

    def handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.seen.append(dict(self.headers))
                code = fake.answers.pop(0) if fake.answers else 200
                body = json.dumps({"ok": True, "path": self.path}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                if code == 503 and fake.retry_after is not None:
                    self.send_header("Retry-After", fake.retry_after)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        return H


@pytest.fixture
def server():
    fake = Fake()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    fake.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield fake
    srv.shutdown()


@pytest.fixture
def client():
    slept = []
    c = net.Client(user_agent="yamlo-test/0", backoff=1.0, sleep=slept.append)
    c.slept = slept
    return c


def test_retries_503_then_succeeds(server, client):
    server.answers = [503, 503]
    assert client.get_json(server.url + "/x")["ok"] is True
    assert client.requests == 3
    assert client.slept == [1.0, 2.0]  # backoff grows


def test_a_busy_server_is_asked_longer(server, client):
    client.busy_attempts, server.retry_after = 12, "1"
    server.answers = [503] * 11
    assert client.get_json(server.url + "/x")["ok"] is True
    assert client.requests == 12
    assert client.slept == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10]


def test_a_server_that_stays_busy_does_not_cost_the_full_wait_every_time(server, client):
    client.busy_attempts, server.retry_after = 6, "1"
    server.answers = [503] * 6 + [503] * 4
    for tries in (6, 10):
        with pytest.raises(net.NetError):
            client.get_json(server.url + "/x")
        assert client.requests == tries
    client.get_json(server.url + "/x")  # it answers again, and is waited for again
    server.answers = [503] * 5
    assert client.get_json(server.url + "/y")["ok"] is True


def test_only_a_server_that_says_when_is_asked_longer(server, client):
    client.busy_attempts = 12
    server.answers = [503] * 4
    with pytest.raises(net.NetError):
        client.get_json(server.url + "/x")
    assert client.requests == 4


def test_a_retry_after_longer_than_the_wait_is_kept(server, client):
    client.busy_attempts, server.retry_after = 5, "30"
    server.answers = [503]
    client.get_json(server.url + "/x")
    assert client.slept == [30]


def test_404_is_nothing(server, client):
    server.answers = [404]
    assert client.get_json(server.url + "/missing") == {}


def test_gives_up_naming_only_the_status(server, client):
    server.answers = [503] * 4
    with pytest.raises(net.NetError) as e:
        client.get_json(server.url + "/r", headers={"Authorization": "Discogs token=SECRETVALUE"})
    assert "HTTP 503" in str(e.value) and "SECRETVALUE" not in str(e.value)
    assert client.requests == 4


def test_a_4xx_other_than_404_and_429_is_not_retried(server, client):
    server.answers = [401]
    with pytest.raises(net.NetError):
        client.get_json(server.url + "/r")
    assert client.requests == 1


def test_connection_errors_are_retried_and_named_by_type(client):
    with pytest.raises(net.NetError) as e:
        client.get_json("http://127.0.0.1:9/nothing-listens")
    assert "ConnectionError" in str(e.value) and client.requests == 4


def test_user_agent_is_sent(server, client):
    client.get_json(server.url + "/ua")
    assert server.seen[-1]["User-Agent"] == "yamlo-test/0"


def test_rate_limit_spaces_requests_to_one_host(server):
    waits = []
    c = net.Client(user_agent="t", intervals={"127.0.0.1": 1.0}, sleep=waits.append)
    c.get_json(server.url + "/a")
    c.get_json(server.url + "/b")
    assert waits and 0.5 < waits[-1] <= 1.0
