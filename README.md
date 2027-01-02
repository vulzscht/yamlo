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
- keeps a disc in one file whole, with a new cue sheet, and never cuts it on
  its own; checks every write against the audio's hash;
- finds spare lossy copies beside a FLAC, and lossless files made from an MP3;
- keeps a review queue for what it cannot decide, a cover review, a doubles
  view, and undo for every import;
- never deletes on its own, but for a spare copy beside a sound FLAC of the
  same track, and, after an import, a second name of a file the downloads
  still have (both listed): a person runs every other delete.

**Status: phase 2, in progress.** The library work runs as a package
(`yamlo artist <folder>`: decode, spectrum, normalise, spare copies, manifest,
the tagger, identify, whole discs, check, extras, torrents, park, tidy) and as a worker task,
one step at a time. After that task, what is left in the artist's folder
goes when it is the very same file as one in the downloads folder, and the
folder with it; a file that is only there stays. The Review page (`/review`)
shows each album the tagger did not take with its verdict and candidates (an
import makes the cards of what it parked and looks up their releases); a
person picks there, and the import, undo and reimport run as tasks. The Covers page (`/covers`) lists
odd covers first (no cover, far from square, over 20 MB, one image on albums
of other titles, no Cover Art Archive front) and replaces one from the
album's own images, a sleeve's front panel, the Cover Art Archive (by the
release only) or a URL, or clears it; the old cover is kept in `artwork/`. Its bulk fix
(`/covers/bulk`) lists every album with no cover or a non-square one whose
folder holds a square image named as the front (front, cover, folder, f),
and a person applies the ticked ones at once.
The Doubles page (`/doubles`)
shows each release on two or more albums, and each pick refused as already
in the library, copy beside copy, with the folder each copy came from (the
move logs; older tools' logs through `YAMLO_MOVE_LOGS`). "Compare" checks
each copy's rip log (AccurateRip, read errors), decode, spectrum (a
low-pass: a lossy source), DR and clipping, finds the same audio shifted by
a read offset, and names the better copy when a check separates them;
each copy's spectrogram of one track, one above the other, lets a person
see the low-pass by eye (rendered on demand, mono, at most the first 15
minutes of a track, cached in /tmp); a
person keeps one or all, and the quarantine of the rest is a delete a
person runs on `/deletes`, one plan at a time or the ticked ones together.
The Library page (`/library`)
searches the library and re-matches an album to another release in place
(the track diff first; extras kept with it, audio checked after). With no
search it lists the re-match candidates: albums without a release, and the
suspects of a check of every matched album against its release (a track
count, disc count, title or length that differs; MusicBrainz through the
cache, resumable). Split albums (`/split-albums`) lists albums without one
album artist and folders of several albums: it sets an album artist through
the guarded write, and moves one album of a shared folder into a folder of
its own, either as a separate edition or, for one album twice, then onto
Doubles, where a person keeps one.

The Clean-up page (`/cleanup`) looks at an artist's folder before it runs
(again). It finds the files that are byte for byte in the downloads folder,
where they are seeded, and holds each audio file that does not decode against
the `.torrent` files there are: the pieces match (the release was published
that way, another one is needed) or they differ (the file went bad here, the
same torrent fixes it). It links the page each torrent came from. What the
person takes of it becomes a delete a person runs on `/deletes`.

The Workflow page (`/workflow`) draws the import from a download to an album
in the music server, step by step, with the two ways a release can go: one
file per track, or one file per disc with a cue sheet, which is never cut.
A box opens the page where its step is done or seen, where there is one.

The New releases page (`/releases`) lists new and coming albums by the artists
who have an album in the library. Once a day yamlo reads ListenBrainz's public
list (everything released in the last 90 days or due in the next 90) and keeps
what carries the MusicBrainz id of one of them; nothing about the library is
sent. What the library has is left out; a person can hide a release, or stop
following an artist. With Prowlarr, a release can be searched for over its
indexers from there, and with qBittorrent, one of the torrents found goes to
it, into the downloads folder; the page shows how far it is, and hands it on to
the Downloads page when it is done. Nothing is downloaded but what a person
(or a program with a write token) picks. The addresses Prowlarr answers with
hold keys, so they never leave the server.

The Disc images page (`/swaps`, from Downloads) finds albums the library has as
single tracks whose disc image, with its cue sheet, lies in the downloads. An
album fits when every track's audio is the image's to the bit, or when the image
is another rip of the same CD: the catalogue number is in its path and the track
lengths agree. Lengths alone are not enough. Each album a person ticks becomes a
delete on `/deletes`; running it links the image into the library, checks it
there, hands over the cover, scans and rip logs, and only then the tracks go.

