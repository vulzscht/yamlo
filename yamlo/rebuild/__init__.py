"""The library, made again from its sources.

A tagged library is work: which release, which names, which covers, which
image was cut where. The audio itself can be downloaded again. So yamlo
keeps, for each album folder, everything but the audio (save.py), and a
script beside those records (rebuild.pyz, made of run.py) puts the library
back together from the records and the source folders.

  parts.py   a file as its audio and what is around it; what names the audio
  save.py    the task that keeps the records up to date
  run.py     the script; it needs Python, and ffmpeg and flac for what has
             to be cut or converted, but nothing else of yamlo

In the folder YAMLO_REBUILD_DIR:

  albums/<id>.json.gz   one album folder of the library
  gone/<id>.json.gz     one that left the library since
  blobs/<aa>/<sha256>   covers and other pieces, each kept once
  rebuild.pyz           the script
"""
