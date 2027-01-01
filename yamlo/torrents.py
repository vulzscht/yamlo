"""Finding a release over Prowlarr's indexers, and sending it to qBittorrent.

A search asks Prowlarr for torrents in the audio categories. Every address
it answers with leads back to Prowlarr and holds its API key, and a .torrent
holds the person's own key for the tracker: both stay in this process. The
page gets a number for each result, never an address other than the
tracker's page; errors name a status or an exception's type only.

The .torrent is fetched through Prowlarr and handed to qBittorrent as a
file, with the category that puts it into the downloads folder. From there
it is a download like any other (bring.py)."""

import base64
import hashlib
import re
import secrets
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import requests

from .beetsplug.keepextras import _bdecode
from .review import Refused

AUDIO = 3000  # the Newznab category, with all below it
RESULTS = 100
SEARCH_SECONDS = 110  # an indexer behind a challenge page takes its time
TORRENT_MAX = 32 << 20
KEPT_SECONDS = 3600  # how long a search's results can be taken from
ADDED_SECONDS = 10  # how long a sent torrent may take to show up

MAGNET = re.compile(r"xt=urn:btih:([0-9a-f]{40}|[a-z2-7]{32})(?![0-9a-z])", re.I)
# qBittorrent's states in words; the rest is "downloading"
STATES = {"error": "error", "missingFiles": "files missing", "stoppedDL": "stopped", "pausedDL": "stopped",
          "stalledDL": "waiting for peers", "metaDL": "waiting for peers", "queuedDL": "queued",
          "checkingDL": "checking", "checkingUP": "checking", "checkingResumeData": "checking",
          "moving": "moving"}  # fmt: skip


def can_search(settings) -> bool:
    return bool(settings.prowlarr_url and settings.prowlarr_api_key)


def can_send(settings) -> bool:
    return bool(can_search(settings) and settings.qbittorrent_url)


def _session(settings) -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # both are neighbours: never through the proxy for the outside
    s.headers["User-Agent"] = settings.user_agent
    return s


def _ask(name: str, send, url: str, **kw):
    """The answer, whatever its status; Refused when there is none."""
    try:
        return send(url, **kw)
    except requests.RequestException as e:
        raise Refused("no-answer", f"{name} did not answer: {type(e).__name__}", 502) from None


# ---- Prowlarr


def search(settings, query: str) -> list[dict]:
    """The torrents of a search, the best seeded first, each with `url` or
    `magnet` for this process only (`Found` keeps them)."""
    params = [("query", query), ("type", "search"), ("categories", AUDIO), ("limit", RESULTS)]
    params += [("indexerIds", i) for i in settings.prowlarr_indexers]
    r = _ask("Prowlarr", _session(settings).get, f"{settings.prowlarr_url}/api/v1/search", params=params,
             headers={"X-Api-Key": settings.prowlarr_api_key}, timeout=SEARCH_SECONDS)  # fmt: skip
    if r.status_code != 200:
        raise Refused("prowlarr", f"Prowlarr answered HTTP {r.status_code}", 502)
    try:
        rows = [x for x in r.json() if x.get("protocol") == "torrent" and (x.get("downloadUrl") or x.get("magnetUrl"))]
    except (ValueError, AttributeError, TypeError):
        raise Refused("prowlarr", "Prowlarr's answer is not a list of releases", 502) from None
    out = []
    for x in rows:
        page = str(x.get("infoUrl") or "")
        out.append({
            "title": str(x.get("title") or ""), "indexer": str(x.get("indexer") or ""), "size": int(x.get("size") or 0),
            "seeders": int(x.get("seeders") or 0), "date": str(x.get("publishDate") or "")[:10],
            "page": page if urlsplit(page).scheme in ("http", "https") and "apikey" not in page.lower() else "",
            "url": str(x.get("downloadUrl") or x.get("magnetUrl")),
        })  # fmt: skip
    return sorted(out, key=lambda x: -x["seeders"])


class Found:
    """The results of the last searches, by a number the page knows them by."""

    def __init__(self):
        self.rows: dict[str, tuple[float, dict]] = {}
        self.lock = threading.Lock()

    def add(self, rows: list[dict]) -> list[dict]:
        t, out = time.monotonic(), []
        with self.lock:
            self.rows = {k: v for k, v in self.rows.items() if t - v[0] < KEPT_SECONDS}
            for x in rows:
                n = secrets.token_hex(8)
                self.rows[n] = (t, x)
                out.append({"id": n, **{k: v for k, v in x.items() if k != "url"}})
        return out

    def get(self, n: str) -> dict:
        with self.lock:
            t, x = self.rows.get(n, (None, None))
        if x is None or time.monotonic() - t >= KEPT_SECONDS:
            raise Refused("search-again", "these results are too old: search again", 410)
        return x


def _through(settings, url: str) -> str:
    """Prowlarr's link on the address yamlo knows it by: nothing it sends
    makes yamlo ask another host."""
    base, u = urlsplit(settings.prowlarr_url), urlsplit(url)
    return urlunsplit((base.scheme, base.netloc, u.path, u.query, ""))


