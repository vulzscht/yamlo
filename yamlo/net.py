"""Every call to an outside service goes through one client: a rate limit
per host, and retries with backoff on connection errors and 5xx answers,
so that a flaky proxy costs time, not a failed step.

Errors name the HTTP status or the exception type, never the request: a
request may carry a token.
"""

import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

MUSICBRAINZ = "https://musicbrainz.org/ws/2"
DISCOGS = "https://api.discogs.com"
# MusicBrainz allows about one request a second, Discogs 60 a minute
DEFAULT_INTERVALS = {"musicbrainz.org": 1.1, "api.discogs.com": 1.05}


class NetError(Exception):
    """No answer after every attempt. The message names only the status or
    the exception type."""


@dataclass
class Client:
    user_agent: str
    intervals: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_INTERVALS))
    attempts: int = 4
    backoff: float = 5.0
    timeout: float = 60.0
    sleep: object = time.sleep  # replaceable in tests

    def __post_init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.user_agent
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self.requests = 0

    def _wait_turn(self, host: str) -> None:
        interval = self.intervals.get(host, 0.0)
        with self._lock:
            start = max(time.monotonic(), self._last.get(host, 0.0) + interval)
            self._last[host] = start
        delay = start - time.monotonic()
        if delay > 0:
            self.sleep(delay)

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None) -> dict:
        """The JSON body; {} for a 404 (nothing there). Raises NetError when
        every attempt failed: a connection error, a timeout, 429 or 5xx."""
        host = urlsplit(url).hostname or ""
        last = "no attempt"
        for attempt in range(self.attempts):
            self._wait_turn(host)
            self.requests += 1
            try:
                r = self.session.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                last = type(e).__name__
            else:
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 404:
                    return {}
                last = f"HTTP {r.status_code}"
                if r.status_code != 429 and r.status_code < 500:
                    raise NetError(f"{host}: {last}")
            if attempt + 1 < self.attempts:
                self.sleep(self.backoff * (attempt + 1))
        raise NetError(f"{host}: {last} after {self.attempts} attempts")


def musicbrainz(client: Client, path: str, **params) -> dict:
    """A MusicBrainz web service call: `musicbrainz(c, "discid/<id>", toc=...)`."""
    params["fmt"] = "json"
    return client.get_json(f"{MUSICBRAINZ}/{path}", params=params)


def discogs_release(client: Client, release_id: str, token: str | None) -> dict:
    """A Discogs release. Discogs refuses requests without a token (401)."""
    headers = {"Authorization": f"Discogs token={token}"} if token else None
    return client.get_json(f"{DISCOGS}/releases/{release_id}", headers=headers)
