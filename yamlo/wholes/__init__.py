"""Whole discs: releases ripped as one file per disc, with a cue sheet.

Such a release is never cut into tracks. Each disc file goes into the library
as it is (a hard link stays a hard link, so it takes no space and a torrent
client goes on seeding it), with one new cue sheet beside it that a music
server reading cue sheets plays as tracks. beets holds one item per file and
writes tags into files, so it takes no part: yamlo matches the release itself
and keeps its own track list.

  parts   what a folder holds (disc images, loose tracks) and how it lies on
          the media of a release
  match   which release it is: rip logs, cues, lengths, then the scans
  store   the `wholes` table: the albums and their tracks, and the views of
          them other pages use
  file    an album into the library, out of it again, or onto another release

In every page and API that names an album by beets' id, a whole-disc album is
the negative of its id here: album -5 is row 5 of `wholes`.
"""
