# Changelog

All notable changes to this project are documented here. Format loosely
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added — `pdfunicode.py`: give back text stored as glyph numbers

The Windows PostScript driver embeds fonts (`MSTT31c...`) coded by glyph number with no character map: the
page looks right, but "MB991610" is stored as `0%<<4943` and nothing can search it. The codes follow the
standard Macintosh glyph order, so the exact text comes back by adding maps, with no OCR and no change to
the page. Measured on a 374-page supplement: 187 fonts, all of its text.

### Fixed — a lossless rewrite is no longer refused over empty document-info entries

Bulletins whose `/Info` holds `/Subject null` were copied unshrunk with "document info differ": the
save drops null entries, which mean the same as absent ones, and the check counted them as lost.

### Added — `--clear-metadata` / `pdfmeta.py`: leave nothing about who made the file

Manufacturer bulletins carried staff IDs as their author, and thousands of figure PDFs an Illustrator
or Distiller stamp with the title "untitled". The new last step deletes the document information, every
XMP packet (also in direct dictionaries under marked content) and `/PieceInfo`. The result is compared
with the file (pages, decoded content, boxes, annotations, bookmarks, catalog keys) before it replaces
it; an encrypted file is left alone. Off by default.

### Added — `pdforient.py`: scan pages shown sideways by their `/Rotate` are turned upright

A 140-page body repair manual stored every upright scan under `/Rotate 270`, so it read sideways in
every viewer, and the OCR pass, which reads a page as a viewer shows it, read nothing: the file was
FAILED on word recall 0.01, original kept. Before OCR, a spread of up to 8 scan pages (pages painting
a megapixel image) per stored `/Rotate` is now read by Tesseract orientation detection at 300 dpi,
and a group is turned only when at least 3 reads of confidence 5+ exist and 80% of them name the same
turn; then every scan page of the group is turned, so sparse pages (a contents page read 270 at 2.2
where 90 was right) follow the book. Born-digital pages are never turned; an upright scan stops after
three confident reads. The note says `page orientation fixed on N pg`. `--no-fix-orientation` turns
it off.

### Fixed — `combine_manual.py`: index bookmarks chained to another file are left out

Acrobat writes an index page's bookmarks as `/GoTo` this page with `/Next` `/GoToR GI.pdf`. Kept as
the first action alone, every one of them landed on the index page once merged (16 of 16 on a 2000
Hyundai Trajet set). Such an entry is now left out, like a plain `/GoToR` to another file.

### Fixed — a page tree nested past qpdf's limit is flattened first

A 391-page scanned bulletin collection hung its pages 170 levels deep under 191 intermediate
`/Pages` nodes. qpdf refuses that ("/Pages structure too deeply nested"), so pikepdf, ocrmypdf and
the tool's own page count all failed, and the file was FAILED as "source page count unknown (no
reader could open it)" although MuPDF and Ghostscript read it. `pdfrepair.flatten_page_tree` now
re-hangs every page off the root node (inherited attributes written onto the pages, nothing else
changed) before any other pass opens the file, audited for page count, byte-identical content
streams, annotations and outline items. The note says `page tree flattened`.

### Fixed — a source text layer that never read its own pages no longer fails the file

A 44-page body shop manual was scanned upside down and stored with `/Rotate 180`; the scanner's OCR
read the stored image, so its layer is gibberish ("JeduInq aql lo acepns"). A correct new layer
scored word recall 0.00 against it and the file was FAILED. Before failing on low recall, the audit
now reads the sampled source pages afresh as a viewer shows them, and accepts the file only when the
old layer matches under 0.2 of what the pages show and the new one at least 0.5 (here 0.00 and
0.95). A real loss, or a book read with the wrong language, still fails.

### Fixed — ocrmypdf's "invalid output" over an image it never touched

ocrmypdf exits 4 when any stream of its output fails to decode, including images it passed through.
A 413-page service highlights scan has two JPEG 2000 covers that Pillow's OpenJPEG rejects while
MuPDF and Ghostscript draw them whole, so the file was FAILED. Exit 4 is now accepted when every
stream ocrmypdf rejects is byte-identical to a source stream that fails the same check, and the page
contents parse with no qpdf warnings; anything else still fails. Exit 4 is also no longer retried:
the same file gets the same verdict, and three OCR passes of the 413 pages bought nothing.

### Fixed — `--replace-text` strips a text stub that shows only blanks

Some scan-to-PDF tools leave a fill-mode text object on every page that shows nothing but spaces
(`BT /F0 12 Tf ( ) Tj ... ET`, after the scan image). `--skip-text` counts it as text, so OCR skipped
those pages, and since it was neither Tr 3 nor under the scan, `--replace-text` kept it too. Measured:
a 124-page AW4 overhaul manual, 111 pages so, came back with text on 13. A text object whose every
show operator draws only space, tab, CR, LF or no-break space in a simple font (no Type0/Type3, no
`/Differences` remapping those codes) now counts as drawing nothing; with this all 124 pages are OCR'd.
The render check before and after still applies.

### Fixed — the space fix no longer gives up on a null in a page's content array

A `/Contents` array can hold null (a reference to an object that does not exist; it draws
nothing). The space fix's content fingerprint read every entry as a stream, raised, and the file
was passed through with all its boxes: a 3,161-page Toyota repair manual, 1,242 faulty fonts, over
three nulls on one page ("space-fix scan skipped: AttributeError"). Nulls are now skipped, as the
repair and lossless fingerprints already did.

### Fixed — no re-save of a file whose every page already has text

A file with vector pages is OCR'd with `--skip-text`, which skips any page that carries text. When
every page carries some (a heading and a page number is enough) that run adds nothing, but the file
was still re-saved and reported `re-ocr` -- and again on every later pass, because `has_text` (40
characters on 80% of pages) never says yes to it. Measured: an 18-page relay-location diagram set,
4-77 characters a page, came back with new bytes and no new text.

- The keep-the-original lane now checks every page for text before OCR'ing a file with vector pages,
  stopping at the first page without; if there is none, the file is kept as it is and reported
  `kept existing`. `--dry-run` predicts the same.

### Fixed — a deeply nested PDF is no longer called corrupt

The render probe wrote its image beside the PDF (`_probe_<name>.png`). Past Windows' 260-character
path limit Ghostscript could not write it, the probe failed, and a good file was reported "born-digital
PDF is corrupt (repairable)" -- in place it was then skipped, to `--dest` it was needlessly rewritten.
Measured on one manual: exactly the 143 files whose probe path was 260-270 characters long, all of
which render. The probe now writes into its own short temp folder.

### Fixed — `--in-place` really decrypts a file it leaves otherwise untouched

Decryption only rebinds the copy the run reads. On the in-place lanes that write nothing (a
born-digital file under the lossless floor, an OCR-only file that already had text) the encrypted
original stayed on disk while the row said "decrypted: owner permission flags dropped". Measured on
one Toyota GSIC manual: 929 of 3,888 PDFs still encrypted after a pass that reported all decrypted.

- A decrypted source now counts as "the source we hold is not the bytes on disk", the same flag a
  removed stamp or a box-space fix sets, so it forces the audited in-place write. Page content is
  untouched; the row now says "rewritten in place".

### Fixed — combine no longer refuses a manual over one malformed link

A link annotation whose action is not a usable action -- an array where a dictionary belongs, or a
dictionary with no `/S` -- made pypdf's merge raise (`'ArrayObject' object has no attribute 'get'`,
then `KeyError: '/S'`) while it collected the page's links, and `combine_manual.py` refused the whole
manual. Measured on a Toyota Corolla CD that keeps every page as a PDF of its own: one page of a
658-page supplement carried both kinds, and the supplement could not be joined at all.

- `merge_source` checks each part before it is merged. A part with such links is merged from an
  in-memory copy with those actions removed; the file on disk is untouched, and the link's area
  does nothing, as it already did in every viewer. Page count and content are unchanged, so the
  merge's page guard still holds. The run names each part and how many actions it dropped.

### Fixed — combine keeps a part's own bookmarks, under that part

A Toyota Japan CD chapter file carries the whole disc menu as its outline: the other chapters
as `/GoToR` links to other files, and its own procedures, two and three levels down, as `/GoToR`
links naming the file itself. Measured on the 1970 Crown MS50 book (27 parts, 1,138 own
entries), `--plan` combining kept 16, and those landed wrong: at the root of the combined book,
and in one case under the previous chapter's entry.

- `part_outline` reads the raw outline items. pypdf resolves no `/GoToR`, so a `/GoToR` naming
  the part itself is now followed to its page; one naming any other file is still left out.
- Depths count only the kept entries above, so an entry whose menu ancestors were dropped hangs
  under the nearest kept one instead of looking for a parent that is not there.
- An outline level no longer finds a parent left over from an earlier part.
- A part whose own outline is one root on its first page, its title again, has its children
  placed straight under the part's entry. The same book now carries 1,159 bookmarks, nested as
  the disc nests them.

### Changed — yomitoku runs on Python 3.14

Every YomiToku since 0.5.2 declares Python `<3.14`, so it needed a separate 3.13 environment from
the rest of the tool. The cap is a declaration raised by hand one release at a time (`<3.13` in
0.5.2, `<3.14` in 0.10.2), not a breakage: all 19 of its dependencies ship 3.14 wheels for
Windows, and the yomitoku tests pass on 3.14.4 — on the CPU and on a GTX 1060 through the `cu126`
torch build, which still carries Pascal (`sm_61`).

It now installs past the declaration with `--no-deps --ignore-requires-python`, after its
dependencies from the new `requirements-yomitoku.txt`. That list leaves out two of them:
`pypdfium2`, pinned `==4.30.0` by YomiToku against ocrmypdf 17.13's `>=5` (on any Python — it only
opens PDFs, and the plugin hands it images), and `onnxruntime`, which would overwrite a paddle
venv's `onnxruntime-directml`. The `yomitoku` extra is gone: on 3.14 it installed nothing, and
an extra cannot carry those flags.

### Fixed — a stamp written as one line over a scan is found, words and all

ManualsLib downloads carry `Downloaded from www.Manualslib.com manuals search engine` at the
foot of every page, drawn as separate operators over the scan. Measured on four such books
(Subaru 360 ×3, a Daihatsu Hijet; 16–268 pages): all were reported clean. The stamp's own words
put 36 characters on the link's line against the crowding guard's 16, so the link read as a URL
inside a sentence.

Raising the 16 was measured unsafe. The link-like lines repeating on the first pages of 50,000
archive PDFs put publishers' own lines all through 16–60: a shock-absorber catalogue's country
sites, a distributor's address footer, a manual publisher's catalogue, an oil maker's datasheet.
What does separate them is that every one sits on a page of visible type. A marker now also
counts as alone when its line is the **only visible text on a page that paints an image**. The
walker tracks the text render mode for this, so an OCR layer (`Tr` 3/7) is not text a reader
sees. The image condition is required: without it, a page holding nothing but a typeset address
line qualifies too, which is the existing Motul test.

Companions were judged origin to origin, so the words either side of the link (origins 0.098 and
0.122 of the page away, ends touching it) were not "beside" it. Removal would have taken the link
and left `Downloaded from manuals search engine`. On the stamp's own line, `beside` is now the gap
between one run's end and the next one's start, in detection and removal alike.

Not removed: the link's underline (a stroked path, and only text and `Do` operators are ever
deleted) and the page's `/Link` annotation (the audit holds annotation counts).

The same holds turned a quarter. The Hijet carries the stamp up the edge of its five landscape
pages, and three rules assumed a horizontal line. `beside` now measures the gap along a column
as well. `_sole_line` accepts a column of visible text. The render audit's consistency check
("one stamp cannot leave two different holes") now compares only pages whose stamp operators
sat in the same place, so a correctly cleaned turned page no longer refuses the file. Its
containment check still holds every page's changed ink to where the deleted operators drew.

### Changed — yomitoku OCRs one file at a time across the pool; everything else stays parallel

Each ocrmypdf call loads its own YomiToku model onto the GPU. On an 8 GB card, 3 workers OCR'ing
at once spilled ~1.1 GB to shared memory and ran ~5 s/page combined, against 2.6 s/page for one.
`--workers 1` avoided that but serialised the CPU stages too: on 386-page manuals the page
classifier alone took ~5 s/page on one core before the GPU saw a page. The pool now shares a
lock held only around the yomitoku ocrmypdf call, so render, classify, JBIG2 and the audit run
on every worker. Other engines are unaffected.

### Fixed — `--replace-text` strips a text layer drawn under a full-page scan image

ABBYY FineReader Engine 11 stores its layer as plain fill-mode text, then paints an opaque
full-page image over it. Only invisible (Tr 3) text was recognised, so nothing was stripped and
the new layer was audited against the old one: an 84-page Japanese manual (83 pages in this
form) was refused for word recall 0.36. Text covered by an unmasked, unclipped image that spans
the whole MediaBox is now removed; text drawn after the image, or under a masked, clipped,
restyled or partial image, is kept, and the render-compare backstop still applies.

### Added — `--ocr-engine yomitoku`: a Japanese-only engine that reads more than paddle

