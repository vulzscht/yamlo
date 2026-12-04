"""Which release a rip is, from what the rip left behind.

Stage 1, per disc (`stages.identify`): a rip log's TOC (EAC, XLD, CUETools)
gives the MusicBrainz Disc ID; a cue's CATALOG gives a barcode; an image's
cue plus the image's length, or gapless lossless tracks of whole CD
sectors, give a TOC for a fuzzy lookup. The discs of one album are
intersected.

Stage 2, the scans (`stages.scan`): barcodes read by zbar, and barcode
digits and catalogue numbers read by tesseract on backs, obis, spines and
disc faces. A candidate whose catalogue number or barcode is on the scans
settles a tie; with no candidates, a barcode search, then a
catalogue-number search kept only when a release carries exactly that
number and the folder's track count.

Artist first, for the review cards (`artist_first`, run as the `identify`
task in `task`): the artist, its discography, the album in it, then the
edition by evidence; the verdict and the candidates go on the card.
"""
