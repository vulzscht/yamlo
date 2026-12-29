"""An album of tracks never goes into the folder of an album of whole discs.

beets names a folder from its own database: %aunique{} tells two albums of
one title apart when it knows both. An album filed as whole discs is not in
that database (yamlo files it itself), so tracks of another pressing would
land in its folder, and their cover would replace the one there.

`$apart` in the path format is empty, unless the folder the path would name
is a whole-disc album's: then it is " [catalogue number]", or the year and
country, or the start of the release's id, as yamlo names a second pressing
filed whole; with " (2)" and so on while that is taken by a whole album too.

Config (`apart:`): `db`, yamlo's database, which lists the whole-disc albums.
"""

import os
import sqlite3
import unicodedata
from contextlib import closing
from functools import cached_property

from beets import util
from beets.plugins import BeetsPlugin
from beets.util.functemplate import template


def whole_folders(db: str) -> frozenset[str]:
    """The folders of the albums filed as whole discs."""
    if not db or not os.path.exists(db):
        return frozenset()
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)) as conn:
        rows = conn.execute("SELECT folder FROM wholes WHERE state = 'there'").fetchall()
    return frozenset(unicodedata.normalize("NFC", r[0]) for r in rows)


def edition(item) -> str:
    said = item.catalognum or " ".join(x for x in (str(item.year or ""), item.country or "") if x)
    return said or (item.mb_albumid or "")[:8] or "tracks"


class ApartPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"db": "", "folder": ""})
        self.template_fields["apart"] = self.apart

    # an import files no whole discs, so one reading does
    @cached_property
    def taken(self) -> frozenset[str]:
        return whole_folders(self.config["db"].as_str())

    def apart(self, item) -> str:
        if not self.taken:
            return ""
        folder = item.evaluate_template(template(self.config["folder"].as_str()), True)
        said = edition(item).replace("/", "_")
        for more in ("", f" [{said}]", *(f" [{said}] ({n})" for n in range(2, 20))):
            if self._path(item, folder + more) not in self.taken:
                return more
        raise ValueError(f"no free folder name for {folder}")

    @staticmethod
    def _path(item, folder: str) -> str:
        """The folder as beets would write it."""
        clean, _ = util.legalize_path(unicodedata.normalize("NFC", folder) + "/x", item.db.replacements, "")
        root = os.fsdecode(item.db.directory)
        return unicodedata.normalize("NFC", os.path.join(root, os.path.dirname(clean)))