`ocrmypdf_yomitoku.py` runs [YomiToku](https://github.com/kotaro-kinoshita/yomitoku) as an
OCRmyPDF plugin, alongside the paddle one. Measured on 16 pages of 1998–2002 Japanese service,
diagnosis, body-repair and wiring manuals, against 354 strings read off the page images by eye:
343 found verbatim, against 307 for paddle and 209 for NDLOCR-Lite, at 1.3 s a page on CUDA
against paddle's 3.6 on DirectML. Paddle's misses are dominated by simplified-Chinese forms in
Japanese words (交换, 電压, 基準值); YomiToku's by single-kana slips (サプ for サブ).

YomiToku garbles a page printed sideways — a connector table read 28 of 40 as it lies — so a
page whose text reads at least half vertical is also read turned a quarter each way, and a turned
reading 1.25× as confident replaces it: that table then reads 40 of 40. Upright pages measured
0–3% vertical and never pay for the extra reads.

No recognition-score cut, unlike paddle: correctly read lines scored as low as 0.23.

YomiToku is licensed CC BY-NC-SA 4.0 — non-commercial use only. It is an optional dependency,
installed as `requirements-yomitoku.txt` describes (see above: a plain `pip install yomitoku` on
Python 3.14 gets 0.4.1, which the plugin refuses to load).

### Fixed — paddle no longer drops vertical lines it turns the wrong way up, or reads table rules as text

The check that picks which way up a vertical line reads (added for turned wiring-diagram
labels) is sometimes wrong on real tategaki. A line it gets wrong is not misread but
**dropped**: read upside down it scores under the 0.5 cut. Measured on a Japanese diagnosis
table, the column header "ライン圧ソレノイド" read "メハく" at 0.26 and vanished, where it reads
0.84 the way it was cropped. Both views are now recognised, and a line whose chosen side
falls under the cut while the other side clears it takes the other side. A line whose
chosen side already clears the cut keeps its reading.

Ruled and dotted lines in tables were read as text: "wwwwww" along table rules, "………" and
"____" leaders. On one diagnosis table page that came to ~490 characters of junk. A level
line at least twice as long as it is thick, and thinner than half the page's median line
thickness, is now dropped. Measured on 15 pages of 200 dpi Japanese service and diagnosis
scans: 178 such lines at 0.21-0.48 of the median, the thinnest real text at 0.61.

### Fixed — a paddle page read across a GPU reset no longer ships empty

A GPU driver reset does not always fail the call it happens during. Measured in a test-suite
run, a page read across an NVIDIA reset (System log event 153 in the same second) came back
with no text and no error. The file was reported as OCR'd with an empty layer, and only the
*next* call raised 887A0006 ("The GPU will not respond to more commands"). After each GPU
page the plugin now runs one tiny inference on every model session the engine loaded. If
any of them fails, the page is treated like a GPU fault: it is retried on a fresh engine,
then on the CPU. That costs ~73 ms a page on a GTX 1060. A session onnxruntime quietly built
on the CPU after a reset ("Falling back to CPUExecutionProvider") reads correctly and is
trusted as it is.

### Changed — Python 3.11 is now the minimum

ocrmypdf 17 requires 3.11, so on 3.10 pip quietly installed ocrmypdf 16.13 instead. That
older version writes a text layer that pypdf reads back double-spaced ("Scan  page  1"),
which failed two `--replace-text` tests in the 3.10 CI job: they look for the phrase
"Scan page". 3.10 also reaches end of life in October 2026. With it gone, `tomllib` is
always available, so the "needs 3.11+" fallback for `--config` and its test skips are
removed too.

### Fixed — paddle labels reading top to bottom sat beside the label on ocrmypdf 17.13

ocrmypdf 17.13.0 fixed two renderer quirks that the paddle plugin had been bending its
boxes to cancel: a turned word squeezed into the line's thickness, and a top-to-bottom line
laid one thickness left of its box. With both fixed upstream, the plugin's correction moved
the text one thickness *right*. Measured on a drawn label with ink at x 410-417 pt, the
layer sat at 419-428. The plugin now passes the label's own box, and ocrmypdf 17.13 is the
minimum. The layout test now reads glyph positions from the rendered PDF instead of the
plugin's boxes, so a future renderer change shows up there.

### Fixed — `--ocr-engine paddle` reads text turned a quarter, and lays it on the label

Labels running up or down a diagram -- wire colours and notes beside the wires of a wiring
diagram -- were mostly lost. Measured on a Japanese wiring diagram, four "(セダン)" labels each
starting with a "BrY" wire colour: the text layer held two, one read upside down as "(5.64)",
both as 5x7 pt boxes beside the label, and no "BrY". Four causes, each fixed:

- **Read upside down.** RapidOCR turns a tall crop counter-clockwise and only turns it back when
  the direction classifier is over 90% sure; on a small label it was 0.866 or less, and the
  upside-down reading scored *higher* than the right one, so no score could catch it. A tall
  crop is now classified both ways up and read whichever way looks more upright.
- **Not found.** The detector, trained on level text, found two of the four labels, cut short.
  Each page is now also detected turned a quarter clockwise, where such labels are level text,
  and the lines found there are merged in -- only if at least 0.6 of the page's line height
  thick (real labels measured 0.63-0.89, columns of connector pin cells read sideways as one
  "line" 0.24-0.56), and never over a confident upright reading they do not contain. On five
  non-diagram pages it found nothing to add. It costs a detection pass: 7-14 s a page on a
  GTX 1060, against 9-29 s for the upright pass.
- **Dropped.** A label read upside down scored low and the engine discarded it, box and all,
  before it could be re-read; the score cut now applies after the re-read.
- **Misplaced in the layer.** Every tall line was laid as reading top to bottom, and OCRmyPDF's
  renderer stretches a word to its box's *page* width and turns a line about its top-left
  corner: a 35 pt label's text covered 9 pt of it, and a top-to-bottom label sat one thickness
  to its left. Lines now carry their real direction, and the plugin compensates for both.

The turned pass detects on the page shrunk within `Global.max_side_len`, as the engine's own call
does, and crops from the full page: detecting a 9652x6785 scan at full size ran the GPU out of
memory (DirectML 8007000E) and failed the whole manual.

### Fixed — `--replace-text` replaces a layer this tool wrote itself

OCRmyPDF stores its text layer in a Form XObject (`q /OCR-... Do Q`), and only invisible text in
the page's own content stream was dropped. Re-run on its own output, every page reported "had
text, OCR skipped" and the old layer shipped. A Form that draws nothing but invisible (Tr 3)
glyphs is now dropped too, and pruned from the page's resources; a Form that paints anything is
kept, and the existing render comparison still guards every rewrite.

### Fixed — one GPU fault no longer fails the whole file (`--ocr-engine paddle`)

A fault inside onnxruntime on one page -- measured on DirectML, a 69-page manual of 600-800 dpi
scans failed three runs out of three with "The GPU will not respond to more commands"
(887A0006, the driver logging resets) -- failed the file. The page is now retried on a fresh
engine, and if that faults too, read on the CPU. Any other error still fails the page.

### Fixed — an OCR failure's reason keeps the end of a long message

The report kept the first 200 characters of ocrmypdf's last stderr line. DirectML's message
starts with a source path in Microsoft's build tree and ends with the cause, so the report named
a file and no cause. A long line now keeps both ends.

### Fixed — the paddle engine's memory no longer grows with the book

One RapidOCR engine's memory only ever grew: measured on DirectML (GTX 1060), ~5.8 GB after the
first 300 dpi page, then +120 MB for each page of a new size, never returned -- with
onnxruntime's CPU arena off (as RapidOCR ships it) and with its memory-pattern optimisation off
alike. OCRmyPDF's process reached 36.9 GB on a 432-page manual, leaving 1.4 GB of 47.9 free, and
~490 MB a page on high-resolution scans. The plugin now rebuilds its engine every 10 pages:
dropping it returns everything (6.9 -> 0.8 GB), a rebuild takes ~2 s (about 1.5% of ten pages),
and a 1,071-page manual ran with at least 34 GB free throughout. On a GPU, building, calling and
tearing down the engine all hold the one GPU lock: with only the call locked, DirectML crashed
(0xC0000005) after ~100 rebuilds, a session created or destroyed while another page was mid-call.

### Added — `combine_manual.py --plan`, `--output`, `--ocr-engine`

`--plan plan.csv` gives the page order and every bookmark title explicitly, for a set whose file
names carry neither: a seller's export of a scanned Japanese manual numbered its files and its
subfolders in two separate series, and its names were Japanese where the readers wanted English.
A row can take only some pages of a file, place a bookmark with no page of its own (`0`, `prev`),
or name pages deliberately left out (`-`); a plan that leaves any page unaccounted for, claims one
twice, or splits a folder is refused before anything is written. `--output` writes the result
elsewhere; `--ocr-engine` is passed to the compress step. Written for a 27-book dealer CD.

### Added — `--replace-text` (and `combine_manual.py --replace-text`)

Drops the invisible (Tr 3) text layer a scan already carries, so every page is OCR'd afresh,
instead of keeping or carrying that layer. For a set whose old OCR is the worse one: measured on
a 432-page Japanese service manual from a dealer CD, the old engine's layer read kanji as Latin
noise on a sixth of its pages and was missing from 54; on a 26-page part the new layer reads
Japanese on 26 pages against 16. Only text objects whose every glyph is invisible are removed,
and the file fails rather than ship if a sampled page renders differently without them.

### Fixed — a scan stored as a stencil mask fails no more under `--ocr-engine paddle`

A page whose only image is an `/ImageMask` stencil reads as 0 dpi to ocrmypdf, and with an
engine that hands it an OCR tree it builds the text layer at that dpi: `ZeroDivisionError`, the
whole file FAILED. Measured on the same CD, whose pages had been re-saved by Illustrator — 53 of
432 pages in one book, 19-22 in three others. Such a file is now OCR'd from the tool's own
native-resolution render and the text grafted onto the untouched original, the route already
taken for pages ocrmypdf would rasterise too large.

### Fixed — a run with a FAILED file exits 1

It exited 0 whatever happened, so a caller that reads only the exit status — `combine_manual.py`
among them — reported success over a file that had been left untouched.

### Fixed — `--outline tree` keeps each part's own bookmarks under the part

A part that brought its own outline had it filed at the root by the merge, beside the file
entries, so the tree lost the structure it was asked to keep. Measured on a 2024 Subaru WRX set
of 10 chapter PDFs: 84 of their top-level bookmarks landed beside the 10 file entries (94 at the
top), and a GR Corolla set's 625 document bookmarks beside its 11 files. Each part's outline now
hangs under the part's own entry, levels shifted below it, pages offset by where the merge put
the part; the run's read-back counts both and warns if they differ. Parts without an outline, and
the default `--outline sections`, are unchanged.

### Fixed — a stamp's companion line is taken only from beside the stamp

A line qualified as a stamp's companion by sitting next to it on the first sampled pages, and was
then removed wherever its text appeared. Measured on a 42,638-page RAV4 printout: body text
"Result" sat within reach of the footer stamp on pages 1 and 2, and its removal took a real
"Result" out of page 7,753 — the audit refused the file, so the stamp stayed on every page. A
companion must now also sit beside the stamp on six pages spread through the book, and on each
page it is removed only where it sits beside a stamp occurrence, in the same reading direction.

### Added — `combine_manual.py --outline tree`

With `--recursive`, bookmarks every folder at every depth and every file by its name, nested,
instead of one bookmark per top folder. For an export of one PDF per document — a Lexus IS350 TIS
export of 3,456 documents — the folder and file names are the only structure there is. The
finished file is read back and the run reports how many outline items it carries.

### Fixed — non-ASCII text no longer crashes the stage tools on a Windows console

`pdfwatermark.py`, `pdfspaces.py`, `pdffonts.py` and `combine_manual.py` write UTF-8 to stdout.
A RAV4 printout's mis-encoded "(c)" in a removal report raised in a cp1252 console AFTER the file
was written, and the run exited 1 as if it had failed. Same guard `pdflinks.py` already had.

### Changed — born-digital PDFs are optimised in every way: duplicate images merged, images JPEG'd

A browser "Print to PDF" of a web manual is born-digital — real text, never rasterised — yet its
bulk is illustrations: cairo decodes each website JPEG and stores it back as lossless 8-bit Flate
RGB, and embeds an illustration afresh every time it is placed. Measured on a 252 MB, 1,941-page
Acura RDX chapter: 240 MB was such images, 22.2 MB of them exact duplicates. The lossless lane
could not touch them (the source scored 2.7% and was discarded), and nothing lossless does much:
exact PNG predictors reach 92%, and JPEG 2000 reversible is *bigger*. Not one RGB image was
exactly neutral, so "store the grey ones as grey" is not lossless either.

- **Duplicate images are merged** in the born-digital rewrite, by default. Exact: the kept object
  has the same bytes and dictionary as each one it replaces.
- **Losslessly stored images are re-encoded as JPEG q85, by default.** These are diagrams, not
  photographs. 8-bit gray/RGB images only. Masks, indexed/CMYK images, anything already in an image codec, tiny
  images and any image whose JPEG is not 10% smaller stay as they are, and each JPEG must decode
  back within 30 dB PSNR of the original. The guard compares image geometry instead of image
  bytes, and the report's `reason` is `images recompressed`, never `lossless rewrite`. Born-digital
  files are still never rasterised, but no longer described as left untouched.
- **One option instead of seven: `--born-digital copy|lossless|full|max`** (default `full`).
  `copy` replaces `--no-lossless`; `lossless` stops before the JPEG step; `max` replaces
  `--lossless-zopfli`. **Removed:** `--no-lossless`, `--lossless-zopfli`, `--lossless-keep-xmp`
  (private XMP is always dropped from `lossless` up), `--lossless-min-savings` (fixed at 3%).
  **Renamed:** `--lossless-min-mb` → `--born-digital-min-mb`. A config file still naming a removed
  key gets a warning and the key is ignored — so an old `no_lossless = true` no longer applies;
  write `born_digital = "copy"`.

On that chapter, with the defaults: **240.7 → 67.0 MB (−72%) in 46 s**; 2,086 images re-encoded, 262
duplicates merged; the 30 images the PSNR floor turned away were all small text-heavy charts. An
independent comparison found every page's text, all 7,760 link annotations and all 100 bookmarks
identical to the source.

### Fixed — a stamp written up the margin is found, and a header beside it is never taken

A stamp drawn bottom-to-top in a page margin was judged against the text on the baseline where
it happens to start. Measured on a Toyota A442F repair manual stamped `WWW.ALL-TRANS.BY` up the
top-left margin of all 142 pages: the running header starts on that baseline, so the stamp
looked crowded and the file was reported clean — as were three more books from the same site,
while 30 others, with no header at that height, were cleaned. A vertical run is now judged
against its own column. The first version of the fix then made a constant running header 0.047
from the stamp its "companion" and deleted it from every page of a test file, so a companion
must now read the same way as the stamp: a stamping tool writes its block in one direction.

### Changed — a file whose OCR fails is FAILED, not shipped without a text layer

When OCR produced no text layer, the file was still written — compressed, or its original images
copied — and counted as processed. Measured on a 138-page Japanese manual whose OCR engine crashed
on every try: the run reported "processed 1 ... failed 0" and only the `ocr` column said `failed`.
Now the file fails and nothing is written for it; the row gives the cause, with the exit code
translated (`exit 3221225477` is `0xc0000005`, an access violation inside the OCR engine), and the
options: `--retry-failed`, `--ocr-engine tesseract` when the paddle engine failed, or `--no-ocr`.
Along the way, a compressed file on which no page needed OCR (every page vector, or carrying its
own text layer) no longer reports its OCR as `failed`: the state started there and was never
cleared on that path.

### Added — `--paddle-dpi`: read pages at a lower resolution with the paddle engine

Pages reached PaddleOCR at native resolution: on a 600 dpi scan ~22 s a page on a GTX 1060, with its
6 GB full. `--paddle-dpi 300` reads them at 300 dpi (12–18 s a page) and maps each line back onto
the full-size page, for a small measured loss (Japanese recall 0.805 against 0.819, the same 25 of
28 hand-checked diagram labels). The default stays native. It is also a plugin option, so
`ocrmypdf --plugin ocrmypdf_paddle.py --paddle-dpi 300` works on its own.

### Added — `--ocr-engine paddle`: PaddleOCR PP-OCRv6 as a second OCR engine

Tesseract reads scanned Japanese poorly. Measured on two Japanese wiring manuals against text read
off the page images by eye, PP-OCRv6 (medium) found 25 of 28 diagram labels with 3 wrong Japanese
characters, where Tesseract found 14 with 13 and the files' own ABBYY layers 19 with 45; on two
explanation pages it read 57 of 63 printed lines exactly, against Tesseract's 46. It ships as
`ocrmypdf_paddle.py`, an ordinary OCRmyPDF plugin that runs the PaddleOCR models through RapidOCR
on onnxruntime (PaddlePaddle has no wheel for current Python), so no other stage changes. The
plugin sets a text angle on vertical lines: without one, OCRmyPDF's renderer drops a line whose
box does not fit its text, and vertical Japanese would silently vanish from the layer. A file in
a language the model does not read (Cyrillic) stays on Tesseract and the note says so; a GPU is
used when the installed onnxruntime offers one (~12 s a page on a GTX 1060 against ~75 s on the
CPU, same text). Optional: `pip install rapidocr onnxruntime`, checked at startup through the
ocrmypdf the tool will actually run.

### Fixed — a scan's own OCR layer is carried onto its compressed pages, not re-OCR'd

A scan that a desktop OCR engine had already made searchable was re-OCR'd by Tesseract on the
compress path, because the graft replaces each page's content stream and the engine's text lives
in it. The audit then refused the file whenever Tesseract read worse than the engine. Measured on
a 138-page, 89 MB Japanese wiring manual made searchable by ABBYY FineReader: word recall 0.20,
FAILED, original kept. Now a page whose text is separable — every glyph it shows is invisible
(`Tr 3`), and no Form it draws holds text of its own — has that text lifted out before the swap
and drawn back over the compressed image, scaled from the source page's box to the new one. That
manual now compresses to 5.3 MB (6%) with its ABBYY text intact on all 137 pages that had any,
and only the one page without a layer is sent to OCR. Rotated or cropped pages, Type 3 fonts,
visible text and stamp-only layers keep the old path. `--no-ocr` also keeps the layer now, where
it used to drop it and fail the audit.

### Added — `pdffonts.py`: per-page subsets of one TrueType face merged back into one font

A producer that embeds a fresh subset of the same face on every page spends most of the file on
fonts: measured on a 1,449-page chapter, 733 simple TrueType fonts from 4 faces were 18.3 MB of
29.3 MB. New `pdffonts.py` merges each face's subsets (29.3 → 11.1 MB there) and keeps the result
only if the file shrank, every page's extracted text is identical and a spread of pages renders
pixel-identical. It runs in the main pass on the source, after the box-space fix and under the
same contract (only what is read is rebound, a rewrite forces the write on the byte-copy lanes, a
failure leaves the source as it was); `--no-merge-fonts` opts out. Two traps are pinned by tests:
the subsets name only the glyph slots they fill, so merging by name appended duplicates past glyph
ID 255 (which the Mac format-0 cmap cannot hold) — the merge is by glyph ID; and fontTools writes a
cmap subtable that was never decoded back from its original bytes, so the merged font silently kept
one member's codes and every quote mark drawn through another member vanished — the render audit
caught it before anything was written.

### Added — `pdfwatermark.py --strip-line`: remove lines the caller names

For additions no detector can recognise because they carry no marker: a printout service's running
header and its "Courtesy of …" credit lines, measured on a 23,970-page manual. Only whole displayed
lines are ever removed (a baseline whose entire text matches a rule, one or more copies), optionally
within `--band top:F` / `bottom:F`, through the existing operator-level removal. The audit re-derives
from the source's own runs that each removed line matches a rule and that no run was left standing
on a removed baseline — a test showed that without it a mislabelled body line passed every other
check — then compares every touched page's text and a rendered sample, where any changed pixel
outside the removed lines fails the file. `--band-graphics` removes the vector frame such a header
leaves behind (paths wholly inside the band, never one reaching the side margins or a clip).

### Changed — the text walker advances the text position

`_walk` now moves the text position by each string's advance (font `/Widths`, or a Type0
descendant's `/W`/`/DW`, plus `Tc`, `Tw`, `Tz` and `TJ` offsets), and each run records where it
ends. Before, every piece after the first in one `BT` block was reported at the block's start:
measured, a header's last piece ended 1.5 pt past where its line was thought to end.

### Added — box-shaped spaces fixed on the way in (on by default)

Some converters subset their TrueType fonts at `/FirstChar 37`, so every literal space maps to
`.notdef` and a strict viewer draws a box at each word gap — measured in 4,991 of 21,524 files of
one make's tree. New `pdfspaces.py` routes code 32 to the font's own empty glyph 32 (three edits
per font, one byte of font data, no layout change) and audits its rewrite: page count, every
content stream byte-identical, font count, none still faulty. It runs on the source right after
de-watermarking, so the born-digital and in-place lanes, which copy bytes and are where these
files live, ship the fix too; a rewrite forces the write there as a removed stamp does.
`--no-fix-spaces` opts out. Fonts inside Form XObjects are covered.

### Added — cross-file links are rewritten so a browser can follow them (on by default)

These manuals navigate file-to-file through `/GoToR` ("go to a remote file") and `/Launch`
actions, and **no browser follows either one** — Chrome's PDFium ignores them and Firefox's
pdf.js won't follow them to a local file, both deliberately. A contents page built entirely from
them looks perfectly normal and does nothing. New `pdflinks.py` rewrites them to the relative
`/URI` a browser does follow, with `#page=N`; `--no-fix-links` opts out.

It runs as the last stage on the shipped file, which is deliberate and was the one thing easy to
get wrong: `_compress_one` has eight ways out, and the files that carry these links almost all
leave through the **born-digital** ones — copied untouched or losslessly rewritten, never near
the raster pipeline. Wired into the compress path alone this would have been a no-op on exactly
the files that need it. Consequences: an in-place file that needed no compression no longer
reports `unchanged; left in place` when its links did change, and its reported size is the new
one.

Handled, each because it silently broke something in the wild: the `/Outlines` tree as well as
page `/Annots` (they are separate objects, so fixing only annotations leaves the sidebar menu
dead beside a working page); symbolic destinations (`/D (E.B0010439)`) resolved through the
target's own name tree, since a URL fragment cannot carry a name and without this every such
link lands on page 1 of a 400-page section; filename **case** read off the real directory listing,
because these were authored on Windows where `FWD.pdf` opens `fwd.pdf` and the URL then 404s on
a Linux origin; `<code>-<description>.pdf` renames where the links still say `GI.pdf`; and page
numbers clamped into the target's length, since `#page=7` of 6 makes Chrome drop the fragment and
open page 1. Internal `/GoTo` and existing `/URI` are untouched, so a re-run is a no-op.

**A target that is not beside the linking file is left as `/GoToR` and counted** — the tree is
never searched for a same-named file. That is measured, not cautious: sampling 1,200 of a
347,821-file archive (31 files carrying such links, 370 links), 273 resolved as plain siblings
and 2 at the relative path the link itself gives, while walking up the tree added **0 correct
resolutions and 5 links into another car's manual**. On one brand's tree the walk produced 767
unique hits of which all 767 were cross-model — a 2001 Prius EWD's
`../../../../ewdsourc/2001/01priuse/electric/parts.pdf` resolving into the 2000 Land Cruiser
EWD. Under one brand, `gi.pdf` names 436 different files, and only 0.1% of files have a
same-named rival in their *own* folder against 88.8% one level up. A "96% of non-sibling links
resolve to a unique file" figure is a **uniqueness** rate, not a correctness rate. No audit can
recover from this — a wrong-car link points at a file that really exists — so the only defence
is refusing to guess.

Everything that *is* written gets verified before it replaces anything: the result must open,
keep every page and every link, and every URL must resolve **case-sensitively** against the real
directory listing with its `#page=` inside the target's page count. Any failure leaves the file
byte-identical and reports the reason on its row rather than failing the file — the output is
already audited and correct, it simply still has the links it arrived with.

Two new report columns, `links fixed` and `links left`, blank (not `0`) on a file that has no
such links at all — a `0` there would mean "has them, fixed none", which is a much more
interesting file. `--dry-run` predicts both without writing. `pdflinks.py` also runs standalone.

Fixed while porting the logic: `'/D' in <pikepdf.Array>` raises `TypeError`, and inside a
`try/except Exception` that discarded the **entire target file's** name tree — every symbolic
destination in it silently unresolved and every link to it written with no `#page=` at all. The
type is now tested instead of `hasattr(dest, 'get')`, which an Array answers `True` to.

### Changed — an encrypted PDF is now decrypted and re-stored, not refused (521 MB freed, 3,934 files)

The lossless lane used to `return` the moment `is_encrypted` was true. The stated reason was that
re-saving would change the encryption — true, but it made the wrong trade: **none of these files
were actually locked.** Measured across the archive's encrypted PDFs (Toyota/Lexus/Subaru/Nissan
service manuals, RC4-128 R3/V2 from Acrobat Distiller 4.05), every single one opens with an
**empty user password**. The encryption carries only owner permission flags — `extract` off,
`modify_*` off, printing allowed. It was never keeping anyone out; it was costing us the file.

