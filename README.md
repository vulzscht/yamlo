# yamlo

**Music library organizer**: yet another one. It takes a large, messy
music collection (disc images, mixed formats, unknown pressings, scans and
rip logs beside the audio) into a tagged library that a music server such
as Navidrome can play. [beets](https://beets.io/) stays the tagging engine;
yamlo does what beets alone does not:

- identifies a release artist first: the band, its whole discography
  (MusicBrainz and Discogs), then the edition, from the rip's own evidence
  (Disc ID, barcode, catalogue number, track lengths);
- matches multi-disc and box releases disc by medium, never across media;
- splits disc images in their own codec, and checks every write against the
  audio's hash;
- keeps a review queue for what it cannot decide, a cover review, a doubles
  view, and undo for every import;
- never deletes on its own: a person runs every delete.

**Status: phase 0.** A web page and a worker sharing one SQLite database,
reading a beets library read-only. Nothing above is built yet.

## Run

```sh
pip install .
YAMLO_DATA_DIR=./data YAMLO_BEETS_LIBRARY=/path/to/library.db yamlo web      # http://localhost:8080
YAMLO_DATA_DIR=./data yamlo worker
YAMLO_DATA_DIR=./data yamlo task noop
```

Or the image, `ghcr.io/vulzscht/yamlo`: `yamlo web` by default, `yamlo
worker` as the second container of the same pod.

| variable | meaning | default |
| --- | --- | --- |
| `YAMLO_DATA_DIR` | yamlo's own database (`app.db`); a local or block volume, never NFS | `./data` |
| `YAMLO_BEETS_LIBRARY` | beets' `library.db`, opened read-only | unset |
| `YAMLO_MUSIC_ROOT` | the collection's root (from phase 1) | unset |
| `YAMLO_HOST`, `YAMLO_PORT` | where the web side listens; a Kubernetes service link (`YAMLO_PORT=tcp://...`, from a Service named `yamlo`) is ignored | `0.0.0.0`, `8080` |
| `YAMLO_WORKER_STALE_SECONDS` | a worker silent this long is taken for dead; its task resumes elsewhere | `120` |

`/api/v1/status` has the page's data as JSON; `/api/v1/openapi.json` is
the API's description. `/healthz` answers without touching any database.

## Develop

```sh
pip install -e '.[dev]'
ruff check . && ruff format --check . && pytest -q
```

Every timestamp yamlo writes is UTC. A task's steps are committed one by
one, so a task a crash interrupted resumes at its first unfinished step.

## License

MIT
