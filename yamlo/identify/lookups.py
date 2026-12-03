"""The MusicBrainz questions identification asks, on the shared client
(rate limit and retries in `yamlo.net`).

A question that got no answer after every retry returns nothing and is
counted in `failures`: no answer is not "nothing there", and callers that
keep results can try again later."""

import re

from ..net import Client, NetError, musicbrainz
from .toc import norm


class Lookups:
    def __init__(self, client: Client):
        self.client = client
        self.failures = 0
        self._release: dict[str, tuple[set[str], str]] = {}

    def get(self, path: str, **params) -> dict:
        try:
            return musicbrainz(self.client, path, **params)
        except NetError:
            self.failures += 1
            return {}

    def releases_for_toc(self, discid: str, toc: str) -> tuple[set[str], bool]:
        """(release ids, exact): exact when the Disc ID itself is known;
        otherwise MusicBrainz' fuzzy TOC match."""
        d = self.get(f"discid/{discid}", toc=toc, cdstubs="no", inc="")
        rel = d.get("releases") or []
        exact = "id" in d and d.get("id") == discid
        return {x["id"] for x in rel}, exact

    def releases_for_barcode(self, code: str) -> set[str]:
        # zbar reports a UPC-A as EAN-13 with a leading 0; MusicBrainz mostly
        # stores the 12 digits
        codes = {code, code[1:]} if len(code) == 13 and code[0] == "0" else {code}
        d = self.get("release", query=" OR ".join(f"barcode:{c}" for c in sorted(codes)), limit=25)
        return {x["id"] for x in d.get("releases") or []}

    def releases_for_catno(self, catno: str, tracks: int) -> set[str]:
        """Releases whose catalogue number is this one (or a set range
        starting with it, VICL-60201~2) and that have `tracks` tracks: the
        search is fuzzy, and OCR noise is a real catalogue number somewhere."""
        d = self.get("release", query=f'catno:"{catno}"', limit=25)
        want = norm(catno)
        return {
            x["id"]
            for x in d.get("releases") or []
            if x.get("track-count") == tracks
            and any(
                norm(re.sub(r"\s*[~〜～].*$", "", li.get("catalog-number") or "")) == want
                for li in x.get("label-info") or []
            )
        }

    def release(self, rid: str) -> tuple[set[str], str]:
        """(catalogue numbers, barcode) of a release."""
        if rid not in self._release:
            d = self.get(f"release/{rid}", inc="labels")
            self._release[rid] = (
                {
                    li.get("catalog-number")
                    for li in d.get("label-info") or []
                    if li.get("catalog-number") and li.get("catalog-number") != "[none]"
                },
                d.get("barcode") or "",
            )
        return self._release[rid]