The lane now opens such a file (`_LOSSLESS_PASSWORDS = ('', 'vector')`) and saves it **decrypted**,
dropping the permission flags. That is a deliberate semantic change and the only thing in this
lane that is not faithful to the source's container, so every affected file says so in its note
and in the report's `note` column. Page content is untouched and still fully verified — dropping
a permission flag cannot change what a page draws.

**The size bar does not apply to a decrypted file.** This mattered more than the plumbing: on a
26-file measurement the median encrypted file came back only 3.6% smaller and 11 of 26 fell under
the 3% `--lossless-min-savings` default, so on bytes alone half the archive would have stayed
encrypted over a rounding error. For a file that shed its encryption the bar becomes *not bigger
than the source* — shedding the encryption is the win.

A genuinely locked file (no known password) now reports `encrypted: none of the known passwords
fit` instead of `baseline unreadable`. Both used to fail the fingerprint identically, and calling
a locked file unreadable sends a reviewer hunting for damage that does not exist.

Archive result, both runs in place with `--no-ocr`:

| tree | files | before → after | saved | decrypted |
|---|---|---|---|---|
| `Japan\Lexus` | 13,752 | 1,893 → 1,693 MB | −200 MB (−10.6%) | 1,795 |
| Mazda + Mitsubishi + Nissan + Subaru (468 folders) | 2,908 | 2,457 → 2,136 MB | −321 MB (−13.1%) | 2,139 |

Zero damaged originals across both. Yield is *per producer*, not per size: Lexus is 13,392
born-digital files with a 60 KB median (part diagrams — little to win), while the four brands are
large vector manuals that came back 38–61% smaller individually.

Also fixed: a fractional `--lossless-min-mb` printed as `0.09 MB is under the 0 MB lossless
floor`, which reads as a broken comparison rather than a rounded label. Integer floors still
render as `5 MB`.

### Added — born-digital PDFs are re-stored losslessly instead of just copied (−62% on a 513 MB manual)

A born-digital (vector/text) PDF must never be rasterised, so this tool's whole compression
pipeline was off-limits to it and it was copied out byte-for-byte. That left real money on the
table: these files are big because of **how their bytes are stored**, not because of what they
draw, and storage can be changed without touching a single drawing operator.

Measured on `2020 WRX - WRX STI SERVICE MANUAL G1740BE.pdf` (537,575,830 bytes, 7,376 pages,
FrameMaker 7.2 → Acrobat Distiller 9, PDF 1.4, 489,674 loose objects):

| | size | time |
|---|---|---|
| copied, as before | 537.6 MB | — |
| Flate the unfiltered streams + `/ObjStm` + level-9 recompress + drop private XMP | **195.1 MB (−62%)** | 3.2 min |
| …plus `--lossless-zopfli` | ~172 MB | +23 min on 11 cores |

**Half that file — 254.6 MB of 537.6 — was XMP metadata stored with no filter at all.** That is
deliberate on Adobe's part, not a bug: XMP is meant to be locatable by scanning raw bytes for
`<?xpacket` in any file format, and it is whitespace-padded so a tool can rewrite it in place
without reflowing the file. Both properties die under compression. Sound for a file being
round-tripped between authoring tools; dead weight in a distributed archive. PDF 1.4 also
predates object streams, so 489,674 object headers sat uncompressed alongside it.

The XMP turned out to be **per-illustration, not per-document**: every drawing was authored in
Illustrator and placed into a FrameMaker book, and Distiller hung the source artwork's own XMP
off the marked-content property dictionary for that drawing (`Page /Resources /Properties
/MC0…`), 44% of it a base64-encoded JPEG *preview thumbnail* of the artwork. The
document-level packet is kept; only the `/Metadata` key is deleted from each carrier, never the
carrier dict, since page content streams name those dictionaries via `BDC`.

New flags: `--no-lossless`, `--lossless-keep-xmp`, `--lossless-zopfli`,
`--lossless-min-savings`. The lane is on by default; zopfli is opt-in and needs
`pip install zopfli` (the run now fails at startup if the flag is used without it, rather than
producing thousands of rows that quietly did less than asked). New `reason` value `lossless
rewrite` — the file is `compressed`, but with no page rendered and no image re-encoded.