The Downloads page (`/downloads`) stands by artist: a block, closed until it
is clicked, with all of the artist's downloads folders, and one button that compares them together. Each
folder's line says when it was compared and how many releases it has, that
files came or went in it since, or that no comparison covered it yet; artists
with something left to compare come first. Collections (soundtracks,
compilations) and the folders without an artist stand below, under Various
Artists; a person can move a block there and back, or give such a folder an
artist. A collection is held against the whole library, album by album, since
an import files its albums under many names: an album is there when one in the
library has most of its titles, or tracks of the same lengths in the same
order. The artists are those of a list the operator gives, one
name a line (`yamlo known-artists <file>`), and those a person compared by hand;
without a list, every folder of the queue counts as one. A folder belongs to an
artist when a part of its name starts with the artist's, as whole words: after
a dash, a year or "VA", but not amid a title. To see a change, the page looks at the times of the
directories only, never at the files, and waits two seconds at most.

A comparison holds the releases of those folders against the artist's old
folder and the library, track by track: the same audio, or the same title and
a length within four seconds; the tracks of a disc image count by its cue
sheet. Copies of one album among the downloads stand together, held against
each other by their sound: whether they are the same master, and how much
dynamic range each has. One of them is ticked. A person picks what to bring in
and which old releases to drop. What comes in is hard links, so it takes no
space and the torrents go on seeding: the import files a disc image as the link
it is, and gives a separate track its own copy just before it tags it. An
old release that is dropped is set aside first; its delete is planned once the
artist is imported, and a person runs it on `/deletes`.

Whole discs: a release kept as one file per disc never goes through beets. Its
release is found by the rip log, the cue sheet, the track lengths and the
scans, and only one sure match is taken. The disc is hard-linked into the
library with one new UTF-8 cue sheet and a cover, so the music server must read
cue sheets (`REM MUSICBRAINZ_ALBUMID` and `REM ALBUMVERSION` say which edition it
is: a server that skips them shows two editions with one title as one album), and yamlo keeps the track list in its own database. The Library
page shows such an album beside those of beets; it can be re-matched (the cue
sheets are made anew, the discs are not written to), taken back to the inbox,
or planned for a delete that leaves the downloads alone. What is not sure, or
cannot play from one file (a TTA image; an MP3 one goes in like the others, so
the server must read a cue beside an MP3 too), waits in Review, where a person picks
the release or has the disc cut into tracks.

The Skipped files page (`/skipped`) lists the spare copies: an ALAC, MP3 or
other lossy file beside a sound FLAC of the same track. One that came from a
torrent, or may have, is marked and left out of every import until a person
unmarks it; any other is removed by the import and listed with the FLAC that
stayed. A lossless file whose spectrum ends in a sharp cut-off, as an MP3's
does, sends its release to Review with a spectrogram (44.1 and 48 kHz files of
a minute or more); nothing is deleted for it.

