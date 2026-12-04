"""Make a folder of rips something a tagger can work with: disc images split
into tracks, formats a music server cannot play converted, mis-decoded
Cyrillic tags re-decoded.

  plan     what would be done, per folder (plan.json, plan.tsv, plan.md);
           nothing changes
  apply    does it, resumably (done.tsv); every new file is checked
           against its source before it replaces anything, and every
           source goes to <out>/originals/<same path>, never deleted
  verify   re-checks every output of done.tsv where it is now, following
           later moves (verify.tsv); deleting verified originals is a
           separate, explicit step

Ops:
  split      a disc image (a cue naming one file with 2+ tracks, or a cue
             inside the file) becomes one file per track, in its own codec
             where an encoder exists (FLAC, WavPack, WAV) and FLAC
             otherwise (APE, TAK, SHN); an MP3 image is cut at whole frames,
             never re-encoded. The pregap stays with track 1, so the tracks
             cover the image sample for sample.
  redundant  an image whose tracks are already beside it (same audio,
             compared sample for sample): only the image moves out; when
             those tracks are ALAC, the image is split to FLAC and the ALACs
             move out instead (FLAC over ALAC), each FLAC taking its twin's
             tags
  convert    a format the server does not scan (TTA) becomes FLAC, tags kept
  retag      tags that are CP1251 or UTF-8 read as Latin-1 are re-decoded in
             place, through the guarded write

Checks on every new FLAC: `flac -t`, its STREAMINFO MD5 equal to the MD5
of exactly its range of the source's PCM, and the track lengths adding up
to the source's.
"""