**How much it wins depends on the producer, not the size.** The whole opportunity is whether
that authoring chain wrote its metadata compressed: the 513 MB Subaru manual (Distiller 9,
7,710 unfiltered packets) gives −62%, while a 236 MB Mitsubishi L200 manual (Distiller 6,
0 unfiltered, 10,235 already-compressed packets) gives −8%. An 8× spread between two
comparable manuals, which is why the lane is opportunistic and cheap to refuse.

**`--in-place` is supported.** It is the one place this path overwrites a born-digital
original, so the ordering is what makes it safe: fingerprint the source, write a temp file next
to it (same volume → atomic `os.replace`), verify the temp against that fingerprint, and only
then let it take the original's name. A failure at any step leaves the original byte-identical,
because nothing has been written over it yet. Rehearsed on a copy of the L200 manual: replaced
in 1.9 min, then re-fingerprinted from disk against values recorded before the overwrite —
3,818 pages, 11,349 annotations, 8,004 bookmarks, 4,056 content parts, 729,542,412 decoded
content bytes, all unchanged. A corrupt-but-repairable born-digital file still refuses in place,
since repairing changes page content rather than storage.

### Added (`--lossless-min-mb`) — and the measurement that says when to use it

A separate size floor for the lossless lane, defaulting to `--min-compress-mb`. The two cannot
share a knob because they price different risks: `--min-compress-mb` prices a **lossy re-encode
of every page**, the lossless floor only prices **churn on a file that is merely small**. Before
this, reaching small born-digital files meant lowering `--min-compress-mb`, which would also let
the raster path re-image any small file that read as a scan.

Two bands of this archive have now been swept in full; the third is a sample estimate:

| band | files | total | saving | cost to sweep |
|---|---|---|---|---|
| ≥ 50 MB | 127 | 17.0 GB | −29% (4.99 GB) — whole band | 27 min |
| 5–50 MB | 774 | 12.1 GB | −12% (1.49 GB) — whole band | 28 min |
| < 5 MB | 282,676 | 19.2 GB | ≈−12% (≈2.3 GB) — *300-file sample* | ~10 h |

**Samples mispredict this lane badly, in both directions, and the 5–50 MB band demonstrated
each in turn.** A metadata signature scan says "nothing here" — 0% unfiltered bytes, almost no
XMP — yet the band yielded 1.49 GB, entirely from object streams and level-9 recompression of
PDF 1.4 files. Then a 10-file rewrite sample projected **−36%**, and the real figure over all
774 files was **−12%**: a 3× miss, because the distribution is heavily skewed (median 14%, min
3%, max 94%) and 189 of 774 files had nothing to gain at all. Sweep a band, measure it, then
decide about the next one.

The sub-5 MB band is the largest pool and the worst value, and its cost is **I/O, not CPU**:
the archive drive ceilings at 28 files/s regardless of thread count (1, 6, 12, 24 threads all
land there) and 8.1 files/s end-to-end, so ~10 hours for ~2.3 GB — plus re-dating a quarter of
a million files, which for a hosted archive means re-uploading all of them.

### Fixed (`helpers/promote_lossless.py`) — a read-only original made promotion fail

26 of 585 promotions failed with `PermissionError: Access is denied`. Cause: those files are
mode 444 with the Windows `R` attribute, copied off a CD/DVD where every file carries it, and
`os.replace` onto a read-only target fails. The failures were clean — every one reported
`original untouched`, and they were — but 26 files would have been silently left behind in a
larger run. The flag is now cleared to write and **left cleared**: it is an artifact of the
medium the files came from, says nothing about the files, and only makes future replacements
fail. `--audit` also became optional, so a pass can be promoted on the run's own per-file
verification when an independent second opinion is not wanted.

Archive result across both swept bands: **688 files rewritten, 29.1 GB → 23.7 GB, 6.48 GB
reclaimed**, with all 901 originals re-read afterwards and byte-matching their outputs.

`--min-compress-mb` (default 5 MB) governs this lane as well. The lane sits before the raster
path's floor check and initially ignored it, which showed up as an existing test failing: a
2-page file under the floor was being rewritten in place. The floor is exactly where the user
already says "below this, don't bother" — a rewrite saves a percentage, so the absolute win on a
small file is tens of KB against rewriting (and, in place, churning) every born-digital file in
the archive.

#### Two XMP families, and the check that caught the second one

A first version handled only the 7,711 typed `/Type /Metadata` packets. Page count, annotation
count, bookmark count and per-page fingerprints **all matched** — and 9,898 further streams
(28.9 MB) had silently vanished with them: a second, untyped family of XMP describing placed
`.eps` artwork. What exposed it was the document-wide decoded-content total, which is why the
guard compares that and not only a page sample. The final content-keyed audit accounts for every
removed byte: 17,609 XMP packets and one obsolete linearization hint stream, nothing else.

The rewrite's output is discarded — and the original bytes copied instead — unless it beats
`--lossless-min-savings` **and** matches the source on page/annotation/bookmark/destination
counts, document-wide decoded content bytes and stream-part count, per-page content and XObject
fingerprints, and document info plus document XMP. XMP is compared as **parsed fields, not
bytes**: pikepdf renormalises the packet on save (3,555 → 1,461 bytes here, dropping only
whitespace padding), so a byte comparison would fail on every single file. If the baseline
cannot be captured from the source, the rewrite is **skipped, never treated as passed** — the
same trap the text-survival guard fell into on sources pypdf could not open.

Not preserved: Fast Web View. The source was linearized and the hint stream (~107 KB, a pure
index) is dropped. Relinearizing costs 6.1 MB and 6× the save time, and only matters for
byte-range streaming over HTTP.

#### `compress_streams=False` silently ate 80% of the zopfli win

Worth recording because the flag looks obviously correct. Zopfli shrank the manual's streams by
47.7 MB but the file by only 10.3 MB. Cause: `compress_streams=False` was set to stop qpdf
recompressing the zopfli bytes — but qpdf also *generates* `/ObjStm` and `/XRef`, and that flag
made it write them **raw, 45.2 MB instead of 7.5 MB**. The flag was never needed: qpdf compresses
only streams that are currently uncompressed, so `compress_streams=True` preserves zopfli output
exactly (measured 175.5 MB before and after) while still compressing the object streams.
`recompress_flate` is the opposite case — it re-Deflates already-compressed streams, worth ~8.7%
at level 9, so it is on when zopfli is off and off when zopfli is on.

### Added (`--from-list` can write to a `--dest` tree; `helpers/lossless_candidates.py`)

`--from-list` processed its files in place, and passing `--dest` alongside it was accepted and
then **silently ignored** — the flag went nowhere. `--from-list --dest DIR` now writes a mirror
tree under `DIR`, keyed off the listed paths' common base. Both modes are now real choices: in
place reclaims the space immediately and leaves no second copy to adopt, `--dest` keeps a large
opportunistic pass non-destructive so the results can be compared before anything is replaced.

`helpers/lossless_candidates.py` builds that list from run reports you already have: every
born-digital file was reported as such, so the rows are already the inventory. It selects
`reason = born digital` at or above a size floor (default 50 MB), de-duplicates by real path
across reports, drops paths no longer on disk, and writes them biggest-first. On this archive's
five reports: 289,368 born-digital rows → **127 unique files, 17.0 GB**.

### Removed (`helpers/combine_sections.py`, `helpers/find_split_manuals.py`)

Both were one-time tools for a job that is finished: the split USDM manuals have been
consolidated, so nothing is left to scan for or combine section-by-section. Their README
section and the 17 tests covering the delete-after-verify gates go with them. `combine_manual.py`
— which combines loose pages into one PDF and is what the Explorer right-click wrapper calls —
is unaffected, and the page-ordering work described below still applies to it.

The entries further down this file that describe those two scripts are left as written: they
record what was true when the work was done.

### Fixed (one huge manual was the whole run: 4h20m of 4h53m, at 12% CPU)

A 405-file batch took **293 minutes**, of which a single 2910-page manual
(`1st Gen Mazda3_Mazdaspeed3_Workshop_Manual.pdf`, 143 MB) was **~4h20m** — the other 404 files
finished in about half an hour. Measured during that tail: **12% CPU (~1.4 of 12 logical
cores)**, C: 99% idle, disk queue 0. Serial work, not I/O.

Both per-file stages were single-threaded. `_render_all` issued **one** Ghostscript call
(`-dFirstPage=1 -dLastPage=2910`, ~2h20m); `ocrmypdf` ran at `--jobs 1` for ~2h at 0.39 pages/s.

The dynamic budget meant to prevent exactly this already existed and never fired.
`_ocr_jobs_now()` divides cores by files in flight, but it is read **once**, immediately before
launching a subprocess that then runs for hours: that OCR started while ~50 files were still
queued, so `6 // 6` = 1, and `--jobs` cannot be changed on a running process. By the time one
file was left it would have returned 6, but nothing re-consults it. The report proves it — the
`jobs N` note is written only when N > 1 and no row carried it.

The budget is now keyed on the **file's own cost**, not on queue state at an arbitrary instant:
`_ocr_jobs_for(pages, size_bytes)` gives ≥800 pages the whole box, ≥200 half, ≥50 two, else one,
capped at physical cores. Page count is a property of the input, so the same file gets the same
budget on every run. `_ocr_jobs_budget` takes the **max** of that and `_ocr_jobs_now()`, keeping
the old queue-drain rule alive as a floor. Page count comes from `_page_count`, which returns 0
on sources that cannot be opened at all (measured: pypdf raises `AttributeError('NullObject')`
on the 1990 RX7 section manuals) — so it falls back to bytes, then to the static hint. A
thread-count guess must never be the thing that fails a file.

`_render_all` now renders **bands concurrently**. `_render_bands` is split out as a pure
function of `(dpis, shards)` so the split is testable without invoking Ghostscript, and
`shards=1` reproduces the previous bands exactly; a band shorter than two shards' worth of
pages is not split at all, so the hundreds of small files in a real run are untouched. Safety
comes free from machinery that already existed for another reason: each band renders into its
own `r{n:03d}` directory and is renumbered to `p{first + k:04d}.png`, because Ghostscript
restarts its `%d` counter per invocation — so output page numbers come from the band, never from
the counter. Each band keeps its own `_run_stalled` watchdog, and a stall in any band is
re-raised as `TimeoutExpired`, so stalls stay distinguishable from crashes.

Six workers deriving budgets independently could each claim the whole machine, so a shared
`multiprocessing.Value` tally (`_claim_threads` / `_threads`) clamps the total to
`OVERSUBSCRIBE` (1.5) × physical cores. It **clamps and never blocks**: a step that finds the
budget spent runs narrow, because a process that has not been allowed to start produces no
progress for the stall watchdog to read. The grant is released in a `finally`, so a crashed or
killed step cannot leak its share and starve the rest of the run.

Two smaller things fell out of the same measurement. Files are now submitted **biggest first**
(size, path as tie-break), so the long pole starts at t=0 and the small files fill in around it
instead of it surfacing alone at hour four. And the ETA is **byte-weighted**: per-file cost spans
0.06 MB to 405 MB here, so averaging over files completed made it collapse — `[ETA 1m]` was
displayed for over two hours while that one manual finished.

Verified on a 199-file run: **9 concurrent Ghostscript processes** (exactly the 1.5 × 6 cap)
with contiguous non-overlapping bands — `2015 Suzuki Vitara - RUS.pdf` rendering pages 1-178,
179-356 and 357-532 at once — at **96% CPU** against the 12% above. Band coverage is also
property-checked for 1-399 pages × 1-8 shards, uniform and mixed dpi: no gap, no overlap, no
page rendered at another page's dpi, and a sharded render is asserted **byte-identical** to the
sequential one page for page.

### Fixed (every run had been at NORMAL priority, silently)

`set_below_normal_priority()` never worked on Windows. `ctypes.windll.kernel32.GetCurrentProcess`
had no declared `restype`, so its pseudo-handle came back as a 32-bit `-1` and reached the
64-bit `HANDLE` parameter as `0x00000000FFFFFFFF`. Measured: `SetPriorityClass` returned **0**
with `GetLastError()` **6 (ERROR_INVALID_HANDLE)** — and `except Exception: pass` hid it, so
long runs competed with foreground work at Normal priority. Sampled mid-run: 13 of 13 worker,
Ghostscript and tesseract processes at base priority 8.

The Win32 types are now declared, and the function **returns a bool** instead of swallowing
failure. Pinned by a test that *observes* the result rather than trusting the call: it runs in a
subprocess (so it does not renice the test runner) and checks a spawned child too, since
Ghostscript and tesseract inherit the class rather than calling this themselves.

### Fixed (a publisher's `..._COVER.pdf` sorted last instead of first)

In `…\Carisma\Manuals\1996 Body Repair Manual` the cover landed at the **end** of the combined
PDF — the worst possible place:

```
PBGE95E1_FOR_EUROPE_CARISMA_96_BRM_0.pdf … _8.pdf … _COVER.pdf   <- last
```

`_lead_rank` rejected it on the tag budget: `words` carries **24 characters besides `cover`**,
and the budget is 10. That budget is not an accident — it is what keeps **135 parts photos**
(`Medium_2002-CHEVY-TRUCK-COLUMN-COVER.jpg` is a photo of a steering-column cover) and
`DISCOVER.PDF` (a Land Rover Discovery manual) out of the cover rank. The publisher's file is
structurally identical to those: a long descriptive name ending in `COVER`. **Name length
cannot tell them apart.**

The folder can. Every sibling here shares `PBGE95E1_FOR_EUROPE_CARISMA_96_BRM_`, and the part
that actually distinguishes the files is `0`…`8` against `COVER`; the parts photos share
nothing with each other, and many of them end in `COVER` because it is their *subject*. So the
keyword now gets a **second chance against the folder-relative remainder** — the same principle
as the stamped-boilerplate fix above: what every sibling shares carries no information.