The Just play page (`/play`) is the short way: a folder of the downloads or
of an artist goes into the music server as it is, with no tagging and no
review. The audio is hard-linked and never written, so a torrent goes on
seeding; each disc image gets a UTF-8 cue sheet that names it, so a server
that reads cue sheets plays it as tracks; each album gets a cover from its
own images. Artists are as the cues credit them, or one album artist typed
for the whole folder. Taking a folder out is a delete a person runs.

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
| `YAMLO_MUSIC_ROOT` | the collection's root: one mount, so a move is a rename | unset |
| `YAMLO_WORK_DIR` | per-artist state (logs, decode list, manifest, move log) and the lock | `<root>/_yamlo` |
| `YAMLO_LIBRARY_DIR`, `YAMLO_INBOX_DIR` | the library beets lays out; where albums it did not take wait | unset |
| `YAMLO_TORRENTS_DIR` | `.torrent` files, by infohash | unset |
| `YAMLO_BEETS_DIR` | beets' directory: yamlo writes `config.yaml` there, `library.db` beside it | unset |
| `YAMLO_BEETS_CONFIG_DIR` | yamlo's own beets config directory, when beets' directory holds another tool's config; `library.db` is then `YAMLO_BEETS_LIBRARY` | unset |
| `YAMLO_BEETS_STATEFILE` | beets' import history (what it skips as imported before); share another tool's when both import into one library, or each imports the other's folders again | `<beets config dir>/state.pickle` |
| `YAMLO_MOVE_LOGS` | older tools' move logs (globs, comma-separated; the movelog plugin's columns), read beside the work dir's own to show where each copy of a double came from | none |
| `YAMLO_MIN_FREE_BYTES` | no writing step runs with less free space on the collection's volume | `1e12` |
| `YAMLO_SCRATCH_DIR`, `YAMLO_WORKERS` | scratch space for splits; parallel decodes | the temp dir, `4` |
| `YAMLO_HOST`, `YAMLO_PORT` | where the web side listens; a Kubernetes service link (`YAMLO_PORT=tcp://...`, from a Service named `yamlo`) is ignored | `0.0.0.0`, `8080` |
| `YAMLO_WORKER_STALE_SECONDS` | a worker silent this long is taken for dead; its task resumes elsewhere | `120` |
| `YAMLO_DISCOGS_TOKEN` | a Discogs personal access token for identification; sent to `api.discogs.com` only. Without it Discogs is not asked | unset |
| `YAMLO_HTTP_CACHE_DIR` | answers from MusicBrainz and Discogs, kept so a run again costs minutes; hundreds of MB over a large collection | `<data dir>/http-cache` |
| `YAMLO_REQUIRE_IDENTITY` | every request must name who makes it: the forward auth's `X-authentik-username`, or an agent token. Turn it on wherever others can reach the app | off |
| `YAMLO_NAVIDROME_URL`, `YAMLO_NAVIDROME_USER`, `YAMLO_NAVIDROME_PASSWORD` | Navidrome and an app user (an admin, for scans): scan status and scans (Subsonic), missing files and stars and plays (its own API). The password goes to that address only. Unset: the Navidrome page says so and no scan is queued | unset |
| `YAMLO_PROWLARR_URL`, `YAMLO_PROWLARR_API_KEY`, `YAMLO_PROWLARR_INDEXERS` | Prowlarr, for searching a new release: torrents in the audio categories, over the indexers with these ids (comma-separated; none: all). The key goes to that address only. An indexer set to Redirect there cannot be downloaded from | unset |
| `YAMLO_QBITTORRENT_URL`, `YAMLO_QBITTORRENT_CATEGORY` | qBittorrent, which a found release is sent to, and the category whose folder is `YAMLO_DOWNLOADS_DIR` | unset |
| `YAMLO_QBITTORRENT_USER`, `YAMLO_QBITTORRENT_PASSWORD` | its login, when it asks for one | unset |
| `YAMLO_INTAKE_DIR`, `YAMLO_DOWNLOADS_DIR` | the Lidarr intake: Lidarr's media folder, hard-linked into the library every 6 hours; and the torrent client's downloads folder, whose hard links hold back the tag write. Both set: the `intake` schedule is on; on one filesystem with the library | unset |
| `YAMLO_PLAY_DIR` | the "just play" folder: folders put there from `/play` or by a `.justplay` file are hard-linked as they are, with a clean cue sheet per disc image and a cover, no tagging and no review. A library of its own in a music server that reads cue sheets; on one filesystem with the collection, outside `YAMLO_LIBRARY_DIR`. Unset: off | unset |
| `YAMLO_REBUILD_DIR` | the records the library can be made again from, and the script that does it (below). On another disk than the collection, and in a backup. Mostly covers: count 1 to 2 MB per album. Unset: off | unset |

**Agents** use the API with a token: a person makes one on `/settings/tokens` (scope `read` or `write`; shown once, kept as a hash) and the program sends `Authorization: Bearer <token>`. A token reaches only `/api/`, never manages tokens and never deletes; it is refused beside a forward-auth header, so serve the API to programs on a route whose proxy strips that header.

`/api/v1/status` has the page's data as JSON; `/api/v1/openapi.json` is
the API's description. `/healthz` answers without touching any database.

## If the library is lost

The audio of a collection can be downloaded again; the work on it cannot. With `YAMLO_REBUILD_DIR` set, yamlo keeps for each album folder everything but the audio: names, dates, tags, covers, a hash of each track's audio, and where a track was cut from a disc image. It follows the library: once a day and after each import, re-match, cover change or delete.

A script lies beside these records. With the sources downloaded again into any folder:

```bash
python3 rebuild.pyz --from /path/to/downloads --to /path/to/new-library --dry-run
```

It knows the files by their audio, whatever they are called, and makes the library's files again, to the byte where the same rip is found: copied, converted or cut from the disc image as before. A track with the same number and length from another rip is used too, and marked to check. `rebuild-report.tsv` says what became of every file, and the script lists the folders the missing ones came from. Run it again when more sources are there; `--only "Artist"` makes a part. It needs Python 3.12, and `flac`, `ffmpeg` and `wavpack` for what is cut or converted. With the same paths, a backup of beets' database fits the new library.

Scans and other big extras are not in the records: they are copied from the sources by name and size.

## Develop

```sh
pip install -e '.[dev]'
ruff check . && ruff format --check . && pytest -q
```

Every timestamp yamlo writes is UTC. A task's steps are committed one by
one, so a task a crash interrupted resumes at its first unfinished step. A
step that finds something a person must look at stops the task there; the
person resumes it, and it goes on at that step.

## License

MIT
