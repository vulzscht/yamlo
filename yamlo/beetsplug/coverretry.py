"""Ask the Cover Art Archive again when a request fails.

beets' fetchart asks for each cover once, waits ten seconds and takes any
error for "no cover", without a word: a proxy's 503 or a slow mirror, and the
album goes without. Here each of its requests to the archive (the list of a
release's images, then an image) gets up to four tries, twenty seconds of
silence each, with a pause between them; an image is read whole within its
try, so a download that breaks off counts as failed too. An answer that says
there is no cover (404) is taken at once. Each failure is a warning in beets'
output.

An archive that is down must not hold a long import for hours: once three
requests in a row have used up their tries, the next ones get one try each,
until one is answered.
"""

import time

import requests
from beets.plugins import BeetsPlugin
from beetsplug import fetchart

WAITS = (2, 5, 15)  # seconds before the second, third and fourth try
TIMEOUT = 20
GIVE_UP_AFTER = 3  # requests in a row out of tries

BUSY = (408, 425, 429)  # and every 5xx


class Retry:
    """A request function with more tries."""

    def __init__(self, ask, sleep=time.sleep):
        self.ask, self.sleep, self.lost = ask, sleep, 0

    def __call__(self, source, *args, **kwargs):
        kwargs.setdefault("timeout", TIMEOUT)
        waits = () if self.lost >= GIVE_UP_AFTER else WAITS
        for n, wait in enumerate((*waits, None), 1):
            resp = error = None
            try:
                resp = self.ask(source, *args, **kwargs)
                resp.content  # noqa: B018 - the body, read here: a later read of the stream gets it from memory
                if resp.status_code < 500 and resp.status_code not in BUSY:
                    self.lost = 0
                    return resp
                why = f"HTTP {resp.status_code}"
            except requests.RequestException as e:
                error, why = e, type(e).__name__
            source._log.warning("{}: {}, try {} of {}", source.NAME, why, n, len(waits) + 1)
            if wait is not None:
                self.sleep(wait)
        self.lost += 1
        if error is not None:
            raise error
        return resp


def install(source=fetchart.CoverArtArchive) -> None:
    """The source's requests through Retry, once."""
    if not isinstance(getattr(source, "retry", None), Retry):
        retry = Retry(source.request)
        source.retry = retry
        source.request = lambda self, *args, **kwargs: retry(self, *args, **kwargs)


class CoverRetry(BeetsPlugin):
    def __init__(self):
        super().__init__()
        install()