`_folder_affix` computes the longest common prefix and suffix over a folder's stems, **cut back
to a separator** so `ABC_1` and `ABC_12` do not "share" `ABC_1` and leave one file with an empty
remainder, and returns nothing for a folder of fewer than two files. `_lead_rank`, `pagekey` and
`natkey` take it as an optional argument that defaults to today's behaviour exactly, so
`combine_sections.sections_of` and `order_by_docid` are untouched. `collect` computes it per
directory as it walks; `dedupe_pages` computes the same one per parent group so an identity key
and a sort key can never disagree about the same file.

**The full name is always judged first**, so this can only ever add a hit, never remove one —
and the tag budget still applies to the remainder, which is what keeps the parts photos out even
in a folder where they do share a `Medium_` prefix. Measured over the same archive sweep used to
design it, 578 folders / 18,640 files: **51 covers newly ranked, 0 lost.** All 51 are genuine
Mitsubishi publisher covers (`..._BRM_COVER.pdf`, `..._CHASSIS_COVER.pdf`, `..._EW_COVER.pdf`),
including one — `PHDE9608-C_GALANT_2001_COVER_ELECTRICAL_WIRING.pdf` — that needs *both* ends
stripped before the keyword stands alone.

The affix changes only the front-matter **rank**, never the sort tokens: pages sharing a folder
prefix already sort correctly on the part they do not share, so re-tokenising the remainder
would be risk without gain.

### Fixed (the last file of a batch OCR'd on one core while the rest of the machine idled)

A 5,243-file run sat at `[5242/5243]` for over twenty minutes with no output. Measured live,
mid-run, rather than guessed at:

- one file outstanding — a 57.9 MB Russian book — which had already rendered every page to
  **1,522 MB** of scratch PNGs and was inside ocrmypdf;
- the command actually running: `ocrmypdf --language rus+eng --skip-text --quiet --jobs 1`;
- the machine: **6 physical cores, ~1 busy**.

The thread budget was computed **once**, before the pool, from the **total** job count —
`_ocr_jobs = cores // min(workers, N)`, i.e. `6 // min(6, 5243)` = 1 — passed to
`_init_worker` through `initargs`, and never revisited. `--jobs 1` is right for the first
5,242 files, because the batch is already parallel across files. It is wrong for the one file
that decides when the run ends, and that is precisely the file it was still applied to.

The intent was already documented — `OCR_JOBS`' own comment names "the tail of a batch" as a
case it means to cover, and measures the cost (*17.3s at `--jobs 1` vs 7.3s at `--jobs 4` on
an 8-page file*). The adaptation simply never happened, because `N` is the size of the run and
not the number of files in flight.

**The fix:** the parent publishes how many files are still outstanding in a shared
`multiprocessing.Value`, updated in the completion loop, and the new `_ocr_jobs_now()` divides
the physical cores by `min(workers, remaining)` at the moment ocrmypdf is about to be spawned
— not when the pool was built. While the pool is saturated it returns exactly what it returned
before; the budget only opens up as the batch drains. Verified end to end on a 3-file run with
`--workers 2`: the two concurrent files got `jobs 3`, the tail file got `jobs 6`.

That a `multiprocessing.Value` survives Windows *spawn* was proven before the design relied on
it — it works because `initargs` is passed through process creation — and a test pins the
property the whole fix rests on: workers see the parent's **later** writes, not a snapshot from
when the pool was built. If the counter is ever missing or unreadable the static value is used
instead; a thread-count hint must never be the thing that fails a file.

The chosen value now appears in the note when it is above the saturated default
(`(lang:rus+eng, mode --skip-text, jobs 6)`), so the tail's behaviour is checkable from the
report alone.

Two honest limits. A file that reaches OCR *early* keeps the small budget it was given —
ocrmypdf's `--jobs` cannot be changed once it is running — but the case that matters starts its
OCR when few files remain. And two concurrent runs of the tool will each see "one file left"
and each claim the whole machine; workers already run at below-normal priority, so that
contends rather than thrashes, and cross-process coordination is not worth building for it.

Not addressed here, and still true: nothing is printed while a file is in flight, so a long
file is indistinguishable from a hang; files are submitted in alphabetical order rather than
biggest-first; and the ETA divides elapsed time by completed count, so it reads "a few minutes"
right before a long tail.

### Fixed (a stamped watermark was read as a text layer, so the one thing the file needed was skipped)

A 256-page Mitsubishi Carisma supplement (`Supplement_A.pdf`, 21,273,852 bytes) came out of a
compress+OCR run **unsearchable**. Every page carries exactly **66 chars** and nothing else:

```
www.WorkshopManuals.co.uk
Purchased from www.WorkshopManuals.co.uk
```

`has_text` counts raw `extract_text()` against a 40-char floor, so 66 chars of paywall stamp on
all 8 sampled pages meant "already searchable" → `_ship_original` returned `OCR_KEPT` →
**ocrmypdf was never run**. `looks_born_digital` got the *same file* right — it uses
`_visible_text_chars` against a 100-char floor, and 66 < 100, so it reported
`scan_frac=1.0 scan_pages=8/8 text_pages=0`. **The two gates disagreed and the dumber one won**,
because `_ship_original` only ever asks `has_text`.

The cost is the whole point. That file's images are already `/CCITTFaxDecode` G4 at **595.7 dpi**,
so the sample projects **103% of original** and it cannot be compressed at all. A text layer was
the only thing this tool had to offer it, and that is precisely what it silently withheld — and
there are more such files in the archive.

**The fix: a text layer says something different on every page; a stamp says the same thing.**
Text repeating on ~every sampled page is discounted wherever the tool asks whether a file is
already searchable. No watermark-specific knowledge, no new flag, and nothing about the page is
altered — the stamp stays exactly where it is, the file just gets the text layer it needed.

Deliberately narrow, because the alternative failure is writing off a real text layer:
`_BOILER_MIN_PAGES = 3` (two pages agreeing is a coincidence), `_BOILER_COVERED = 0.9` (not 1.0,
so one blank or unreadable page cannot hide a stamp), and `_BOILER_MAX_LINES = 4` /
`_BOILER_MAX_CHARS = 400` — a stamp is short, while twenty identical lines is a form template and
a template is content. Applied **line-wise**, so a page carrying a repeated running header *plus*
body text keeps its body and still counts as searchable.

The same blind spot two floors up is closed by the same discount, and both are worse than the
reported bug:

- `_visible_text_chars` is a visibility *gate* followed by a *raw* count, so one visible stamp
  word made a whole page's text count as publisher type. A stamp over 100 chars therefore pushed
  every scanned page over `looks_born_digital`'s floor, dropped `scan_frac`, and **skipped the
  entire manual** — never compressed *and* never OCR'd. Verified on a 129-char fixture:
  `_visible_text_chars(page, 100)` reads 129 without the discount and 0 with it.
- `classify_page` uses the same floor and returns `PT_VECTOR`, which is passed through
  uncompressed **and** dropped from the OCR render (`skip_pages`) — so a long stamp made every
  page silently un-OCR'd while the report row still claimed `new ocr`. `sample_projection` gets
  the discount too, or it would charge every page its original size and skip a compressible file.

A show op whose bytes cannot be decoded or matched still counts as real text, so a stamp in a
CID/Identity-H font is simply not discounted and the old behaviour cannot regress. A watermark
living in an annotation appearance stream never reached `extract_text()` in the first place, so
it never caused this bug; stamps inside Form XObjects *are* handled, because both
`extract_text()` and `_stream_visible_text` already recurse into forms.

`has_text`, `has_any_text` and `looks_born_digital` each used to open the file and extract the
same 8 pages independently — four opens and up to 32 `extract_text()` calls per file for three
answers about the same pages. They now share one `TextSample`, cached on (path, size, mtime), so
adding the discount to all of them costs **less** than the old code, not more; a file rewritten
in place cannot be served a stale answer.

Reported, not silently handled: `scan signals` gains a `boiler=2ln/66c` token and the note reads
`(65 chars of boilerplate repeated on every page discounted — a stamp, not a text layer)`, so a
row whose `ocr` cell changed from `kept existing` to `new ocr` explains itself. No new column —
`signals` is attached only when a stamp was found, so every other row in a normal archive is
byte-for-byte what it is today. Note also that a slightly-over-100% row on this path is now the
correct outcome: adding a text layer makes a ship-the-original file a little *larger*.

One recorded caveat: `scan_candidates.py` keeps its own private copies of `has_text` and
`looks_born_digital` and will now disagree with the tool about files like this. Out of scope for
this change.

### Changed (the report's `file` column holds the FULL path)

A regression from collapsing three report files into one. The prose `.log` recorded
`Source : <root>` in its header, so a path relative to that root had an anchor. The `.csv`
never carried the root — and now that the `.csv` *is* the report, `DAEWOO\Tico.pdf` in a file
sitting in some other folder, read a week later beside three other reports, does not say which
tree it came from. `file` and `duplicate of` are now full paths; a twin you cannot go and look
at is not a useful flag either.

`--retry-failed` reads that column, and the fix there is not the obvious one. `dest_root / p`
with an **absolute** `p` discards `dest_root` and yields `p` itself, so letting pathlib resolve
the recorded path would have made a non-in-place retry write its output **on top of the source
it was reading**. `_retry_jobs` derives the dest from the path relative to `src_root` in both
forms instead, and returns what it could not place:

- an entry no longer on disk is skipped **and counted** — a retry that silently does less than
  the report asked for looks exactly like a retry that worked;
- an entry that is not under `src` means one of the two arguments is wrong, so it is reported
  loudly and skipped. Guessing which tree was meant is how you compress the wrong archive.

Reports written before this still work: a relative `file` value is resolved against `src_root`
as before. `_read_failed_rels` is now `_read_failed_files` (it no longer returns rel-paths).

### Fixed (`combine_manual.py`: page order, the same page scanned twice, and bookmarks)

Pointed at a folder of scanned page images — which it has always accepted; `IMAGE_EXTS` and
the img2pdf wrap have been there from the start — it produced a PDF whose **pages were in the
wrong order**. Measured on a 21-section Daihatsu manual, 1216 `.jpg` + 30 `.tif`: **14 of the
21 sections came out mis-ordered**, and one section's pages appeared **twice**.

The filename sort kept punctuation inside the alpha prefix, so it read one chapter as several:

- `engine mechanical` held `EM11.jpg` beside `EM-2.jpg`. Prefixes `em` and `em-` are not the
  same string, so **page 11 sorted second**, right after the cover and 78 pages early.
- `body` held `B0-4`, `B040`, `BO169`, `BO-2` — whoever named the scans typed capital O for
  zero and dropped hyphens at random. That made **four bogus chapters out of one** 183-page
  section, page 4 ahead of page 2. A `0` that follows a letter is an `O`.
- `general info` sorted all nine `GIn.tif` ahead of every `GI-n.jpg`.
- Every section leads with an unnumbered cover and most hold an index page. Alphabetically
  `GI-COVER.jpg` landed near the **end** of its section. **Front matter now leads its folder
  in the order it is printed** — cover, foreword (`foreword`, `fwd`), index/contents, then the
  numbered pages.

  `fwd` ranks **only as the bare name** (`fwd.pdf`, `FWD.pdf`), never with a tag or a page
  number. Three letters is not much to go on, and it is measurably ambiguous in this archive:
  all **274** bare `fwd.pdf` hits are a drivetrain section rather than front matter —
  `…\2009 Maxima A34\fwd.pdf` sits among the Nissan FSM section codes (`ADP, BR, CHG, CO, EC,
  EM, FAX, FSU, GI, LU, MA…`) and `…\LX570\EWD\system\pdf\fwd.pdf` among 60 EWD systems
  including `mm4wd`. The bare-name rule does not resolve that — those files are the bare name —
  but it does keep numbered `FWD-12.jpg` series and `fwd2.pdf` out of the rank, and it excludes
  10 further names such as `PWEE9508-ABCDEFG_FWD_AT_E-W_21B.pdf`. All 40 genuine forewords in
  the archive are spelled `foreword`, which needs none of this. If you combine one of those
  Nissan or Lexus folders, `fwd.pdf` will sort first — the printed page order and `--dry-run`
  are the check.

  The match is on whole **words**, split on separators, and the keyword has to dominate the
  name: at most a short section tag besides it. Both halves of that are load-bearing, and
  each was settled by scanning **1.11M image/PDF names** in the archive rather than by
  guessing. Word matching is what keeps `DISCOVER.PDF` — a Land Rover Discovery manual, ending
  in `cover` — out of the cover rank. The tag budget is what keeps out the **135 parts photos**
  (`Medium_2002-CHEVY-TRUCK-COLUMN-COVER.jpg` is a steering-column cover) and
  `tyrerotation_fwd.jpg` (front-wheel-drive tyre rotation, not a foreword).

  The budget is **10**, which is a deliberate loosening of the 2 this entry was first written
  against. At 10 a short topic tag fits, so `DTC Index.pdf` / `dtc_index.gif` now DO rank as
  front matter — topic names in print-captured manuals, whose filename order is arbitrary by
  definition and is exactly what `--order docid` exists to override, so hoisting them costs
  nothing there. What 10 still excludes is the wordy end, which is where the false hits live:
  the parts photos carry 24+ characters besides the keyword.

  This replaces a cruder first attempt from earlier in this entry, which matched a 5-character
  prefix/suffix and excused itself by ranking **images only**. That was wrong twice over: it
  hoisted all 135 parts photos, and the images-only escape hatch would have excluded the
  foreword pages entirely, since in practice they are `Foreword.pdf`, not scans.
- One file is mojibake, `╡FS-2.jpg` (U+2561), which sorted after every ASCII name.

Two properties of the old key were load-bearing and are preserved deliberately, each pinned by
a test: a separator **between two digits** carries order (strip it and `1-1` becomes the number
11, breaking the documented `1-1, 1-2, 1-11, 2-1, 2a-1, 2b-1`), and the empty strings
`re.split` emits keep digit-leading names sorting ahead of alpha-leading ones. `_base` strips
only a **known** page extension rather than using `Path.stem`, because these keys sort folder
names too and `Path('4.2 ENGINE').stem` is `'4'`.

