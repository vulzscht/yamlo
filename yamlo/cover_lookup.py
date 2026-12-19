"""Covers found elsewhere by the album's own ids, never by a title search.

- Discogs (needs the token): the release MusicBrainz links to, else the
  releases with the album's barcode, else those with its catalogue number
  whose artist is the album's (a catalogue number alone is not unique
  across labels); with none of these, the master MusicBrainz links the
  release group to. Up to IMAGES_PER_RELEASE images of each, the primary
  first: a release's front is not always marked as such.
- iTunes, by the barcode: the store's artwork, asked at ITUNES_PX a side
  (Apple serves the largest it has up to that).
- Deezer, by the barcode: its largest cover (1000 px).

What is found is a candidate a person may choose, never applied by itself:
a digital store's art may differ from the pressing in the folder. Each one
is `{"source", "url", "via", "page"}`; the task adds the image's size once
fetched. Only the hosts in HOSTS are ever fetched for an image.
"""

import re
from urllib.parse import urlsplit

from .net import DISCOGS, MUSICBRAINZ, Client, NetError

ITUNES = "https://itunes.apple.com/lookup"
DEEZER = "https://api.deezer.com/album"
ITUNES_PX = 3000
IMAGES_PER_RELEASE = 3
RELEASES = 2  # Discogs releases looked at for one album
# the image hosts of the three: a stored candidate's URL must be on one of them to be fetched
HOSTS = re.compile(r"^(i\.discogs\.com|[a-z0-9-]+\.mzstatic\.com|[a-z0-9-]+\.dzcdn\.net)$")
INTERVALS = {"itunes.apple.com": 3.1, "api.deezer.com": 0.2}  # Apple: about 20 a minute


def allowed(url: str) -> bool:
    u = urlsplit(url or "")
    return u.scheme == "https" and bool(HOSTS.match(u.hostname or ""))


def digits(barcode: str) -> str:
    return re.sub(r"\D", "", barcode or "")


def plain(text: str) -> str:
    """A name or a catalogue number as compared: Discogs' "(2)" and "*"
    suffixes gone, case and every non-alphanumeric ignored."""
    text = re.sub(r"\s*\(\d+\)", "", (text or "").replace("*", ""))
    return re.sub(r"\W", "", text.casefold())


def same_artist(discogs_title: str, albumartist: str) -> bool:
    artist = discogs_title.split(" - ", 1)[0] if " - " in discogs_title else ""
    a, b = plain(artist), plain(albumartist)
    various = {"various", "variousartists"}
    return bool(a) and (a == b or (a in various and b in various))


def ids_of(a: dict) -> dict:
    """The ids a lookup goes by; a stored lookup is reused while they are the same."""
    return {k: a.get(k) or "" for k in ("mb_albumid", "mb_releasegroupid", "barcode", "catalognum", "albumartist")}


def _rel_ids(client: Client, path: str, kind: str) -> list[str]:
    d = client.get_json(f"{MUSICBRAINZ}/{path}", params={"inc": "url-rels", "fmt": "json"})
    out = []
    for r in d.get("relations") or []:
        m = re.search(rf"discogs\.com/(?:[a-z]{{2}}/)?{kind}/(\d+)", (r.get("url") or {}).get("resource", ""))
        if r.get("type") == "discogs" and m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def discogs_releases(client: Client, a: dict) -> tuple[list[tuple[str, str]], str]:
    """[(release id, how it was found)], and a master id when no release was."""
    uuid = re.compile(r"^[0-9a-f-]{36}$")
    if uuid.match(a.get("mb_albumid") or ""):
        found = _rel_ids(client, f"release/{a['mb_albumid']}", "release")
        if found:
            return [(i, "MusicBrainz's link") for i in found[:RELEASES]], ""
    code = digits(a.get("barcode"))
    if len(code) >= 8:
        res = client.get_json(f"{DISCOGS}/database/search", params={"barcode": code, "type": "release"})
        found = [str(r["id"]) for r in res.get("results") or [] if r.get("id")]
        if found:
            return [(i, f"barcode {code}") for i in found[:RELEASES]], ""
    cat = a.get("catalognum") or ""
    if plain(cat) and plain(cat) != "none":
        res = client.get_json(f"{DISCOGS}/database/search", params={"catno": cat, "type": "release"})
        artist = a.get("albumartist", "")
        found = [str(r["id"]) for r in res.get("results") or []
                 if plain(r.get("catno", "")) == plain(cat) and same_artist(r.get("title", ""), artist)]  # fmt: skip
        if found:
            return [(i, f"catalogue number {cat}") for i in found[:RELEASES]], ""
    if uuid.match(a.get("mb_releasegroupid") or ""):
        masters = _rel_ids(client, f"release-group/{a['mb_releasegroupid']}", "master")
        if masters:
            return [], masters[0]
    return [], ""


def _images(d: dict) -> list[dict]:
    imgs = [i for i in d.get("images") or [] if allowed(i.get("uri", ""))]
    imgs.sort(key=lambda i: i.get("type") != "primary")
    return imgs[:IMAGES_PER_RELEASE]


def discogs(client: Client, a: dict) -> list[dict]:
    releases, master = discogs_releases(client, a)
    out = []
    for rid, via in releases:
        d = client.get_json(f"{DISCOGS}/releases/{rid}")
        for i in _images(d):
            out.append({"source": "discogs", "url": i["uri"], "via": via, "page": f"https://www.discogs.com/release/{rid}",
                        "width": i.get("width"), "height": i.get("height")})  # fmt: skip
    if master:
        d = client.get_json(f"{DISCOGS}/masters/{master}")
        for i in _images(d):
            out.append({"source": "discogs", "url": i["uri"], "via": "MusicBrainz's link to the master",
                        "page": f"https://www.discogs.com/master/{master}",
                        "width": i.get("width"), "height": i.get("height")})  # fmt: skip
    return out


def itunes(client: Client, a: dict) -> list[dict]:
    code = digits(a.get("barcode"))
    if len(code) < 8:
        return []
    d = client.get_json(ITUNES, params={"upc": code, "entity": "album"})
    out = []
    for r in d.get("results") or []:
        art = r.get("artworkUrl100") or ""
        url = re.sub(r"/\d+x\d+bb\.(jpg|png)$", f"/{ITUNES_PX}x{ITUNES_PX}bb.jpg", art)
        if url != art and allowed(url):
            out.append(
                {"source": "itunes", "url": url, "via": f"barcode {code}", "page": r.get("collectionViewUrl", "")}
            )
    return out[:1]


def deezer(client: Client, a: dict) -> list[dict]:
    code = digits(a.get("barcode"))
    if len(code) < 8:
        return []
    d = client.get_json(f"{DEEZER}/upc:{code}")
    url = "" if d.get("error") else (d.get("cover_xl") or "")
    if not allowed(url):
        return []
    return [{"source": "deezer", "url": url, "via": f"barcode {code}", "page": d.get("link", "")}]


def lookup(client: Client, a: dict, discogs_ok: bool = True) -> tuple[list[dict], list[str]]:
    """Every candidate found for album `a`, and the sources that did not
    answer (each named with the error's status, never the request)."""
    found, failed = [], []
    for name, fn in (("discogs", discogs), ("itunes", itunes), ("deezer", deezer)):
        if name == "discogs" and not discogs_ok:
            continue
        try:
            found += fn(client, a)
        except NetError as e:
            failed.append(f"{name}: {e}")
    return found, failed