def take(settings, url: str) -> tuple[str, bytes | None, str]:
    """(infohash, the .torrent or None, the magnet link or "") of a result."""
    if not url.startswith("magnet:"):
        with _session(settings) as s:
            r = _ask("Prowlarr", s.get, _through(settings, url), timeout=SEARCH_SECONDS, allow_redirects=False,
                     headers={"X-Api-Key": settings.prowlarr_api_key}, stream=True)  # fmt: skip
            if r.status_code in (301, 302, 303, 307, 308):
                url = r.headers.get("Location", "")
                if not url.startswith("magnet:"):
                    raise Refused("redirect", "Prowlarr sends this indexer's downloads to the tracker itself:"
                                  " switch Redirect off for the indexer there", 502)  # fmt: skip
            elif r.status_code != 200:
                raise Refused("no-torrent", f"no .torrent: Prowlarr answered HTTP {r.status_code}", 502)
            else:
                try:
                    data = r.raw.read(TORRENT_MAX + 1, decode_content=True)
                except Exception as e:  # noqa: BLE001 -- urllib3's own errors
                    raise Refused("no-torrent", f"no .torrent: {type(e).__name__}", 502) from None
                return infohash(data), data, ""
    m = MAGNET.search(url)
    if not m:
        raise Refused("no-torrent", "a magnet link without a hash", 502)
    h = m.group(1)
    return (h if len(h) == 40 else base64.b32decode(h.upper()).hex()).lower(), None, url


def infohash(data: bytes) -> str:
    """As qBittorrent names it: of a version 2 only torrent, its SHA-256 cut."""
    try:
        if len(data) > TORRENT_MAX:
            raise ValueError("too large")
        meta, _ = _bdecode(data, 0)
        a, z = meta[b"__info_span__"]
        old = b"pieces" in meta[b"info"]
    except Exception:  # noqa: BLE001 -- a login page, or damaged
        raise Refused("no-torrent", "what the tracker sent is no .torrent", 502) from None
    return (hashlib.sha1 if old else hashlib.sha256)(data[a:z]).hexdigest()[:40]


# ---- qBittorrent


class Qbittorrent:
    def __init__(self, settings):
        self.settings, self.base = settings, f"{settings.qbittorrent_url}/api/v2"
        self.session = _session(settings)
        self.session.headers["Referer"] = settings.qbittorrent_url  # its check against other sites' forms
        if settings.qbittorrent_user:
            form = {"username": settings.qbittorrent_user, "password": settings.qbittorrent_password}
            r = self._send(self.session.post, "auth/login", data=form)
            if r.status_code not in (200, 204) or r.text.strip() == "Fails.":
                raise Refused("qbittorrent-login", "qBittorrent refused the login", 502)

    def _send(self, send, path: str, **kw):
        return _ask("qBittorrent", send, f"{self.base}/{path}", timeout=30, **kw)

    def torrents(self, hashes: list[str]) -> dict[str, dict]:
        """How far they are, by hash; one it does not have is left out."""
        if not hashes:
            return {}
        r = self._send(self.session.get, "torrents/info", params={"hashes": "|".join(hashes)})
        if r.status_code != 200:
            raise Refused("qbittorrent", f"qBittorrent answered HTTP {r.status_code}", 502)
        out = {}
        for t in r.json():
            done = t.get("progress") == 1 and t.get("state") not in ("moving", "checkingUP", "missingFiles", "error")
            out[t["hash"].lower()] = {
                "name": t.get("name") or "", "progress": int((t.get("progress") or 0) * 100), "done": done,
                "state": "done" if done else STATES.get(t.get("state"), "downloading"),
                "folder": _top(t.get("content_path") or "", t.get("save_path") or ""),
            }  # fmt: skip
        return out

    def add(self, h: str, data: bytes | None, magnet: str) -> tuple[dict, bool]:
        """(the torrent there, whether it was there before). Its answer to an
        add differs by version, so what counts is that it has the torrent."""
        there = self.torrents([h])
        if there:
            return there[h], True
        form = {"category": self.settings.qbittorrent_category, "autoTMM": "true"}
        form = form if self.settings.qbittorrent_category else {}
        if data is None:
            r = self._send(self.session.post, "torrents/add", data={**form, "urls": magnet})
        else:
            r = self._send(self.session.post, "torrents/add", data=form,
                           files={"torrents": (f"{h}.torrent", data, "application/x-bittorrent")})  # fmt: skip
        if r.status_code >= 400:
            raise Refused("qbittorrent", f"qBittorrent refused the torrent: HTTP {r.status_code}", 502)
        until = time.monotonic() + ADDED_SECONDS
        while not (there := self.torrents([h])):
            if time.monotonic() > until:
                raise Refused("qbittorrent", "qBittorrent did not take the torrent", 502)
            time.sleep(0.5)
        return there[h], False


def _top(content: str, save: str) -> str:
    """The folder (or the file) a torrent is, right under where it is saved."""
    save = save.rstrip("/") + "/"
    return content[len(save) :].split("/")[0] if content.startswith(save) else ""