**The same page scanned twice.** `general info` held 26 of its pages as *both* a 2550×3508 JPG
and a 637×877 TIF, so both went into the manual. Now the higher-resolution copy wins. The rule
is pixel area and not format, because **4 of that folder's 30 TIFs are the only copy of their
page** — "drop the TIFs" loses four pages silently, which is the failure the page-count check
exists to catch. A copy is dropped only when it is ≥2× smaller (the 26 real pairs measured
**4.0×–16.9×**); a collision at a *similar* resolution may be two different pages, so
everything is kept and flagged. Grouping is **per folder**: grouping globally put 17 of the 21
sections' `cover.jpg` in one group and would have thrown away 16 covers. Every drop is printed
with both pixel sizes and the ratio, on dry runs too, and **nothing is deleted from disk**.

**Bookmarks.** Under `--recursive`, one per section folder at that section's first page — a
1220-page manual with no outline cannot be navigated. The page index is measured during the
merge, so a section whose first part is a 9-page PDF does not land its bookmark 8 pages early;
an index past the end can only mean an input contributed no pages (a 0-page PDF, which
`expected_pages` counts as 0 and which would otherwise merge invisibly), so it is refused. The
outline is read back out of the finished file and reported, and a missing one is called lost
*navigation*, never lost pages.

Result on that manual: **1246 files → 1220 pages**, 26 duplicates dropped, 21 bookmarks,
every source file still in place.

API: `natkey` is now `pagekey` plus a name tiebreak (so a run is reproducible even though
`pagekey` is deliberately lossy) and returns a tuple; `dedupe_pages`, `report_dups`,
`section_bookmarks`, `bookmark_preview` and `outline_pages` are new; `combine` takes
`bookmarks=None`. `helpers/combine_sections.py` picks up the ordering fix and the bookmarks,
but **not** `dedupe_pages` — its `--delete` removes the source folder, and a ratio gate
calibrated on one measured folder is evidence enough to leave a page out of a PDF, not evidence
enough to destroy the file. There is a comment at that call saying so, and what wiring it in
would additionally require.

One thing to expect downstream: a combined PDF now carries an outline, which **activates** the
main tool's bookmark-preservation audit that was previously passing trivially at 0→0. If the
graft cannot carry them over, the compress step says `rebuilt — links/bookmarks not carried
over` — reported, not silent.

### Changed (BREAKING: the report is one `.csv` — the prose `.log` and `_by_folder.csv` are gone)

`--log` wrote three files: a prose `_ocrmyworkshopmanual_report_<ts>.log`, the per-file
`.csv`, and a `_by_folder.csv` rollup. Only the `.csv` was worth keeping, and only the `.csv`
can feed `--retry-failed`; the other two were files to delete after every run.

- the **`.log`** duplicated in prose what the console already prints — the same header, the
  same per-file lines, the same closing tally. Nothing consumed it.
- the **`_by_folder.csv`** was a group-by over rows the main `.csv` already has. A pivot, kept
  as a file.

So `--log` now writes exactly one file, and a path with a suffix is used as `.csv`
(`--log run.log` → `run.csv`) rather than producing a `.log` the tool no longer writes.

Two things lived **only** in the prose report; neither was dropped with it:

- the born-digital scan's evidence is now a **`scan signals` column**
  (`scan_frac=0.033 scan_pages=1/30 text_pages=29 chars=8412`). This is the answer to *why
  did you refuse to compress this?*, and under the never-damage rule that is the one decision
  most worth being able to audit — it does not belong in a file nobody keeps.
- warnings raised while **scanning** the source (attached to no single file) now get one
  labelled `(pre-scan)` row. Its decision columns are blank, `error` included, so
  `--retry-failed` cannot mistake it for a file to redo.

The run's thresholds (`--min-savings`, `--min-compress-mb`, `--jpeg-quality`,
`--photo-descreen`, `--min-size`, `--timeout`) used to be recorded only in the `.log` header
and are now printed at startup with the rest of the settings, so a per-file table is not asked
to carry run-level facts.

`write_run_log` is now `write_run_csv(csv_path, results, prescan_warns)` — no `dest_root`,
`src_root`, `settings`, timings or counters, because a table of files needs none of them. It
still rewrites the live-flushed CSV at the end, which is what makes it sorted by path and
duplicate-aware (dedup only knows the full picture once the run is over).

### Changed (BREAKING: no report file by default, and `--log` decides where one goes)

Reports were placed relative to the WORK, which scattered
`_ocrmyworkshopmanual_report_<ts>.log` / `.csv` / `_by_folder.csv` triplets through the
archive wherever the tool had been pointed. Two of the three branches wrote into the source
tree, and one of them made `--dry-run` leave three files behind **despite documenting that it
writes nothing**. Right-clicking a single PDF dropped three reports next to it, which is what
surfaced this.

A run is now **console-only** and writes nothing but its output. `--log` is the single control:

| invocation | result |
|---|---|
| *(omitted)* | no report file |
| `--log` | timestamped report in the **current folder** |
| `--log DIR` | timestamped report in `DIR` |
| `--log FILE` | exactly that file (as `.csv` — see the entry above) |

A value is a folder when it is an existing directory or has no suffix, otherwise it is the
exact file path — so `_report_path` is that one decision, and the `report_dir` variable with
both of its archive-writing branches is gone. Where a report lands is the caller's business,
never derived from the work.

**`--no-log` is removed, not deprecated.** Once "no log" is the default the flag says nothing,
and a no-op kept for compatibility is a thing to explain forever. The four places that passed
it (`combine_manual.py`, `helpers/batch_compress.py`, the single-file CLI test, and the PDF
context-menu `.reg`) no longer do. An external script still passing it now fails with
argparse's "unrecognized arguments" — loud and a one-line fix, rather than silently doing
something else.

Also: when files FAILED and no report was written, one line now says so and points at
`--log`, since that is exactly when the report matters and `--retry-failed` can only read a
report `.csv`.

### Added (Explorer right-click "Compress + OCR" on a PDF)

`tools\compress-pdf-context-menu.reg` adds **Compress + OCR (searchable)** to a `.pdf` file's
right-click menu, with an uninstall `.reg` beside it. `HKEY_CURRENT_USER` only, so no admin
rights. Default options, so the original is never touched — the result lands beside it as
`<name> (COMPRESSED).pdf`.

Installed under `SystemFileAssociations\.pdf` rather than under a ProgID, so it appears
whatever program owns the `.pdf` association and does not need reinstalling when the default
viewer changes.

No report files are left beside the PDF: a run is console-only unless you pass `--log` (see
the logging change below, which this menu is what prompted), and the console window `pause`s so
the summary survives long enough to read. The wrapper also refuses a non-`.pdf`, a missing file
or a missing argument with a readable message rather than handing them to the tool.

### Added (Explorer right-click "Combine PDF")

`tools\combine-pdf-context-menu.reg` puts a **Combine PDF** submenu on every folder's
right-click menu, with an uninstall `.reg` beside it. Installs under `HKEY_CURRENT_USER`, so
no admin rights and no machine-wide change. Four entries: preview the page order (writes
nothing), combine, combine including subfolders, and combine then compress + OCR.

The registry holds a single path — `tools\combine_pdf_here.cmd` — and that wrapper carries
everything awkward: it finds the repo and `combine_manual.py` relative to its own location
(`%~dp0..`), prefers `.venv\Scripts\python.exe` since a bare system Python lacks pypdf /
img2pdf / Pillow, quotes a folder name containing spaces, rejects a missing or non-folder
argument with a readable message, and `pause`s so the page order and any traceback survive
long enough to read. Keeping that logic in a `.cmd` rather than an escaped registry string is
the point: it can be read and fixed.

Both files are ASCII with CRLF, pinned by a new `.gitattributes` (`*.cmd`/`*.reg` →
`eol=crlf`, everything else untouched): cmd.exe can mis-parse `goto`/labels in an LF-only
`.cmd`, so a clone with `core.autocrlf=input` would otherwise ship a broken script.

### Added (`--order docid`: publisher page order for a manual printed from the web)

Consolidating the Mitsubishi Outlander 2022 repair manual (9 sections, 109 parts) hit a case
the Subaru manuals never did. Those parts were named `1. Foreword.pdf`, `2. How to Use…` —
the filename sort *was* the page order. These are named by TOPIC (`CONSULT Function.pdf`,
`DTC Index.pdf`, `Reference Value.pdf`), so sorting by name is arbitrary: it put the
diagnostics tooling ahead of the DTC index and split `System Description` from
`Shift system description`.

Every part is a browser print-to-PDF capture, and its page-1 print header still carries the
source URL with the publisher's document id (`…/2022/06/HTML/N5060302G0000900USA.htm`).
Sorting on that restores the manual's own sequence — measured 100% coverage (109/109), and
the shipped `AT.pdf` now runs Component Description → Component Parts Location → DTC Index →
the three System Descriptions together → TCM → the Electric Shift components → CONSULT
Function → Reference Value.

- `combine_manual.py`: `docid_key()` / `order_by_docid()`, and `--order {natural,docid}`
  (default `natural`, so existing behaviour is untouched). Discovery stays in `collect()`;
  ordering is a separate step.
- **All-or-nothing per section.** Unless *every* part has a doc id, the section keeps natural
  order. A half-publisher, half-alphabetical sequence cannot be reviewed and nothing in the
  result would reveal which half you are looking at. This also makes the flag safe to leave
  on for a numbered-parts manual: coverage is zero, so nothing is reordered.
- `helpers/combine_sections.py` forwards `--order` and records `order` / `docid_missing` per
  row, because "did this section get publisher order or fall back?" is exactly the question
  to ask of a combined manual.

### Fixed (the size gate condemned three perfect merges)

Three of those nine sections failed on `combined bytes >= 0.90x the inputs` (0.829, 0.854,
0.844) with their page counts verifying exactly. Measured before changing anything: word
recall **1.0000** (3663 of 3663 words), 0 blank pages, all 60 images and all 13 embedded font
programs present. Nothing was missing — a print-captured manual arrives as many small browser
PDFs that each carry their own catalogue, metadata and xref, and pypdf writes the merge more
compactly. The 0.90 floor was calibrated on scanned sections (0.996–1.007) and does not
describe this class of file.

