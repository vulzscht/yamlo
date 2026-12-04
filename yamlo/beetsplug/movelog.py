"""Log every file beets puts into the library: event, source, destination.

beets' own import log says which folders were skipped, not where each file
went. The check needs the pairs to compare each new file with the one it came
from. Writes to $BEETS_MOVELOG (a TSV, appended) when that is set, and does
nothing otherwise, so other tools can load the same config.
"""

import csv
import os
from datetime import UTC, datetime

from beets.plugins import BeetsPlugin


class MoveLog(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.path = os.environ.get("BEETS_MOVELOG")
        if not self.path:
            return
        for ev in ("item_moved", "item_copied", "item_linked", "item_hardlinked", "item_reflinked"):
            self.register_listener(ev, self._logger(ev))

    def _logger(self, ev):
        def log(item, source, destination, **_):
            with open(self.path, "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh, delimiter="\t").writerow(
                    [
                        datetime.now(UTC).isoformat(timespec="seconds"),
                        ev,
                        os.fsdecode(source),
                        os.fsdecode(destination),
                        item.id or "",
                        item.mb_albumid or "",
                    ]
                )

        return log
