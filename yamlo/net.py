"""Every call to an outside service goes through one client: a rate limit
per host, and retries with backoff on connection errors and 5xx answers,
so that a flaky proxy costs time, not a failed step.

A server under load refuses most requests with a 503 (or a 429) and a
Retry-After: the next try may well pass. A client with `busy_attempts` asks
such a server that many times. Once it gave up on a host, the host is asked
the ordinary number of times until it answers again, so that a server that is
really down does not cost the full wait for every question.

Errors name the HTTP status or the exception type, never the request: a
request may carry a token.

With a `cache_dir`, every answer (a 404 too) is kept on disk under the sha1
of its URL with the query, so a second run asks nothing it asked before.
Headers are never part of the key or the file: the Discogs token stays out
of the cache. The cache does not expire; remove files to ask again.
"""

import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import requests

MUSICBRAINZ = "https://musicbrainz.org/ws/2"
DISCOGS = "https://api.discogs.com"
DISCOGS_HOST = "api.discogs.com"
COVERARTARCHIVE = "https://coverartarchive.org"
# MusicBrainz allows about one request a second, Discogs 60 a minute; the
# Cover Art Archive sets no limit, and is asked gently all the same
DEFAULT_INTERVALS = {"musicbrainz.org": 1.1, DISCOGS_HOST: 1.05, "coverartarchive.org": 0.5}


# between tries of a server that is busy: its Retry-After times the try, up to this
BUSY_WAIT = 10.0
RETRY_AFTER_MAX = 60.0