The size ratio was only ever a cheap **proxy** for "did we lose content", so when it trips it
now defers to the thing it stands in for: word recall against the inputs (reusing the main
tool's `_words`). Below `MIN_WORD_RECALL` (0.98) the section still fails and its folder
survives; above it, the file ships with both the ratio and the recall recorded in the new
`word_recall` column.

That change exposed a second gap. A test asserting "a broken part keeps its folder" had been
passing only because of this false positive: its fixture is
`b'%PDF-1.4 but truncated garbage'`, which **Ghostscript repairs into a one-page PDF**. With
no `/Type /Page` objects in the bytes and no object streams to hide them in, a count of 0 is
trustworthy — nothing survives to recover, and accepting that salvage appends an *invented*
page to the manual. `raw_pages()` now reports whether its count can be trusted (`/ObjStm`
present means "cannot tell", and keeps the lenient path), and an unreadable file with a
trustworthy 0 is reported unrecoverable instead of repaired.

### Added (consolidate a manual published as thousands of small PDFs)

Some manuals ship as one small PDF per topic — `USDM Forester FSM 2006\BODY SECTION\AIRBAG
SYSTEM AB\1. General Description.pdf` and 28,775 siblings. They are unusable as documents
and they defeat compression. New `helpers/combine_sections.py` turns each section folder
into one PDF named after it, verifies it, and (with `--delete`) removes the folder it came
from. Run over one real make: **28,776 small PDFs became 308 section PDFs, 170,010 pages,
303 source folders deleted, 0 failures.**

- `combine_manual.py` gained **`--recursive`** — its `collect` was non-recursive, so a
  section whose pages live in per-topic subfolders yielded *nothing at all*. Files and
  subfolders are now ordered together by one natural key at every level, so a subfolder
  takes its pages' place in the sequence rather than being appended last. Verified on the
  real tree: 1,913 pages of one BODY SECTION come out as contiguous blocks in order.
- It also gained **verification**, which this work cannot do without, since the driver
  deletes sources: the result must reopen and carry exactly the sum of its inputs' page
  counts. It is staged to a `.part` and moved into place only once that passes.
- Deletion is additionally gated on combined bytes ≥ 0.90× the *merged* inputs (measured
  0.996–1.007 across flat, nested and 714-file sections) and on none of 8 sampled pages
  being blank — a page can merge as an empty page without changing the count. Anything
  that fails leaves the folder and its PDF untouched. The **root** is never deleted, only
  sections, so loose files already at a root survive.
- An existing `<SECTION>.pdf` is **verified against its folder** rather than blindly
  skipped: 46 sections had been combined by another tool years earlier and all 46 matched
  exactly, so those folders were redundant; a mismatch is reported `CONFLICT` and nothing
  is touched. The size ratio is deliberately not applied there — another tool made those
  files and one is legitimately 0.877, so only the page count and blank sample are evidence.
- **`--skip-unrecoverable`** combines a section whose parts are damaged beyond repair
  instead of refusing it, moving the damaged originals to `<SECTION> (UNRECOVERABLE)\`
  (subfolder paths preserved) before the folder goes, so skipping never destroys the only
  copy. Opt-in, so an unattended run never ships a section with pages missing.
- New **`helpers/find_split_manuals.py`** finds candidates before anything is touched
  (read-only). Two detection signals, because neither is universal: a name marker, or ≥2
  `*SECTION*` children. Each root gets a verdict — `SPLIT`, `CONTAINER` (children are
  model years, so combining means one PDF per year), `ALREADY-SECTIONED`, `HTML-DUMP`
  (more non-PDF files than PDFs — combining and deleting would destroy a browsable HTML
  manual), `THIN`.

**Three hazards the pre-flight caught, each of which would have destroyed pages:**

- A page stored as a file named **`null`** — a genuine 1-page wiring diagram with no
  extension and stray newlines before `%PDF`. The extension filter skipped it and the
  folder was then to be deleted. PDFs are now recognised by header, anchored at the start
  so a log merely mentioning `%PDF` is not mistaken for a page.
- A section containing an **already-merged copy of itself** (`Wiring_diagram.pdf`, exactly
  the 146 pages of its own nine parts); combining would have emitted every page twice.
  Dropped on exact page-count identity — a 40%-of-total heuristic tried first flagged 31
  genuine chapters and one real duplicate, so only identity is safe.
- A **repair taken at face value**. The page-count gate is computed from the files handed
  to the merge, so once a broken part was replaced by its repaired copy the count agreed
  with itself. Three truncated parts holding 3, 9 and 6 page objects each yielded exactly
  one salvaged page — ~15 pages would have gone silently. A repair must now recover at
  least the page count read from the file's **raw bytes** (`/Type /Page` objects, readable
  when no parser can open the file); `_repair_pdf` rejects a partial salvage when told what
  to expect. Ghostscript's complaints are also captured rather than reaching a shared
  console unattributed, and every broken part is named by its path relative to the section,
  because one section holds two different `General Description.pdf` files.

### Changed (the report says what happened AND why; small files are no longer re-imaged)

The report had one `action` column, so `kept original` covered three unrelated situations and
whether a manual had been re-OCR'd was not in the CSV at all — you had to read the prose `note`
of every row. Measured on a real 78-file review folder: 60 rows said `kept original`, 4 of them
had been re-OCR'd, and nothing but the note distinguished them.

- **`action` is split into four columns**: `action` (`compressed` / `kept original` / `FAILED`),
  `reason` (`compressible` / `born digital` / `already compressed` / `small size` / `error`),
  `ocr` (`new ocr` / `re-ocr` / `kept existing` / `not requested` / `failed`) and `language`
  (the packs OCR actually used). Each takes values from a fixed vocabulary, so a run over
  thousands of files sorts, filters and pivots instead of being grepped. `born-digital (copied
  untouched)` is gone as an *action* — it was a reason wearing an action's clothes; it is now
  `kept original` + `born digital`. The `.log` per-file lines and the summary tally carry the
  same breakdown, and the console prints
  `kept because: 67 small size (12.7 MB), 8 born digital (216.0 MB), …`. The **MB, not just the
  count**, because a count hides what a decision costs: `67 small size` does not say whether the
  size floor left 12 MB uncompressed or 12 GB, and that is the number that tells you whether
  `--min-compress-mb` is set right for an archive.
- **`re-ocr` vs `new ocr` is read from the SOURCE, not from the ocrmypdf mode.** The note used
  to say `re-ocr` whenever `--redo-ocr` ran — but that mode is chosen to protect the images and
  runs on files with no text layer to redo, so it labelled first-time OCR as a redo. The note now
  names the mode (`mode --redo-ocr`) and the column reports the outcome.
- **New `--min-compress-mb N` (default 5): files under it are not compressed at all**, only
  checked for OCR. **OCR is not skipped**: too small to be worth compressing is not too small to
  be worth making searchable, and that is the half that cannot be redone later once the original
  is gone. `--dry-run` applies the same floor (so a preview of a folder of small files is nearly
  free), and `0` compresses everything.

  **This is a deliberate CPU-for-size trade-off, not a free win — the numbers, so it can be
  revisited without re-deriving them.** Measured across 14 past run reports (1,031 scanned
  file-rows) joined to a 375,241-file archive scan (40,041 scanned PDFs, 51.4 GB):

  | band (MB) | median % of orig | archive files | archive GB | est. GB saveable |
  |---|---|---|---|---|
  | 0 – 0.25 | **99%** | 26,094 | 2.4 | 0.02 |
  | 0.25 – 0.5 | 56% | 3,342 | 1.1 | 0.34 |
  | 0.5 – 1 | 57% | 3,465 | 2.3 | 0.52 |
  | 1 – 2 | 48% | 2,917 | 3.9 | 1.25 |
  | 2 – 5 | 45% | 2,214 | 6.7 | 1.51 |
  | 5 + | 32% | 2,009 | 35.1 | 19.87 |

  So a 5 MB floor skips 38,032 files — 95% by count, **31.7% of scanned bytes** — and forfeits
  **~3.6 GB**, because files from 0.25 to 5 MB do compress (median 45–57% of original). Only the
  sub-0.25 MB band is genuinely worthless (median 99% of original: 26,094 files, 0.02 GB), and it
  is most of the wasted CPU. `0.25` would therefore recover almost all the savings while still
  skipping the bulk of the work; **5 was chosen knowingly.** Note the floor also means those files
  get no visual clean-up (`_flatten_bg`, Sauvola, paper-whitening, descreen), since in this
  pipeline the cleaned image *is* the compressed image.

  Where the floor **is** free, measured serially with `ocr=False` on a raw Nissan Primera folder
  whose sources are already CCITT 1-bit: `floor=5` vs `floor=0` produced **byte-identical output
  on all 20 files** (0.000 MB difference) while cutting per-file time **82.1s → 0.3s**,
  **68.0s → 0.3s** and **60.0s → 0.3s**. An earlier draft of this entry justified the floor with
  "0.9% forfeited" from `_compress_sample_review/3000GT`; that folder is an *output* tree whose
  page images are already `/JBIG2Decode`, so the figure did not generalise and has been replaced
  by the archive-wide table above.

### Fixed (the audit blamed us for defects the source already had)

Found by running the floor over a real folder: **18 of 20 files were reported FAILED** with
`page 1 has broken font metrics: /dgp0 256!=224`. Measured before diagnosing: the *source* files
already carry that font. Nothing was damaged — and nothing was OCR'd either.

- **The font-`/Widths` and dangling-XObject checks are now DIFFERENTIAL**, like every other check
  in `_audit_output` (page count, colour, text recall, links are all compared against the source).
  A defect present in the source is reported as a warning and the file ships; one that appears
  only in the output is still fatal, and a test asserts both directions. Font names are compared
  on the metric signature (`256!=224`) rather than the name, since a rebuild may rename `/dgp0`
  and a renamed pre-existing fault is still pre-existing.
- Inherited defects are **tallied once per file** (`6 of 6 sampled pages have broken font metrics
  … — already so in the source`) instead of once per sampled page, which buried the rest of the
  note under six copies of itself.

### Changed (losing links is now refused, not warned about)

Link preservation worked; noticing if it ever stopped did not.

- **Losing link annotations or bookmarks is now FATAL**, where it was a warning
  (`links 249->5` used to ship). The original is kept instead, the same treatment page loss and
  colour loss already got — losing navigation is losing content, and it is precisely the damage
  the graft exists to prevent (a plain rebuild from rendered pages kept 5 of 249 links on one
  manual and lost all 248 bookmarks on another). Checking the OUTCOME catches every route to the
  loss, not just one code path. A file with nothing to lose is unaffected: `la < lb` cannot fire
  when `lb == 0`, so a plain scan still compresses — asserted by a test, because it looks like an
  omission and invites a well-meaning guard.
- **A failed graft now says why.** `_graft_into_source` funnelled every failure into one bare
  `return False` — a page-count mismatch, a missing pikepdf and a save error were
  indistinguishable, and it even raised `RuntimeError('empty graft')` only to swallow its own
  exception. It now raises `GraftFailed` carrying the reason, and the note reads
  `rebuilt — graft failed: page count 5 vs compressed 4 — links/bookmarks not carried over`.
  The call-site comment previously advertised the silence outright.
  Measured before changing anything: across **18 run reports, 1,173 file-rows and 318 files that
  took the compress path, this fallback has fired ZERO times** — so the silence protected nothing
  and only discarded diagnostics.
- **Committed tests, because no corpus file can provide this coverage**: every archive file
  carrying links is born-digital and copied untouched, so the compress path never sees one. New
  `make_linked_toc_pdf` builds a scan with a vector TOC page of internal `/GoTo` links (no
  `/URI` — a URI is a self-contained string that survives anything, while a `/GoTo` points at a
  page object the compressor rewrites). The test asserts that every destination still resolves to
  its expected page **in order**, not merely that the links exist: surviving link objects with
  dangling targets pass any count-based check. It also asserts the targets really became JBIG2,
  so a pass cannot come from nothing having happened. The failure branch is covered too, and was
  confirmed to FAIL when the fatal check is reverted.

Verified on the real sample: 32 pages, 31/31 `GoTo`, 0 `URI`, 18 bookmarks, destinations
resolving to pages 2..32 in order, with the target pages going `/CCITTFaxDecode` ->
`/JBIG2Decode`; and a zero-link file still compresses (318,119 -> 24,042 B). 112 tests pass.

### Fixed (hairlines lost on high-resolution scans)

Reported as "slight loss of thin lines" on a 600 dpi wiring diagram, and it was two separate
faults compounding.

- **Ghostscript was point-sampling every reduction.** GS does not average pixels when it
  scales a raster down unless told to, so reducing a 600 dpi bitonal scan to 200 dpi kept 1
  of every 9 source pixels and a hairline survived only if it happened to land on the sample
  grid. Measured on the reported page: the render contained **0.00%** mid-grey pixels, and
  the shipped page had its lines broken into **2,455** connected components. `-dDOINTERPOLATE`
  makes the reduction average, so a hairline arrives as grey — which is exactly what the
  Sauvola pass is for, and it keeps it. Same page, same 200 dpi, through the real binarizer:
  **2,455 → 1,425 components** (42% fewer fragments), ink 4.19% → 5.50%, and the JBIG2 came
  out **7.7% smaller**, because continuous lines cost fewer contexts to encode than dotted
  ones. The two halves only work as a pair: averaging alone, judged with a fixed global
  cutoff, looks like it changes nothing — which is why this was missed.
- **A striped scan read as 73 dpi instead of 604.** `_largest_image_dpi` divides the largest
  image's pixel count by the whole page area, which is only valid when that image covers the
  page. This page was stored as **68 full-width strips** of 4961×105 px, so the reading was
  off by sqrt(68) = 8.2×, leaving a 600 dpi scan sitting **23 dpi above `VECTOR_DPI_FLOOR`** —
  one shorter strip away from being classified born-digital and passed through unprocessed. A
  strip's width does not care how short it is (4961 / 8.26 in = 600 dpi), so an image at least
  4:1 wider than tall now also contributes a width-based reading. The aspect gate matters:
  applied to every image the width reading over-reads anything wide but not placed across the
  page (measured: a Subaru page 341 → 525 dpi), and over-reading pushes a page toward the
  raster path — the unsafe direction.
- The corrected reading feeds **classification only**. Letting it raise the render dpi to
  native measured **2× the output bytes and 2× the runtime** on the affected file, while
  interpolation already fixes the hairlines for 7.7% *less* — so the render path reads the dpi
  with `include_strips=False`, deliberately, and says why. (Note for future edits: the render
  loop calls the PLURAL `_page_render_dpis`; the singular `_page_render_dpi` serves only the
  photo re-render, so changing one without the other silently does nothing.)

Verified end to end on the reported file and the 54-file corpus. Page 609, both renders at
200 dpi: **2,455 → 1,425 connected components (42% fewer fragments)**, ink 4.19% → 5.50%, and
the file itself **24 MB → 22.9 MB** with only 2 of its 1179 pages taking native resolution
(genuine foldouts). Corpus: 938 MB → 583 MB where it was 584 MB, **0 files lost anything**, 21
colour files all kept their colour, and **24** files gained a searchable text layer where 23
did before — measured by the independent auditor, which shares no code with the pipeline.

### Fixed (a run whose console noise was hiding four ways to damage a file)

A 61-file pass printed ~120 unattributed PDF-library warnings. Chasing them down found
that the noise was mostly benign and the real defects were silent.

- **Library warnings now name their file and reach the report.** Nothing configured
  `logging`, so Python's `logging.lastResort` printed bare messages to stderr — no logger,
  no level, no filename — from six worker processes sharing one unlocked stderr, while the
  only per-file anchor on screen (`[n/61] name`) is printed at *completion* order. Warnings
  were therefore unattributable in principle, and recorded nowhere: grepping a run log for
  every message family returned 0. They are now captured per file in the worker (the pool
  is processes, so the handler must live there), deduped with counts, and carried on the
  result into the report `.log` and a new `warnings` CSV column. The console shows a compact
  `[3 pdf warnings]` tag; `--verbose` echoes each one prefixed with its file.
- **Repair silently preferred corrupt duplicates of an object.** A download that stitches a
  repeated chunk into a file leaves two definitions of every object in that range, damaged
  in *different* places, and qpdf resolves duplicates by last-definition-wins. Measured on a
  real Nissan manual (objects 626–665 duplicated, 96,032 bytes — exactly the gap between its
  linearization `/L` and the real file size): it chose a `/Widths` array with 221 entries for
  a 119-slot range, mis-advancing every heading glyph so `SECTION` rendered as `SECT I ON`,
  and an unparseable footer Form XObject, dropping the footer from all 21 pages — while the
  intact copies sat in the same file. Duplicates are now scored and the sound copy kept
  (neither "prefer the xref copy" nor "prefer the last" is right; each gets half of them
  wrong), the losing copy is blanked in place so no byte offset shifts, and what repair did
  is reported instead of vanishing.
- **The audit could not see dropped content or broken metrics.** Page count, link count and
  word recall all passed on that visibly wrong output. The audit now also fails a file whose
  page still paints an XObject the output no longer defines (a dangling `Do`), and one whose
  font `/Widths` contradicts its own `/FirstChar../LastChar`.
- **One unreadable page no longer blanks the whole text sample.** `_sampled_text` wrapped six
  pages in a single `try`, so a page whose content stream cannot be decoded returned `''` for
  the entire sample — silently disabling the text-survival check on the source side and
  faking `searchable text lost` on the output side, discarding a good file. Extraction is now
  per page, and pages neither side can read are excluded from *both* word sets.
- **Visible text nested in a Form XObject was invisible to the protection that exists for
  it.** `_largest_image_dpi` recursed into Form XObjects; `_visible_text_chars` did not. A
  producer that wraps a whole page in one form (measured on two iText Subaru manuals: page
  stream 27 bytes, `q /Xf1 Do Q`, with all 42 text ops and every raster nested inside) read
  as "full-page raster, no text" — a scan. One was rasterised to 39% and re-OCR'd, replacing
  ~590 chars/page of publisher type with an OCR guess. Both detectors now recurse to the same
  depth, and the hidden-text rule is evaluated within each stream so a 258 MB manual whose
  text is painted under its scan still compresses.
- **A born-digital file is no longer copied through without checking it opens.** That path
  copies bytes, so a corrupt source was reproduced as a file rendering nothing — the trap the
  OCR-only and kept-original paths were fixed for, which this one was missed by. It now
  repairs first, or fails the file loudly.
- **OSD could vote on a stale render.** `_detect_language` treated `png.exists()` as proof the
  render worked, so a leftover file from an earlier call in the same work dir passed it:
  measured, a PDF Ghostscript cannot open at all was labelled Cyrillic from a *different*
  manual's page.

### Changed

- **`--language` now defaults to `auto`**, and whatever the language came from, a source whose
  existing text layer proves another script gets that script's pack added. OCR'ing a Cyrillic
  manual as English does not read it worse — it replaces real text with Latin noise: a
  532-page Russian manual re-OCR'd as `eng` scored word recall 0.00 against its own source and
  the audit had to discard the whole file.
- **`looks_born_digital` is biased toward never damaging a file, not toward never skipping a
  scan.** A page carrying real *visible* text is a text page even when it also carries a
  full-page image. Visibility is judged by `_visible_text_chars`, never raw `extract_text()` —
  a scanned page with an invisible OCR layer has thousands of extractable chars, and keying
  off those would declare a genuinely scanned archive born-digital. Measured cost on a
  54-file corpus: 3 files stop compressing, 0.5 MB of savings, one of which is a file that
  should never have been rasterised in the first place.
- The report gains a machine-readable `page types` column (`line=12 vector=3`), so the
  classification that actually produced each output can be grouped on without regex-parsing
  the English `note`. With a review corpus grouped into per-type subfolders, the tool's
  existing per-folder rollup (`<report>_by_folder.csv`) becomes a per-type breakdown for free,
  because `--dest` mirrors source subfolders.
- **`verify_run.py` audits grouped corpora.** Pairs are matched by path relative to each tree
  rather than by a flat glob, so `before/` and `after/` may be organised into subfolders as long
  as they mirror each other; the report names each row by that relative path so its bucket is
  visible. A flat corpus takes the identical code path.
- `verify_run.py` no longer leaks pypdf warnings to stderr while auditing (a plain
  `NullHandler`, deliberately not the tool's own capture helper — this auditor shares no code
  with what it audits), and its summary percentage no longer misreports corpora under 1 MB: the
  divide-by-zero guard `max(total, 1)` was applied to a MEGABYTE total, so two identical 68 KB
  files were reported as "7%".
- **Companion scripts moved to `helpers/`** — `verify_run.py` is now
  `helpers/verify_run.py`. `ocrmyworkshopmanual.py` stays at the root with `scan_candidates.py`
  and `combine_manual.py`, which are `[project.scripts]` console entry points and would need a
  packaging change to move. Scripts under `helpers/` resolve `reports/` against the REPO ROOT,
  not their own folder: the `/reports/` rule in `.gitignore` is root-anchored, so a
  `helpers/reports/` would have started getting committed.

### Changed (OCR now reads the source, not our output)

- **OCR runs on the ORIGINAL at full resolution, before compression.** Every
  compression here is lossy, so OCR'ing the compressed result reads a degraded
  image: measured on a real page, OCR of the source made ~1 word error per 70
  where OCR of the shipped 150-dpi page made ~5, and re-rendering that page at
  higher dpi cannot recover the discarded detail. ocrmypdf writes its text layer
  as a self-contained Form XObject, which is grafted onto the compressed pages —
  so text quality is fully decoupled from image size.
- **Scan pages are OCR'd in their own document.** ocrmypdf's mode is per file but
  the requirement is per page: one vector page in a mixed manual forced
  `--skip-text`, which then skipped every scan page carrying a hidden text layer
  and shipped 37 characters where the source had 31,693. Scan pages are now
  separated, force-OCR'd (the only mode that reliably writes a harvestable text
  layer), and mapped back; vector pages keep the real text they already carry.
- **Pages with real text drawn ON TOP of a scan are never rasterized** — that is
  publisher content OCR cannot faithfully reproduce. Draw order decides it: text
  painted *before* a full-page image is hidden underneath and is treated as a
  regenerable layer (verified — such a page renders pixel-identically to its
  background image alone), so those files still compress.
- A missing language pack, a page holding only a page number (which `--skip-text`
  skipped entirely, shipping an English manual unsearchable), and OSD script
  misdetection are all handled; validated across English and Russian manuals.

### Fixed (data integrity — found by auditing a 64-file sample against its originals)

- **Silent page loss.** The output was verified against the RENDERED page count — the
  same number that had already lost the pages — so a corrupt 21-page manual whose
  repair salvaged 1 page passed the check and was shipped as a 1-page file. The source
  page count is now captured up front and everything is checked against it; a render or
  repair that loses pages fails the file and keeps the original.
- **Links, bookmarks and named destinations were dropped.** Rebuilding a PDF from
  rendered pages ships pages and nothing else: measured, a 36-page manual kept 5 of 249
  links, and a file lost all 248 bookmarks (their destinations point at other documents,
  so they resolve to no page number). The compressed pages are now grafted back INTO the
  original document (pikepdf/qpdf) — each page's content and resources are swapped and
  everything else is inherited, with the orphaned images dropped on write. Falls back to
  the plain rebuild, which the report then flags.
- **Corrupt PDFs are repaired properly.** Repair preferred Ghostscript, which salvaged
  1 of 21 pages from a real corrupt-at-source manual that qpdf recovers whole. Repair now
  tries qpdf first and REJECTS any repair that returns fewer pages than the source.
- **A corrupt PDF is no longer copied through untouched.** The paths that pass the source
  through byte-for-byte (`--ocr-only`, keep-original) faithfully reproduced broken files
  — the copy rendered nothing. They now probe whether the source renders, repair it if
  not, and fail rather than emit a copy that opens nowhere. Repairs are reported in the
  per-file note, never silent.

### Added

- `verify_run.py` — audit a run against the originals: point it at a folder with
  `before/` and `after/` copies and it compares every pair on page count, colour, links,
  bookmarks and searchable text, flagging anything that lost something. Compression is
  only trustworthy if you can show what survived.

### Changed

- **`--timeout` is now a STALL timeout, not a time budget** (default 7200 → 600).
  A flat wall-clock limit cannot tell "slow" from "stuck", so it killed healthy
  work purely for being big — a 6,855-page manual was marked FAILED at 2h while
  it was OCR'ing correctly. The value now means *max seconds a step may make no
  progress*: the page-render is killed only if no new page appears, the PDF
  repair only if the output stops growing. A slow-but-working file is never
  killed for its size, however long it takes; detection is size-independent.
  OCR (ocrmypdf) has no timeout at all — measured, it emits no usable progress
  signal (silent for ~90% of a run), so any bound there would only punish big
  files. Transient external-tool **crashes are retried** (3 attempts, backoff)
  and reported; a **stall is never retried**, since a hung or genuinely slow
  step behaves the same way next time and retrying just burns the time again.

### Fixed

- **Colour loss on colour line-art** (colour wiring diagrams / schematics). The
  page router gated its colour test behind continuous-tone *photo* coverage, so
  flat-colour line art (coverage ~0) was routed to the bitonal path and
  binarized to 1-bit b&w — destroying the colour — without the colour test ever
  running. Now a cheap colourspace pre-filter + a Ghostscript colour probe route
  genuine colour line art to a new lossless source-page pass-through
  (`PT_COLOR_LINE`); plain b&w and sepia pages are unaffected.
- **Colour, hyperlinks and quality loss on MIXED (part-vector, part-scanned)
  PDFs** — e.g. owner's manuals with a vector TOC/nav page plus scanned content:
  - Born-digital *vector* pages inside an otherwise-scanned file are now detected
    **per page** and passed through losslessly (`PT_VECTOR`), instead of the
    whole file being rasterized — so their vector text, colour and hyperlinks
    survive.
  - High-resolution scans are re-rendered **per page at their native DPI**
    instead of a fixed 200 dpi, so a 300/400-dpi scan is no longer downsampled
    (a visible quality loss); low-res pages keep the fast batched render so they
    don't bloat.
  - **Bookmarks** (document outline) are cloned onto the rebuilt PDF (1:1 page
    mapping) instead of being dropped.
- **OCR language detection robustness:**
  - Tesseract OSD mislabelled sparse English pages (wiring diagrams) as Cyrillic
    at low confidence, yielding slow, lower-quality `rus+eng` OCR. A per-page OSD
    confidence floor now ignores that noise; genuine Russian still detects.
  - A detected/requested language whose pack isn't installed silently failed OCR
    and dropped the whole text layer. The language is now filtered to installed
    packs, degrading to `eng`/available instead of failing.
- Very-high-page-count PDFs (multi-thousand-page manuals) failed with a Windows
  `WinError 206` ("filename or extension too long"): the JBIG2 wrapper was
  called with one command-line argument per page, overflowing the OS
  command-line length limit (~32K chars). Root fix (not a chunk/cap workaround):
  the wrapper now reads its page list from **stdin** (`jbig2topdf.py -s -`, one
  path per line) and the tool feeds it that way — a single call of any length,
  so the limit is eliminated as a failure mode. Verified end-to-end on a real
  3,573-page manual that previously failed outright.

### Changed

- Hardened the batch run against partial-failure modes found in the field:
  - A worker dying (`BrokenProcessPool` from an OOM/OS-kill/native crash) no
    longer aborts the whole run with an opaque traceback — the affected files
    are marked FAILED (originals untouched) and the run finishes with a
    complete report you can `--retry-failed`.
  - Console output is now crash-safe: if stdout closes (e.g. a `| head`
    reader exits), progress printing is swallowed instead of killing the run —
    the per-file report CSV is the durable record.
  - `Ctrl-C` writes the partial report for work done so far and exits 130.
  - Startup sweeps stale render-scratch dirs (`jb_*` / `jbprev_*`) left in the
    temp dir by earlier killed runs (a killed worker skips its cleanup), age-
    gated so a concurrently-running instance's active scratch is never touched.
  - A failed atomic swap no longer leaves a stray `.part` file behind.
  - The end-of-run summary calls out failures and points at `--retry-failed`.

### Added

- `--from-list FILE`: compress+OCR in place exactly the PDF paths listed in
  FILE, as one global worker pool spanning all of them. For hand-picking a
  subset of a huge tree without walking the whole thing — note plain folder
  mode already runs one global pool over every PDF under the tree (concurrency
  was never folder-limited in the tool itself). `src` is now optional when
  `--from-list` is given.
- `combine_manual.py`: combine a folder of loose page images (and/or small
  per-section PDFs) into one PDF named after the folder, in natural page order
  (`1-2` before `1-11`, `2a` before `2b`), written as a sibling of the folder,
  then compressed + OCR'd via the main tool by default. `--dry-run` prints the
  page order without writing; `--no-compress` leaves the raw combined PDF.
  Console-script entry point `combine-manual`.

## [0.1.0] - 2026-07-23

First versioned baseline. The project had already been through several
rounds of real-world hardening (see git history for the full detail) before
this tag; this entry summarizes where it landed.

### Added

- Core pipeline: render (Ghostscript) → per-page-type strategy → generic
  self-contained JBIG2 for bitonal pages → OCR text layer (ocrmypdf).
- Adaptive (background-flatten + Sauvola) binarization, tuned so faint
  strokes/dotted leaders survive on low-contrast/yellowed scans and gray
  washes resolve instead of speckling.
- Page-type router: LINE/BLANK (bitonal) vs. PHOTO_GRAY vs. PHOTO_COLOR, each
  with its own strategy; cast-robust colour detection (a sepia B&W page stays
  grayscale, not a yellow "colour" JPEG).
- Photo-page cleanup: paper whitening, dark scan-edge trim, descreen.
- Born-digital safety check (`looks_born_digital`) — vector/text PDFs are
  detected and copied through byte-for-byte, never rasterised.
- `--in-place` mode: atomic compress-to-scratch → verify (page count) →
  `os.replace`, so a failed verify never overwrites the original.
- `--dry-run` preview, `--ocr-only`, single-file input, config file support
  (`--config`/`ocrmyworkshopmanual.toml`), `--retry-failed`, duplicate
  flagging, PDF repair-and-retry, per-file timeout, disk-space guard,
  human-readable + CSV run reports (with a per-folder rollup).
- `--language auto`: per-file OCR language detection from the rendered image
  via Tesseract OSD script detection (Latin → eng, Cyrillic → rus+eng).
- `scan_candidates.py`: a companion script that ranks folders in a large
  archive by how much they'd benefit from compression (big and/or missing
  OCR), reusing the tool's own detection heuristics.
- Test suite: a committed real-scan fixture corpus (5 pages per page type),
  a settings-matrix tuning harness, and resilience/safety tests (timeout,
  output verification, born-digital, config file, in-place).
- Packaging: `pyproject.toml` (console-script entry points, `--version`),
  GitHub Actions CI (Python 3.10 + 3.11, builds Ghostscript/jbig2enc from
  scratch since no Debian/Ubuntu apt package ships the `jbig2` CLI), a
  contributor dev container, `CONTRIBUTING.md`.

### Changed

- CLI surface deliberately shrunk from ~35 flags to ~22: removed options
  whose only effect was to weaken a safety guarantee (born-digital bypass,
  output-verify skip, repair skip) or offer a legacy/strictly-worse mode
  (shared-dictionary JBIG2, which renders blank in Chrome/Edge; fixed-
  threshold binarization) — the underlying code paths were deleted, not just
  hidden behind a flag. See `CONTRIBUTING.md` for the reasoning.
- `--workers` now defaults to one per physical core (not logical/hyperthread)
  — the binarize step is memory-bandwidth-bound, so hyperthreads added little
  and oversubscribing them thrashed.

### Fixed

- A bright, low-saturation colour page (e.g. an orange cover) was
  mis-classified as blank and destroyed as bitonal; the coverage guard now
  keeps it on the photo/colour path.
- `--config`/TOML loading imported `tomllib` (Python 3.11+ stdlib)
  unconditionally on every run, so the tool couldn't start at all on Python
  3.10 even without using a config file — the import is now deferred until a
  config file is actually confirmed present, with a clear error (not a
  crash) if `tomllib` is unavailable when one is used.
- `--no-ocr` and `--ocr-only` could be combined with no warning, silently
  producing a no-op "copy but do nothing" result — now rejected with a clear
  error.
- No bounds validation on numeric options (`--dpi`, `--workers`,
  `--jpeg-quality`, etc.) — invalid values used to fail confusingly deep in a
  subprocess instead of a clear error at startup.