class NetError(Exception):
    """No answer after every attempt. The message names only the status or
    the exception type; `status` is the HTTP status when there was one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class Client:
    user_agent: str
    intervals: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_INTERVALS))
    attempts: int = 4
    backoff: float = 5.0
    timeout: float = 60.0
    sleep: object = time.sleep  # replaceable in tests
    # tries when the server says it is busy (None: as `attempts`)
    busy_attempts: int | None = None
    # answers kept on disk by URL (None: no cache)
    cache_dir: str | Path | None = None
    # sent as "Authorization: Discogs token=..." to api.discogs.com only
    discogs_token: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.user_agent
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._gave_up: set[str] = set()  # busy hosts that never answered
        self.requests = 0
        self.cached = 0

    def cache_path(self, url: str, params: dict | None = None) -> Path | None:
        """Where the answer to this URL and query is kept (None without a cache)."""
        if self.cache_dir is None:
            return None
        full = requests.Request("GET", url, params=params).prepare().url or url
        h = hashlib.sha1(full.encode()).hexdigest()
        return Path(self.cache_dir) / h[:2] / f"{h}.json"

    def _store(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def _wait_turn(self, host: str) -> None:
        interval = self.intervals.get(host, 0.0)
        with self._lock:
            start = max(time.monotonic(), self._last.get(host, 0.0) + interval)
            self._last[host] = start
        delay = start - time.monotonic()
        if delay > 0:
            self.sleep(delay)

    def _tries(self, host: str, response, attempt: int) -> tuple[int, float]:
        """(how many tries this question gets, the wait before the next one),
        after a try that failed; `response` is None for a connection error."""
        after = None
        if response is not None and response.status_code in (429, 503):
            after = response.headers.get("Retry-After", "")
        if not self.busy_attempts or not after or not after.isdigit() or host in self._gave_up:
            return self.attempts, self.backoff * attempt
        seconds = min(max(float(after), 1.0), RETRY_AFTER_MAX)
        return max(self.attempts, self.busy_attempts), max(seconds, min(seconds * attempt, BUSY_WAIT))

    def _fetch(self, url: str, params: dict | None = None, headers: dict | None = None, method: str = "GET",
               follow: bool = True):  # fmt: skip
        """The response of a 200 (of a HEAD: also a redirect, not followed);
        None for a 404 (nothing there). Raises NetError when every attempt
        failed: a connection error, a timeout, 429 or 5xx; at once for any
        other 4xx (a 401 from Discogs without a valid token). Not cached."""
        host = urlsplit(url).hostname or ""
        if host == DISCOGS_HOST and self.discogs_token and not (headers or {}).get("Authorization"):
            headers = {**(headers or {}), "Authorization": f"Discogs token={self.discogs_token}"}
        last, status = "no attempt", None
        attempt = 0
        while True:
            attempt += 1
            r = None
            self._wait_turn(host)
            self.requests += 1
            send = self.session.head if method == "HEAD" else self.session.get
            try:
                kw = {"allow_redirects": False} if method != "HEAD" and not follow else {}
                r = send(url, params=params, headers=headers, timeout=self.timeout, **kw)
            except requests.RequestException as e:
                last = type(e).__name__
            else:
                if r.status_code == 200 or (method == "HEAD" and r.status_code in (301, 302, 303, 307, 308)):
                    self._gave_up.discard(host)
                    return r
                if r.status_code == 404:
                    self._gave_up.discard(host)
                    return None
                last, status = f"HTTP {r.status_code}", r.status_code
                if r.status_code != 429 and r.status_code < 500:
                    raise NetError(f"{host}: {last}", status)
            tries, wait = self._tries(host, r, attempt)
            if attempt >= tries:
                if tries > self.attempts:
                    self._gave_up.add(host)
                raise NetError(f"{host}: {last} after {attempt} attempts", status)
            self.sleep(wait)

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None) -> dict:
        """The JSON body; {} for a 404 (nothing there), from the cache when
        there is one. Raises NetError as `_fetch`."""
        cached = self.cache_path(url, params)
        if cached is not None and cached.exists():
            try:
                with open(cached, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                data = None  # a damaged file is asked again
            if data is not None:
                self.cached += 1
                return {} if isinstance(data, dict) and data.get("_status") == 404 else data
        r = self._fetch(url, params, headers)
        data = {} if r is None else r.json()
        if cached is not None:
            self._store(cached, data if r is not None else {"_status": 404})
        return data

    def get(self, url: str, params: dict | None = None, headers: dict | None = None):
        """The response of a 200, headers and all; None for a 404; never
        cached. Raises NetError as `_fetch`."""
        return self._fetch(url, params, headers)

    def get_text(self, url: str, params: dict | None = None, headers: dict | None = None) -> str:
        """The body as text (an HTML page); "" for a 404; never cached. Raises
        NetError as `_fetch`."""
        r = self._fetch(url, params, headers)
        return "" if r is None else r.text

    def exists(self, url: str) -> bool:
        """Whether a HEAD finds something there (a 200, or a redirect to it);
        False for a 404. Kept in the cache like any answer. Raises NetError
        as `_fetch`."""
        cached = self.cache_path(url, {"_method": "HEAD"})
        if cached is not None and cached.exists():
            try:
                with open(cached, encoding="utf-8") as fh:
                    status = json.load(fh).get("_status")
            except (OSError, ValueError, AttributeError):
                status = None
            if status in (200, 404):
                self.cached += 1
                return status == 200
        found = self._fetch(url, method="HEAD") is not None
        if cached is not None:
            self._store(cached, {"_status": 200 if found else 404})
        return found

    def get_bytes(self, url: str, limit: int = 50_000_000, follow: bool = True) -> bytes | None:
        """The body (an image); None for a 404; never cached. A body over
        `limit` bytes raises NetError ("too large"), as does `_fetch`. With
        follow=False a redirect is refused (an HTTP 3xx NetError): a URL a
        person pasted was checked for its host, and a redirect could lead
        anywhere."""
        r = self._fetch(url, follow=follow)
        if r is None:
            return None
        if len(r.content) > limit:
            raise NetError(f"{urlsplit(url).hostname or ''}: too large")
        return r.content


def musicbrainz(client: Client, path: str, **params) -> dict:
    """A MusicBrainz web service call: `musicbrainz(c, "discid/<id>", toc=...)`."""
    params["fmt"] = "json"
    return client.get_json(f"{MUSICBRAINZ}/{path}", params=params)


def discogs_release(client: Client, release_id: str, token: str | None) -> dict:
    """A Discogs release, and as `master_year` the year of the album it is a
    pressing of (its master release), when it has one. Discogs refuses
    requests without a token (401)."""
    headers = {"Authorization": f"Discogs token={token}"} if token else None
    d = client.get_json(f"{DISCOGS}/releases/{release_id}", headers=headers)
    if d and d.get("master_id"):
        master = client.get_json(f"{DISCOGS}/masters/{d['master_id']}", headers=headers) or {}
        d = {**d, "master_year": master.get("year")}
    return d
