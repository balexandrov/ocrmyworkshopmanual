#!/usr/bin/env python3
"""
ocrmyworkshopmanual.py

Turn a folder tree of scanned (image-only) PDFs into small, SEARCHABLE PDFs.
For each file, per page:  render (Ghostscript) -> threshold + despeckle ->
generic JBIG2 (jbig2enc) -> then add an invisible OCR text layer (ocrmypdf).

Why not just `ocrmypdf --optimize 3`? ocrmypdf only JBIG2-compresses images that
are ALREADY 1-bit; it won't binarize grayscale scans, so on these it lands ~37%
(lossy JPEG) vs ~8% here. And its JBIG2 page-grouping is no longer controllable,
so it can emit shared-dictionary JBIG2 that renders BLANK in Chrome/Edge (PDFium).
This tool binarizes first (→ ~8%) and uses GENERIC JBIG2 (no shared dictionary,
so it renders everywhere), then hands the result to ocrmypdf purely for the text
layer (--optimize 0, images untouched).

One worker process per file → uses all cores. Originals are never touched; output
mirrors the source tree under a sibling "(COMPRESSED)" folder (or --dest).
Skip-if-exists, so it is resumable. Typical result on clean B&W scans: ~8-12% of
original, crisp, and full-text searchable.
NOTE: the raster pipeline is for SCANNED/image PDFs only. A SAFETY CHECK
(looks_born_digital) detects born-digital/vector/text PDFs, which are never rasterised —
always on, no flag to disable it. They are optimised in place of rendering instead:
re-stored smaller, duplicate images merged, and losslessly stored images re-encoded as
JPEG (--born-digital, default `full`). A run reports to the console
and writes NO files but its output; pass --log to keep a report (which file, what
was done, final stats) in the current folder, or --log PATH to place it.

Usage:
  python ocrmyworkshopmanual.py "M:\\path\\to\\folder"           # compress + OCR a tree
  python ocrmyworkshopmanual.py "one_manual.pdf"                # a single file -> sibling (COMPRESSED).pdf
  python ocrmyworkshopmanual.py SRC --in-place                   # OVERWRITE the source PDFs (back up first)
  python ocrmyworkshopmanual.py SRC --dry-run                    # preview only, write nothing
  python ocrmyworkshopmanual.py SRC --dest OUT --workers 10
  python ocrmyworkshopmanual.py SRC --limit 3                    # test first N files
  python ocrmyworkshopmanual.py SRC --no-ocr                     # compress only
  python ocrmyworkshopmanual.py SRC --language eng+fra+spa+deu   # multilingual OCR

Page-type router: classify_page() sorts each page into a PageType (PT_LINE/PT_BLANK
  bitonal, PT_PHOTO_GRAY, PT_PHOTO_COLOR) and the router dispatches it to that type's
  strategy; add a page kind by extending classify_page() + the router branch.

Tuning notes (learned on Toyota FSM scans):
  OCR (default on) adds a searchable text layer via ocrmypdf; --no-ocr to skip.
                   Needs Tesseract on PATH and ocrmypdf installed.
  DECRYPT (default on) an encrypted PDF is re-stored decrypted, dropping its owner
                   permission flags (which withhold text extraction); --no-decrypt to
                   leave such files exactly as they are. Reported per file.
  FIX LINKS (default on) cross-file `/GoToR` and `/Launch` link actions are rewritten to
                   the relative `/URI` a browser follows, in page annotations AND in the
                   bookmark tree — no browser follows either original, so a contents page
                   built from them looks fine and does nothing. Internal `/GoTo` links
                   already work and are never touched, so a re-run is a no-op; a target is
                   only linked when it is beside the linking file, and the result is
                   verified case-sensitively before it is kept. --no-fix-links to skip.
                   See pdflinks.py, which is also runnable on its own.
  CLEAR METADATA (--clear-metadata, off) the output loses its document information, XMP
                   packets and authoring programs' private data. See pdfmeta.py.
  GENERIC JBIG2 only: each page is a self-contained JBIG2 stream (no shared glyph
                   dictionary), so it renders everywhere — PDFium (Chrome/Edge)
                   renders a shared dictionary as BLANK pages, so that mode isn't offered.
  --dpi 200        good speed/quality balance for on-screen viewing (~native ~220).
  ADAPTIVE binarization (the only mode) = background-flatten + Sauvola: keeps faint
                   strokes and dotted leaders on low-contrast/yellowed scans and
                   resolves a gray shaded wash (foldout wiring diagrams) cleanly,
                   where a fixed global threshold either erodes ink or (high) makes
                   salt-and-pepper. --sauvola-k tunes boldness.
  photo pages      grayscale photo/mixed pages are always paper-whitened + edge-trimmed
                   (--photo-descreen 0 to skip only the halftone-smoothing blur);
                   colour detection is cast-robust so a sepia B&W page stays
                   whitened-grayscale, not a yellow colour JPEG.
  --min-size 10    drop black connected components smaller than N px (scan speckle).
                   An AREA, given at 300 dpi and scaled by dpi^2 (-> 4 px at the
                   default 200 dpi), so the floor stays speckle-sized instead of
                   growing into periods, colons and i-dots as dpi drops.

Dependencies:
  pip:       numpy, scipy, Pillow, ocrmypdf, pypdf, img2pdf  (pip install -r requirements.txt)
  Ghostscript: on PATH (or set env JBIG2_GS). ghostscript.com / apt / brew.
  jbig2enc:  the `jbig2` binary on PATH (or env JBIG2_BIN). apt install jbig2enc /
             brew install jbig2enc / Windows build at github.com/agl/jbig2enc/releases.
             The jbig2topdf.py wrapper ships in this repo's tools/.
  Tesseract: on PATH (for OCR). Windows: auto-added from C:\\Program Files\\Tesseract-OCR.
"""

import argparse
import concurrent.futures as cf
import csv
import contextlib
import functools
import hashlib
import logging
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter, namedtuple
from pathlib import Path
from typing import NamedTuple

import img2pdf
import numpy as np
from PIL import Image
from pypdf import PdfReader, PdfWriter

import pdffonts
import pdflinks
import pdfmeta
import pdforient
import pdfrepair
import pdfspaces
import pdfwatermark
from scipy import ndimage

sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)

__version__ = '0.1.0'

Image.MAX_IMAGE_PIXELS = None  # trusted local scans; foldout pages can be huge

_STRUCT8 = np.ones((3, 3), bool)  # 8-connectivity for speckle labeling
SCRIPT_DIR = Path(__file__).resolve().parent

# ── Page types ───────────────────────────────────────────────────────────────
# Each scanned page is classified into one PageType, and the router dispatches it
# to a per-type strategy. To handle a new kind of page, add a type here, a rule in
# classify_page(), and a branch in the router (see compress_one) — nothing else.
PT_BLANK = 'blank'              # near-empty  -> folds into the bitonal run (JBIG2 ~nothing)
PT_LINE = 'line'               # text / line-art (incl. gray-wash/shadow) -> flatten+Sauvola -> JBIG2
PT_PHOTO_GRAY = 'photo_gray'   # B&W photo / halftone / stipple -> whiten paper + trim edges -> gray JPEG
PT_PHOTO_COLOR = 'photo_color' # genuine colour (covers, colour diagrams) -> colour JPEG
PT_COLOR_LINE = 'color_line'   # colour LINE ART (colour wiring diagrams / schematics): low
                               # continuous-tone coverage but real colour -> lossless source-
                               # page pass-through (NEVER binarize, so the colour survives)
PT_VECTOR = 'vector'           # born-digital / vector page (no full-page raster: TOC, nav,
                               # text) inside an otherwise-scanned PDF -> lossless source-page
                               # pass-through, so its text, colour and hyperlinks survive
_PT_BITONAL = (PT_BLANK, PT_LINE)      # types that share the grouped-JBIG2 path
_PT_PASSTHROUGH = (PT_COLOR_LINE, PT_VECTOR)  # types copied through from the source, untouched

# A page whose largest raster image is below this effective DPI has no full-page scan
# on it -> treat it as a born-digital/vector page and pass it through untouched.
VECTOR_DPI_FLOOR = 50
# How deep to follow nested Form XObjects when inspecting a page for images and for
# visible text. Producers wrap whole pages in one Form (measured: iText-produced Subaru
# manuals, page stream `q /Xf1 Do Q`), so both inspections must recurse — and to the SAME
# depth, or they disagree about what is on the page.
_FORM_MAX_DEPTH = 4
# Cap for auto-raising the render DPI to a scan's native resolution (avoid huge foldouts).
MAX_RENDER_DPI = 400

# How much wider than tall an image must be before it is read as a full-width SCAN STRIP
# rather than a figure (see `_largest_image_dpi`). Real strips are extreme — the measured
# case is 4961x105, i.e. 47:1 — so a conservative gate separates them from any normal image.
_STRIP_ASPECT = 4.0

# Ghostscript does NOT average pixels when it scales a raster down — by default it
# point-samples, so reducing a 600 dpi bitonal scan to 200 dpi keeps 1 of every 9 source
# pixels and a hairline survives only if it happens to land on the sample grid. Measured on a
# 600 dpi wiring diagram (stored as 68 full-width strips, so the native-dpi probe under-read
# it and the page really was reduced 3x): the render contained 0.00% mid-grey pixels, and the
# shipped page had its lines broken into 2,455 connected components.
#
# -dDOINTERPOLATE makes the reduction average instead, so a hairline arrives as GREY — which
# is precisely what the Sauvola pass is for, and it keeps it. Same page, same 200 dpi, through
# the real binarizer: 2,455 -> 1,425 components (42% fewer fragments), ink 4.19% -> 5.50%, and
# the JBIG2 came out 7.7% SMALLER, because continuous lines cost fewer contexts to encode than
# dotted ones. Note the two halves only work together: averaging alone, judged with a fixed
# global cutoff, looks like it changes nothing.
#
# Not applied to the OSD language probe (that render feeds script detection, not output).
_GS_INTERPOLATE = '-dDOINTERPOLATE'

# DPI for the cheap colour PROBE that rescues colour line art from the bitonal path.
# Only low enough to let _is_color() see chroma; the page itself is passed through at
# full resolution (never re-rendered), so this never limits output quality.
COLOR_PROBE_DPI = 100

# classify_page() result: the page's type, plus a pre-rendered colour PNG for photo
# pages (so the strategy doesn't re-render), else None.
PageClass = namedtuple('PageClass', 'type color_png')


# ── Tool discovery (recomputed on import in each spawned worker) ──────────────

def _find_ghostscript():
    env = os.environ.get('JBIG2_GS')
    if env and Path(env).exists():
        return env
    for name in ('gswin64c', 'gswin32c', 'gs'):
        found = shutil.which(name)
        if found:
            return found
    for base in (r'C:\Program Files\gs', r'C:\Program Files (x86)\gs'):
        b = Path(base)
        if b.exists():
            hits = sorted(b.glob('*/bin/gswin64c.exe')) or sorted(b.glob('*/bin/gswin32c.exe'))
            if hits:
                return str(hits[-1])  # newest version
    return None


def _find_jbig2_binary():
    """jbig2enc encoder: env JBIG2_BIN, then PATH, then a local tools/ dir."""
    env = os.environ.get('JBIG2_BIN')
    if env and Path(env).exists():
        return env
    found = shutil.which('jbig2') or shutil.which('jbig2.exe')
    if found:
        return found
    exe = 'jbig2.exe' if os.name == 'nt' else 'jbig2'
    dirs = [Path(os.environ['JBIG2_BIN_DIR'])] if os.environ.get('JBIG2_BIN_DIR') else []
    dirs += [SCRIPT_DIR / 'tools' / 'jbig2', SCRIPT_DIR / 'tools']
    for d in dirs:
        if (d / exe).exists():
            return str(d / exe)
    return None


def _find_wrapper():
    """jbig2topdf.py (bundled in tools/; also accept one on PATH)."""
    for c in (SCRIPT_DIR / 'tools' / 'jbig2topdf.py', SCRIPT_DIR / 'jbig2topdf.py'):
        if c.exists():
            return str(c)
    return shutil.which('jbig2topdf.py')


GS = _find_ghostscript()
JBIG = _find_jbig2_binary()
WRAP = _find_wrapper()
PY = sys.executable


def _find_ocrmypdf_cmd():
    """The command prefix used to invoke ocrmypdf. Prefer the installed console
    script (`ocrmypdf` / `ocrmypdf.exe`): on some Windows setups `python -m ocrmypdf`
    hangs on import, while the console-script launcher runs fine. Fall back to
    `-m ocrmypdf` only if no script is found. Override with env JBIG2_OCRMYPDF."""
    env = os.environ.get('JBIG2_OCRMYPDF')
    if env:
        return [env]
    exe = shutil.which('ocrmypdf')
    if not exe:
        d = Path(sys.executable).parent
        for name in ('ocrmypdf.exe', 'ocrmypdf'):
            if (d / name).exists():
                exe = str(d / name)
                break
    return [exe] if exe else [PY, '-m', 'ocrmypdf']


OCRMYPDF = _find_ocrmypdf_cmd()

# make Tesseract discoverable even if PATH wasn't refreshed this session
for _d in (r'C:\Program Files\Tesseract-OCR', r'C:\Program Files (x86)\Tesseract-OCR'):
    if os.path.isdir(_d) and _d not in os.environ.get('PATH', ''):
        os.environ['PATH'] = _d + os.pathsep + os.environ.get('PATH', '')

TESS = shutil.which('tesseract')

# Tesseract OSD script name -> ocrmypdf language. Cyrillic docs often carry some
# English too, so pair rus+eng. Scripts without an installed pack fall back to eng.
_SCRIPT_LANG = {'Cyrillic': 'rus+eng', 'Latin': 'eng',
                # OSD can tell these apart from Latin, and the packs exist — OCR'ing a
                # Japanese manual as English yields garbage, not merely worse text.
                'Japanese': 'jpn+eng', 'Han': 'jpn+eng', 'HanS': 'jpn+eng',
                'HanT': 'jpn+eng', 'Katakana': 'jpn+eng', 'Hiragana': 'jpn+eng'}

# Minimum Tesseract OSD "Script confidence" to TRUST a page's script vote. OSD is
# unreliable on sparse text (a wiring-diagram page with few words), where it emits a
# low-confidence — often wrong — guess (measured: English diagrams mislabelled Cyrillic
# at conf 0.6-1.3, while genuine dense pages score ~15-20). Votes below this floor are
# ignored, so a Latin/English doc is no longer mislabelled rus+eng (slow, lower quality)
# by a couple of noisy sparse pages; a genuinely Russian manual still clears it easily.
MIN_OSD_SCRIPT_CONF = 3.0

_INSTALLED_LANGS = None

# Threads to give ocrmypdf. The batch parallelises across FILES, so 1 is right when the
# pool is saturated — but when there are fewer files in flight than cores (a short run,
# a --from-list of one manual, or the tail of a batch) that leaves the machine idle:
# measured on an 8-page file, ocrmypdf took 17.3s at --jobs 1 and 7.3s at --jobs 4.
#
# This is the STATIC fallback. The live value comes from `_ocr_jobs_now()`, because a number
# fixed before the pool starts is wrong for exactly the case the paragraph above describes —
# see that function.
OCR_JOBS = 1

# Total threads the box may have promised across ALL running steps, as a multiple of physical
# cores. Deliberately above 1.0: ocrmypdf and Ghostscript both spend long stretches in serial
# phases (page assembly, the final PDF write) with their threads idle, so a strict 1.0 cap
# leaves the machine short of work. Kept modest because the per-page binarize is
# memory-bandwidth-bound, so real oversubscription thrashes cache instead of adding
# throughput. This is a CLAMP, never a gate: a step that finds the budget spent runs smaller,
# it never waits.
OVERSUBSCRIBE = 1.5

# Page counts at which one file is worth more threads. Keyed on the FILE's own cost, because a
# budget read from queue state is decided at one arbitrary instant and then frozen for the
# life of the subprocess — measured on the 2026-07-31 Mazda run: a 2910-page manual launched
# ocrmypdf while ~50 files were still queued, got `6 // 6` = 1 thread, and held it for two
# hours while five of six cores idled. Page count is a property of the input, so the same file
# gets the same budget on every run.
OCR_PAGES_LARGE = 800
OCR_PAGES_MEDIUM = 200
OCR_PAGES_SMALL = 50

# Set by `_init_worker`: the machine's physical cores, the pool's worker count, the parent's
# shared count of files still outstanding, and the shared tally of threads already promised.
_OCR_CORES = 0
_OCR_WORKERS = 0
_OCR_REMAINING = None
_OCR_TOKENS = None

# Which engine reads the page images: 'tesseract' (ocrmypdf's own), or one of the plugins
# shipped beside this file -- 'paddle' (`ocrmypdf_paddle`) or 'yomitoku'
# (`ocrmypdf_yomitoku`). Set by `main` and by `_init_worker`, because the pool is processes
# and a child does not inherit a parent's module globals.
OCR_ENGINE = 'tesseract'
PADDLE_DPI = 0                  # --paddle-dpi: 0 = read pages at their native resolution
PADDLE_PLUGIN = Path(__file__).with_name('ocrmypdf_paddle.py')
YOMITOKU_PLUGIN = Path(__file__).with_name('ocrmypdf_yomitoku.py')
ENGINE_PLUGINS = {'paddle': PADDLE_PLUGIN, 'yomitoku': YOMITOKU_PLUGIN}

# Engines whose OCR runs one FILE at a time across the whole pool, while every other step
# (render, classify, binarize, JBIG2, audit) stays parallel. Each ocrmypdf call loads its own
# YomiToku model onto the GPU: measured on an 8 GB card, 3 workers OCR'ing at once spilled
# ~1.1 GB to shared memory and ran ~5 s/page combined against 2.6 s/page for one. Yet
# `--workers 1` serialised everything else too, and on 386-page Sambar manuals the CPU-only
# page classifier alone took ~5 s/page on one core before the GPU saw a page.
GPU_SERIAL_ENGINES = {'yomitoku'}
_GPU_LOCK = None                # set by `_init_worker`: a lock shared by the whole pool


def _engine_args(language: str) -> tuple:
    """(extra ocrmypdf arguments, note) for OCR_ENGINE on a file resolved to `language`.

    A file whose language the plugin's model does not read (Cyrillic, most notably) goes to
    Tesseract instead, and the note says so. The alternative is OCR in the wrong script,
    which replaces a missing text layer with noise — or no layer at all when ocrmypdf
    refuses the language."""
    if OCR_ENGINE not in ENGINE_PLUGINS:
        return [], ''
    if OCR_ENGINE == 'paddle':
        from ocrmypdf_paddle import LANGUAGES
    else:
        from ocrmypdf_yomitoku import LANGUAGES
    other = [p for p in language.split('+') if p not in LANGUAGES]
    if other:
        return [], f' (engine tesseract: {OCR_ENGINE} does not read {"+".join(other)})'
    plugin = ['--plugin', str(ENGINE_PLUGINS[OCR_ENGINE])]
    if OCR_ENGINE == 'paddle' and PADDLE_DPI:
        return plugin + ['--paddle-dpi', str(PADDLE_DPI)], f' (engine paddle @{PADDLE_DPI} dpi)'
    return plugin, f' (engine {OCR_ENGINE})'


def _installed_langs() -> set:
    """Tesseract language packs actually installed (cached per process). `tesseract
    --list-langs` also prints script/ combos and a header line — keep only plain packs."""
    global _INSTALLED_LANGS
    if _INSTALLED_LANGS is None:
        langs: set = set()
        if TESS:
            try:
                r = subprocess.run([TESS, '--list-langs'], capture_output=True,
                                   text=True, timeout=30)
                for ln in (r.stdout or '').splitlines():
                    ln = ln.strip()
                    if ln and 'List of' not in ln and '/' not in ln and '\\' not in ln:
                        langs.add(ln)
            except Exception:
                pass
        _INSTALLED_LANGS = langs
    return _INSTALLED_LANGS


def _available_ocr_lang(lang: str) -> str:
    """Filter an OCR language spec (e.g. 'rus+eng') to packs that are actually installed;
    if none survive, fall back to 'eng' (or any installed pack). So a missing language
    pack NEVER silently drops the whole OCR text layer — it degrades to what Tesseract
    can actually run, instead of erroring the file out with no text at all."""
    inst = _installed_langs()
    if not inst:
        return lang                        # couldn't enumerate -> don't second-guess
    keep = [p for p in lang.split('+') if p in inst]
    if keep:
        return '+'.join(keep)
    return 'eng' if 'eng' in inst else sorted(inst)[0]


def _ocr_jobs_now() -> int:
    """How many threads to hand ocrmypdf, decided when it is about to run rather than when
    the pool was built.

    The budget used to be computed once, before the pool, from the TOTAL job count — so on a
    5,243-file run over 6 cores it was `6 // min(6, 5243)` = 1 for the whole run, and stayed
    1 as the batch drained. Measured on that run's tail: one file left, a 57.9 MB Russian
    book, `ocrmypdf --jobs 1`, ~1 of 6 cores busy, 20+ minutes. The pool had nothing else to
    do with those five cores.

    What matters is how many files are IN FLIGHT, which is `min(workers, remaining)` and only
    the parent knows it — hence the shared counter it updates as files complete. While the
    pool is saturated this returns exactly what it returns today; the budget only opens up
    once the batch is genuinely winding down. Capped at PHYSICAL cores, the same bound
    `_default_workers` uses.

    Falls back to the static `OCR_JOBS` if the counter is missing or unreadable: a
    thread-count hint must never be the thing that fails a file."""
    if _OCR_REMAINING is None or _OCR_CORES <= 0:
        return OCR_JOBS
    try:
        remaining = int(_OCR_REMAINING.value)
    except Exception:
        return OCR_JOBS
    inflight = min(_OCR_WORKERS or _OCR_CORES, remaining)
    return max(1, _OCR_CORES // max(1, inflight))


def _ocr_jobs_for(pages: int = 0, size_bytes: int = 0) -> int:
    """Thread budget one file DESERVES, from its own size. Independent of the queue, so it is
    the same on every run and — the point — it is already large when a huge file STARTS,
    rather than becoming large once the batch drains, by which time the file has been running
    single-threaded for hours.

    Page count is the cost proxy; bytes are the fallback, because some sources cannot be
    opened at all to be counted (measured: pypdf raises AttributeError('NullObject') on the
    1990 RX7 section manuals). Neither may raise: a thread-count hint must never be the thing
    that fails a file."""
    cores = _OCR_CORES if _OCR_CORES > 0 else (os.cpu_count() or 4)
    if pages <= 0:
        mb = (size_bytes or 0) / (1024 * 1024)
        if mb >= 50:
            return max(1, cores)
        if mb >= 10:
            return max(2, cores // 2)
        if mb >= 2:
            return min(2, max(1, cores))
        return 1
    if pages >= OCR_PAGES_LARGE:
        return max(1, cores)
    if pages >= OCR_PAGES_MEDIUM:
        return max(2, cores // 2)
    if pages >= OCR_PAGES_SMALL:
        return min(2, max(1, cores))
    return 1


def _ocr_jobs_budget(src_p=None, pages: int = 0) -> int:
    """What to actually hand a step: the larger of what this file deserves and what the
    draining queue allows, capped at PHYSICAL cores (the bound `_default_workers` uses).

    Taking the max keeps both fixes live — a big file gets its share immediately, and a run of
    small files still opens up at the tail, which is what `_ocr_jobs_now` was written for."""
    size = 0
    if pages <= 0 and src_p is not None:
        try:
            pages = _page_count(Path(src_p))
            size = Path(src_p).stat().st_size
        except Exception:
            pages, size = 0, 0
    want = max(_ocr_jobs_for(pages, size), _ocr_jobs_now())
    cap = _OCR_CORES if _OCR_CORES > 0 else want
    return max(1, min(want, cap))


def _claim_threads(want: int) -> int:
    """Take up to `want` threads from the shared budget and return how many were granted.

    Clamps, never blocks: if the budget is spent this returns 1 and the step runs narrow.
    Waiting here would trade a slow file for a stalled one, and the stall watchdog reads no
    progress from a process that has not been allowed to start."""
    want = max(1, int(want))
    if _OCR_TOKENS is None or _OCR_CORES <= 0:
        return want
    cap = max(1, int(_OCR_CORES * OVERSUBSCRIBE))
    try:
        with _OCR_TOKENS.get_lock():
            free = cap - int(_OCR_TOKENS.value)
            take = want if want <= free else max(1, free)
            _OCR_TOKENS.value = int(_OCR_TOKENS.value) + take
        return take
    except Exception:
        return want


def _release_threads(n: int) -> None:
    """Hand threads back. Floored at 0 so a lost or double release can only ever make the
    budget look FREER, never permanently smaller — an accounting slip must not silently
    shrink every later file to one thread."""
    if _OCR_TOKENS is None or n <= 0:
        return
    try:
        with _OCR_TOKENS.get_lock():
            _OCR_TOKENS.value = max(0, int(_OCR_TOKENS.value) - int(n))
    except Exception:
        pass


@contextlib.contextmanager
def _gpu_turn():
    """Hold the pool's GPU lock for one OCR call when the engine is in GPU_SERIAL_ENGINES;
    a no-op otherwise, and outside a pool. Waiting here cannot trip the stall watchdog: OCR
    runs without one (ocrmypdf reports no progress), and the wait comes before any step
    that has a watchdog. Take it BEFORE `_threads`, so a waiting file does not sit on a
    thread budget the running steps could use."""
    if _GPU_LOCK is None or OCR_ENGINE not in GPU_SERIAL_ENGINES:
        yield
        return
    with _GPU_LOCK:
        yield


@contextlib.contextmanager
def _threads(want: int):
    """Hold a thread grant for the duration of one step. The release is in a `finally` so a
    crashed, stalled or killed step cannot leak its share and starve the rest of the run."""
    got = _claim_threads(want)
    try:
        yield got
    finally:
        _release_threads(got)


def _init_worker(ocr_jobs: int = 1, cores: int = 0, workers: int = 0, remaining=None,
                 tokens=None, ocr_engine: str = 'tesseract', paddle_dpi: int = 0,
                 gpu_lock=None):
    """Worker start-up: run below normal priority, tell ocrmypdf how many threads it may
    use in THIS process, and capture library logging so it stops leaking to the shared
    stderr. The pool parallelises across files, so the thread budget is the machine's cores
    divided among the workers — that keeps a short run (fewer files than cores) from leaving
    most of the CPU idle. The log capture must be installed HERE: the pool is processes, so
    a handler attached in the parent cannot see a child's records.

    `remaining` is the parent's live count of files still outstanding — a shared
    `multiprocessing.Value`, which survives Windows spawn precisely because it is passed
    through process creation (`initargs`). It has to arrive here, since this is the only hook
    the pool offers, but it is READ per OCR call by `_ocr_jobs_now`: a budget fixed at start
    is wrong by the end of the run, which is the bug this exists to fix.

    `tokens` is the matching shared tally of threads already promised to running steps, so
    per-file budgets derived independently in six processes cannot add up to more work than
    the machine has (see `_claim_threads`).

    `gpu_lock` is the pool-wide lock `_gpu_turn` takes around each OCR call of a
    GPU_SERIAL_ENGINES engine."""
    global OCR_JOBS, _OCR_CORES, _OCR_WORKERS, _OCR_REMAINING, _OCR_TOKENS, OCR_ENGINE
    global PADDLE_DPI, _GPU_LOCK
    OCR_ENGINE = ocr_engine
    _GPU_LOCK = gpu_lock
    PADDLE_DPI = max(0, int(paddle_dpi))
    OCR_JOBS = max(1, int(ocr_jobs))
    _OCR_CORES = max(0, int(cores))
    _OCR_WORKERS = max(0, int(workers))
    _OCR_REMAINING = remaining
    _OCR_TOKENS = tokens
    _install_lib_log_capture()
    set_below_normal_priority()


def set_below_normal_priority() -> bool:
    """Lower this process (and thus its subprocess children, which inherit it at creation) to
    below-normal priority so long runs keep the machine responsive. True if it took effect.

    The Win32 types MUST be declared. Without them `GetCurrentProcess` defaults to a c_int
    restype, so its pseudo-handle comes back as 32-bit -1 and reaches the 64-bit HANDLE
    parameter as 0x00000000FFFFFFFF — measured: SetPriorityClass returned 0 with
    GetLastError() 6 (ERROR_INVALID_HANDLE), and every run stayed at NORMAL while the
    `except: pass` hid it. Priority is a courtesy to the rest of the machine, so a failure
    must never raise — but it must be reportable, hence the bool."""
    try:
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL('kernel32', use_last_error=True)
            k.GetCurrentProcess.restype = wintypes.HANDLE
            k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k.SetPriorityClass.restype = wintypes.BOOL
            return bool(k.SetPriorityClass(k.GetCurrentProcess(), 0x00004000))
        os.nice(10)
        return True
    except Exception:
        return False


def _say(*a, **k):
    """print() that never aborts a long run if stdout is gone (the reader end of a
    pipe closed, terminal detached, etc.). A dropped progress line must not kill the
    batch — the per-file report CSV is the durable record, the console is just a view."""
    try:
        print(*a, **k)
    except (BrokenPipeError, OSError):
        pass


# Library warnings are per-file evidence, so they are captured and reported against the
# file — not left to leak. Caps keep one pathological PDF from bloating the report.
_LIB_LOG_MAXLEN = 200
_LIB_LOG_MAXN = 20


class _LibLogCapture(logging.Handler):
    """Collects WARNINGs from pypdf/pikepdf/PIL instead of letting them reach stderr."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records = []

    def emit(self, record):
        try:
            self.records.append((record.name, record.getMessage()))
        except Exception:
            pass


_LIB_CAPTURE = None


def _install_lib_log_capture():
    """Attach the capture handler to the ROOT logger, once per process.

    This is what stops the noise: with no handler anywhere, Python falls back to
    `logging.lastResort`, a bare stderr StreamHandler whose format is just the message —
    no logger name, no level, no file. Six worker processes inherit one stderr and write
    to it unlocked, so those lines interleave across files and cannot be traced afterwards.
    Attaching any root handler bypasses lastResort, and doing it on the root logger catches
    pikepdf and PIL too, not only pypdf."""
    global _LIB_CAPTURE
    if _LIB_CAPTURE is None:
        _LIB_CAPTURE = _LibLogCapture()
        root = logging.getLogger()
        root.addHandler(_LIB_CAPTURE)
        if root.level == logging.NOTSET or root.level > logging.WARNING:
            root.setLevel(logging.WARNING)
    return _LIB_CAPTURE


def _drain_lib_logs(label: str = '', verbose: bool = False) -> list:
    """Empty the capture into a deduped `(logger, message, count)` tally."""
    cap = _install_lib_log_capture()
    counts = {}
    for name, msg in cap.records:
        key = (name, msg[:_LIB_LOG_MAXLEN])
        counts[key] = counts.get(key, 0) + 1
    cap.records.clear()
    tally = []
    for (name, msg), n in list(counts.items())[:_LIB_LOG_MAXN]:
        tally.append((name, msg, n))
        if verbose:
            _say(f'      {label} | {name}: {msg}' + (f'  (x{n})' if n > 1 else ''))
    return tally


@contextlib.contextmanager
def _lib_logs(label: str, verbose: bool = False):
    """Capture library warnings raised while handling ONE file.

    Yields a list that, on exit, holds `(logger, message, count)` deduped — ready to travel
    back to the parent on the result dict, into the report CSV and the run log. With
    `verbose` each one is also echoed to the console prefixed by the file it belongs to."""
    _install_lib_log_capture().records.clear()
    tally = []
    try:
        yield tally
    finally:
        tally.extend(_drain_lib_logs(label, verbose))


def _warns_text(warns) -> str:
    """One-cell rendering of a warning tally for the report CSV."""
    return '; '.join(f'{n}x {name}: {msg}' for name, msg, n in (warns or []))


def _sweep_stale_scratch(max_age_h: float = 6.0) -> None:
    """Remove leftover render-scratch dirs (jb_* / jbprev_*) in the system temp dir left
    behind by a prior run whose worker was OS-KILLED (OOM, BrokenProcessPool, task kill) —
    a killed process skips its `finally` cleanup, so scratch can pile up to many GB. Only
    dirs untouched for `max_age_h` hours are removed, so a concurrently-running instance's
    ACTIVE scratch (files are being written, mtime stays fresh) is never disturbed."""
    tmp = Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_h * 3600
    n = freed = 0
    for d in list(tmp.glob('jb_*')) + list(tmp.glob('jbprev_*')):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                freed += sum(f.stat().st_size for f in d.rglob('*') if f.is_file())
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except Exception:
            pass
    if n:
        _say(f'(swept {n} stale scratch dir(s) from earlier interrupted runs, '
             f'~{freed/1e9:.1f} GB reclaimed)')


def _ocrmypdf_ok():
    try:
        return subprocess.run(OCRMYPDF + ['--version'],
                              capture_output=True, timeout=120).returncode == 0
    except Exception:
        return False


def _paddle_error() -> str:
    """'' if ocrmypdf can load the paddle plugin, else why not."""
    return _plugin_error(PADDLE_PLUGIN)


def _plugin_error(plugin: Path) -> str:
    """'' if ocrmypdf can load the engine plugin `plugin`, else why not.

    Asked of the ocrmypdf this tool will actually run, not of this interpreter: OCRMYPDF can
    be a console script from another environment, and a package installed here would then
    prove nothing. The plugin imports its dependencies when loaded, so `--version` with it
    loaded is the whole test."""
    if not plugin.exists():
        return f'{plugin.name} is missing beside {Path(__file__).name}'
    try:
        r = subprocess.run(OCRMYPDF + ['--plugin', str(plugin), '--version'],
                           capture_output=True, text=True, timeout=120)
    except Exception as ex:
        return repr(ex)
    if r.returncode == 0:
        return ''
    lines = [x.strip() for x in ((r.stderr or '') + (r.stdout or '')).splitlines() if x.strip()]
    return lines[-1][:200] if lines else f'ocrmypdf exited {r.returncode}'


def check_tools(want_ocr: bool, ocr_engine: str = 'tesseract'):
    """Return an error string if a required tool is missing, else None."""
    if not GS:
        return ('Ghostscript not found. Install it (ghostscript.com / apt install '
                'ghostscript / brew install ghostscript) and put it on PATH, or set env JBIG2_GS.')
    if not JBIG:
        return ('jbig2enc not found. Install it and put `jbig2` on PATH (or set env JBIG2_BIN). '
                'Linux: apt install jbig2enc  |  macOS: brew install jbig2enc  |  '
                'Windows: github.com/agl/jbig2enc/releases (unzip, add bin/ to PATH).')
    if not WRAP:
        return (f'jbig2topdf.py wrapper missing (expected in {SCRIPT_DIR / "tools"}). '
                'It ships with this repo — restore tools/jbig2topdf.py.')
    if want_ocr:
        if not shutil.which('tesseract'):
            return ('Tesseract not found (needed for OCR). Install it '
                    '(choco install tesseract / winget install UB-Mannheim.TesseractOCR), '
                    'or run with --no-ocr.')
        if not _ocrmypdf_ok():
            return 'ocrmypdf not available (pip install ocrmypdf), or run with --no-ocr.'
        if ocr_engine == 'paddle':
            why = _paddle_error()
            if why:
                return (f'--ocr-engine paddle: ocrmypdf cannot load the plugin ({why}). '
                        'Install `pip install rapidocr onnxruntime` into the environment '
                        'ocrmypdf runs from (onnxruntime-directml or onnxruntime-gpu instead '
                        'of onnxruntime to use a GPU).')
        if ocr_engine == 'yomitoku':
            why = _plugin_error(YOMITOKU_PLUGIN)
            if why:
                return (f'--ocr-engine yomitoku: ocrmypdf cannot load the plugin ({why}). '
                        'Install it into the environment ocrmypdf runs from as '
                        'requirements-yomitoku.txt describes (not a plain `pip install '
                        'yomitoku`: on Python 3.14 that installs the old 0.4.1). YomiToku is '
                        'free for non-commercial use only (CC BY-NC-SA 4.0).')
    return None


def _validate_numeric_args(args) -> str:
    """Return an error string if a numeric option is out of a sane range, else None.
    Catches typos/mistakes early with a clear message instead of a confusing failure
    deep in a subprocess (Ghostscript, jbig2enc, Tesseract) partway through a run."""
    checks = [
        (args.dpi > 0, '--dpi must be > 0'),
        (args.workers >= 1, '--workers must be >= 1'),
        (1 <= args.jpeg_quality <= 100, '--jpeg-quality must be between 1 and 100'),
        (0 <= args.reencode_jpeg <= 100, '--reencode-jpeg must be between 0 (off) and 100'),
        (args.sauvola_k > 0, '--sauvola-k must be > 0'),
        (args.min_size >= 0, '--min-size must be >= 0'),
        (0.0 <= args.photo_threshold <= 1.0, '--photo-threshold must be between 0 and 1'),
        (args.photo_dpi >= 0, '--photo-dpi must be >= 0 (0 = keep render dpi)'),
        (0.0 <= args.min_savings <= 1.0, '--min-savings must be between 0 and 1'),
        (args.photo_descreen >= 0, '--photo-descreen must be >= 0 (0 = off)'),
        (args.timeout >= 0, '--timeout must be >= 0 (0 = no timeout)'),
        (args.min_free_gb >= 0, '--min-free-gb must be >= 0 (0 = disabled)'),
        (args.limit >= 0, '--limit must be >= 0 (0 = no limit)'),
        (args.paddle_dpi >= 0, '--paddle-dpi must be >= 0 (0 = native resolution)'),
        (not args.paddle_dpi or args.ocr_engine == 'paddle',
         '--paddle-dpi only applies with --ocr-engine paddle'),
        (not (args.replace_text and args.no_ocr),
         '--replace-text needs OCR; it cannot be combined with --no-ocr'),
    ]
    bad = [msg for ok, msg in checks if not ok]
    return '; '.join(bad) if bad else None


# ── Per-page cleanup ─────────────────────────────────────────────────────────

def _flatten_bg(g: np.ndarray, win: int, f: int = 4) -> np.ndarray:
    """Flatten uneven paper: estimate the background field (grey-closing fills the
    ink/detail, a box blur smooths what's left) and divide the page by it, so a
    yellow cast, binding-shadow washes and edge darkening all normalise toward white.
    Returns uint8 gray. Large detail (e.g. a photo) exceeds the window and is kept.

    The background field is low-frequency, so it is estimated on an f× downscaled
    copy and upscaled back — on large-format pages (tens of MP) this is several times
    faster than grey-closing at full resolution, for a pixel-identical result (the
    divide itself stays full-res)."""
    h, w = g.shape
    sm = np.asarray(Image.fromarray(g).resize((max(1, w // f), max(1, h // f)), Image.BILINEAR))
    ws = max(3, round(win / f))
    bg = ndimage.grey_closing(sm, size=(ws, ws)).astype(np.float32)
    bg = np.maximum(ndimage.uniform_filter(bg, ws), 1.0)
    bg = np.asarray(Image.fromarray(np.clip(bg, 0, 255).astype(np.uint8))
                    .resize((w, h), Image.BILINEAR)).astype(np.float32)
    return np.clip(g.astype(np.float32) / np.maximum(bg, 1.0) * 255.0, 0, 255).astype(np.uint8)


def _sauvola_ink(g: np.ndarray, win: int, k: float, R: float = 128.0) -> np.ndarray:
    """Sauvola local adaptive threshold: T = m*(1 + k*(s/R - 1)) with local mean m
    and std s over a `win`-px window (O(1)/px via box filters). Returns a boolean ink
    mask (True where ink). Because the cutoff adapts per region, faint low-contrast
    strokes survive where a single global threshold erodes them, and a mid-gray wash
    resolves cleanly instead of breaking into salt-and-pepper speckle."""
    gf = g.astype(np.float32)   # float32 halves the box-filter cost; precision is ample here
    m = ndimage.uniform_filter(gf, win)
    s = np.sqrt(np.maximum(ndimage.uniform_filter(gf * gf, win) - m * m, 0.0))
    return g < m * (1.0 + k * (s / R - 1.0))


def binarize_png(path: Path, min_size: int, despeckle: bool, dpi: int,
                 sauvola_k: float = 0.30, ink_floor: int = 100):
    """In place: turn a grayscale page PNG into a 1-bit PNG via background-flatten +
    Sauvola adaptive threshold, so low-contrast/yellowed scans keep their faint
    strokes and dotted leaders and a gray wash doesn't speckle. Then optionally drops
    black connected components smaller than min_size px (scan speckle). Window sizes
    scale with dpi. ink_floor: any flattened pixel darker than this is forced to ink —
    Sauvola alone HOLLOWS OUT solid-black interiors (bold display type, filled tabs)
    because a big uniform-dark area has ~no local variance, so this floor keeps
    blacks solid."""
    g = np.asarray(Image.open(path).convert('L'))
    flat_win = max(21, round(dpi * 0.30))  # ~background/paper scale
    sauv_win = max(15, round(dpi * 0.20))  # ~a few characters
    flat = _flatten_bg(g, flat_win)
    ink = _sauvola_ink(flat, sauv_win, sauvola_k)
    ink |= flat < ink_floor                # keep solid-black fills solid
    if despeckle:
        # min_size is an AREA, so it must scale with dpi^2 or it stops meaning
        # "speckle" and starts meaning "punctuation". A period is ~4-9 px at 200 dpi
        # but ~9-20 px at 300: a flat 10 px floor deleted 31% of the ink on a 200-dpi
        # page here — 137 periods/colons/i-dots inside the text vs 4 actual specks.
        # min_size is calibrated at 300 dpi (-> 4 px at 200, 18 px at 400).
        ms = max(1, round(min_size * (dpi / 300.0) ** 2))
        lbl, _ = ndimage.label(ink, structure=_STRUCT8)
        counts = np.bincount(lbl.ravel())
        small = np.where(counts < ms)[0]
        small = small[small != 0]
        if small.size:
            ink = ink & ~np.isin(lbl, small)
    arr = np.where(ink, 0, 255).astype('uint8')
    Image.fromarray(arr).convert('1').save(path)


def _paper_envelope(g: np.ndarray, f: int = 8) -> np.ndarray:
    """Smooth BRIGHT-paper estimate that survives large solid-dark regions: on an f×
    downscaled copy take a wide local maximum (≈ paper luminance, which fills even big
    black fills), smooth it, upscale. Dividing a page by this normalises paper→white and
    lighting/shadow gradients WITHOUT washing solid blacks (dark / bright stays dark) —
    a small-window background estimate instead divides a big black fill by itself → gray."""
    h, w = g.shape
    small = np.asarray(Image.fromarray(g).resize((max(1, w // f), max(1, h // f))))
    env = ndimage.grey_dilation(small, size=31)
    env = ndimage.uniform_filter(env.astype(np.float32), 31)
    bg = np.asarray(Image.fromarray(env.astype(np.uint8)).resize((w, h))).astype(np.float32)
    return np.maximum(bg, 1.0)


def _soft_levels(norm: np.ndarray, bp: float = 0.28, wp: float = 0.98,
                 knee: float = 0.85) -> np.ndarray:
    """Contrast curve for photo/mixed pages. Linearly map [bp, wp] -> [0, 1] (the black
    point bp deepens shadows = more contrast, less 'washed'), but SOFT-KNEE the highlights
    above `knee` so a photograph's bright tones roll off gently toward white instead of a
    hard clip to paper-white — a hard white-point blows out the photo's light detail (sky/
    chrome/background). Input `norm` is the page divided by its paper envelope (~1.0=paper)."""
    x = np.clip((norm - bp) / (wp - bp), 0.0, 1.2)
    hi = x > knee
    x[hi] = knee + (1 - knee) * (1 - np.exp(-(x[hi] - knee) / (1 - knee)))
    return np.clip(x, 0.0, 1.0)


def _clean_paper(g: np.ndarray, dpi: int, descreen: float = 0.6) -> np.ndarray:
    """Whiten the paper on a photo/mixed page: optionally DESCREEN (a mild gaussian that
    merges the scan's halftone dot grain into smooth tone — less 'dithering', smaller
    JPEG, negligible line softening; sigma scales with dpi, 0 disables), flat-field
    divide by a bright-paper envelope (removes the yellow cast and uneven lighting while
    keeping solid blacks black), apply a soft-levels tone curve (contrast without blowing
    out the photo's highlights), and blank a dark scan-edge border. g / return: uint8 gray."""
    if descreen > 0:
        g = ndimage.gaussian_filter(g, descreen * dpi / 150.0)
    bg = _paper_envelope(g)
    out = (_soft_levels(g.astype(np.float32) / bg) * 255.0).astype(np.uint8)
    H, W = out.shape
    m = max(4, int(min(H, W) * 0.02))
    for strip in (np.s_[:m, :], np.s_[-m:, :], np.s_[:, :m], np.s_[:, -m:]):
        if (out[strip] < 110).mean() > 0.4:  # a mostly-dark margin = scan-edge shadow
            out[strip] = 255
    return out


def photo_coverage(gray, dpi: int) -> float:
    """Fraction of the page covered by dense continuous-tone TILES. A whole-page
    average misses a photo that only fills part of an otherwise-blank page, so we
    tile (~0.85 inch) and count tiles that are mostly mid-tone. High on any page
    containing a photo (even partial); ~0 on pure line-art/text.

    Takes the grayscale ARRAY, not a path: the page is rendered once, at source
    resolution and in colour, and every check reads that one render."""
    a = gray if isinstance(gray, np.ndarray) else np.asarray(Image.open(gray).convert('L'))
    mid = ((a >= 40) & (a <= 215)).astype(np.float32)
    tile = max(32, round(0.85 * dpi))
    H, W = mid.shape
    ny, nx = H // tile, W // tile
    if ny == 0 or nx == 0:
        return float(mid.mean())
    blocks = mid[:ny * tile, :nx * tile].reshape(ny, tile, nx, tile).mean(axis=(1, 3))
    return float((blocks > 0.35).mean())


def _is_color(a: np.ndarray) -> bool:
    """True if the page has genuine colour, robust to a uniform yellow/sepia paper
    cast. White-balance each channel to its 95th percentile (removing the cast), then
    require real chroma on actual marks (non-near-white pixels). A sepia B&W scan goes
    neutral -> False; a colour cover/diagram keeps its saturation -> True. (A naive
    max-minus-min test flags every yellowed page as 'colour'.) a: HxWx3 int array."""
    a = a.astype(np.float32)
    wp = np.maximum(np.percentile(a.reshape(-1, 3), 95, axis=0), 1.0)
    b = np.clip(a * (255.0 / wp), 0, 255)
    mx, mn = b.max(2), b.min(2)
    marks = mn < 200
    if int(marks.sum()) < 50:
        return False
    chroma = (mx - mn)[marks]
    # (a) A SMALL amount of strongly saturated ink still means "colour-coded": a wiring
    # diagram that is mostly a black text table but has a few vivid red/blue/yellow wires
    # carries its meaning in those wires. Judging by SHARE of ink alone missed exactly
    # that case (a real Chrysler diagram: 5.5% coloured -> binarized, colour destroyed).
    # Measured separation is wide: non-colour scans reach 0.0019 / 66 px of chroma>60,
    # while every genuinely colour page starts at 0.053 / 2875 px.
    strong = chroma > 60
    if int(strong.sum()) >= 500 and float(strong.mean()) > 0.01:
        return True
    # (b) broadly colourful page (pastel/faded colour spread over much of the ink)
    return float((chroma > 45).mean()) > 0.06


def _render_color(src_p: Path, page_no: int, out_png: Path, dpi: int) -> bool:
    """Render one page to a full-colour (png16m / RGB) PNG at `dpi`. True on success."""
    subprocess.run([GS, '-sDEVICE=png16m', f'-r{dpi}', f'-dFirstPage={page_no}',
                    f'-dLastPage={page_no}', '-dNOPAUSE', '-dBATCH', '-dQUIET',
                    _GS_INTERPOLATE,
                    '-sOutputFile=' + str(out_png), win_long(src_p)], capture_output=True)
    return out_png.exists()


_GRAY_CS = {'/DeviceGray', '/CalGray'}  # colour spaces that can NEVER carry colour


def _page_color_capable(page) -> bool:
    """Cheap METADATA pre-filter (no pixels): COULD this page contain colour?

    Walks the page's image XObjects (recursing into Form XObjects) and inspects each
    image's /ColorSpace. Returns True as soon as ANY image is colour-capable
    (DeviceRGB/CMYK/Lab, Indexed/Separation/DeviceN, or ICCBased with N>=3), so a big
    gray scan with a small colour inset still gets probed. 'When unsure, probe': also
    True on a parse error, when `page` is None, or when no image is found — because a
    wrong 'gray' verdict silently destroys colour (the exact bug this guards), whereas
    a wrong 'colour' verdict only costs one cheap probe render. Returns False only when
    image(s) were found and ALL resolve as confidently gray / 1-bit — the common
    grayscale scan, which then keeps the fast bitonal path with no colour render."""
    if page is None:
        return True

    def cs_is_color(cs) -> bool:
        try:
            cs = cs.get_object() if hasattr(cs, 'get_object') else cs
        except Exception:
            return True
        if isinstance(cs, (list, tuple)) and cs:
            head = str(cs[0])
            if head == '/ICCBased':
                try:
                    return int(cs[1].get_object().get('/N', 3)) >= 3
                except Exception:
                    return True
            if head in ('/Indexed', '/Separation', '/DeviceN'):
                return True   # palette / separation may carry colour -> let _is_color arbitrate
            return head not in _GRAY_CS
        return str(cs) not in _GRAY_CS

    found = [False]
    color = [False]

    def walk(res, depth=0):
        if not res or depth > 4:
            return
        try:
            xo = res.get_object().get('/XObject')
            if not xo:
                return
            xo = xo.get_object()
            for name in xo:
                obj = xo[name].get_object()
                sub = obj.get('/Subtype')
                if sub == '/Image':
                    found[0] = True
                    if obj.get('/ImageMask'):
                        continue          # 1-bit stencil -> not colour
                    if cs_is_color(obj.get('/ColorSpace')):
                        color[0] = True
                elif sub == '/Form':
                    walk(obj.get('/Resources'), depth + 1)
        except Exception:
            color[0] = True               # unsure -> probe

    try:
        walk(page.get('/Resources'))
    except Exception:
        return True
    return color[0] or not found[0]


def _page_has_color(work: Path, src_p: Path, page_no: int, dpi: int) -> bool:
    """Authoritative COLOUR test for a low-coverage line-art page: render it in colour
    at a low DPI via Ghostscript and run the cast-robust _is_color() test. We render
    (not extract via pypdf) deliberately — pypdf silently MIS-decodes Indexed/palette
    images (drops the lookup table -> a gray-looking fallback -> false 'not colour',
    which would re-binarize the very colour diagrams this guards); Ghostscript applies
    the palette/ICC correctly. Gated by the cheap _page_color_capable() pre-filter, so
    plain DeviceGray scans never reach here."""
    cpng = work / f'cl{page_no}.png'
    got = _render_color(src_p, page_no, cpng, min(dpi, COLOR_PROBE_DPI))
    res = _is_color(np.asarray(Image.open(cpng).convert('RGB')).astype(np.int16)) if got else False
    cpng.unlink(missing_ok=True)
    return res


def classify_page(png: Path, page_no: int, src_p: Path, work: Path, dpi: int,
                  detect_photos: bool, photo_thresh: float, photo_dpi: int,
                  blank_ink: float = 0.0008, page=None,
                  boiler=frozenset()) -> PageClass:
    """Route one rendered grayscale page to a PageType. Cheap signals: ink fraction
    (BLANK), tiled continuous-tone coverage (PHOTO vs LINE), a colour render + cast-
    robust colour test for photo pages (PHOTO_GRAY vs PHOTO_COLOR), and — critically —
    a colour probe on LOW-coverage line art so a colour wiring diagram / schematic is
    routed to PT_COLOR_LINE (lossless pass-through) instead of being binarized to b&w.
    The photo colour PNG is rendered once and handed to the strategy via color_png.

    `page` is the source PdfReader page (for the cheap colourspace pre-filter); callers
    that classify many pages should pass it (one reader) — else it is loaded on demand.

    A page is only BLANK when it has neither ink NOR continuous-tone coverage: bright
    colour pages (an orange/pastel cover) convert to a grayscale luminance that is all
    >= 100, so the ink test alone would call them blank and destroy them as bitonal —
    the coverage guard keeps them on the photo/colour path."""
    if page is None:
        try:
            page = PdfReader(str(src_p)).pages[page_no - 1]
        except Exception:
            page = None

    # BORN-DIGITAL / VECTOR page (TOC, nav, text — no full-page raster) inside an
    # otherwise-scanned PDF: never rasterize it. Pass it through untouched so its vector
    # text, colour and hyperlinks survive (rasterizing to b&w destroys all three).
    if page is not None:
        try:
            # no full-page raster -> a born-digital page (a bare image on an oversized
            # page reads low but is still a scan: `_is_bare_image_page`)
            if _largest_image_dpi(page) < VECTOR_DPI_FLOOR and not _is_bare_image_page(page):
                return PageClass(PT_VECTOR, None)
            # OR: real VISIBLE text drawn over a background scan. Rasterising would
            # destroy publisher text that OCR cannot faithfully reproduce, so this page
            # is passed through too. An invisible (mode 3) OCR layer does NOT count —
            # that we can and do regenerate — and neither does a repeated stamp: a
            # watermark over 100 chars long would make EVERY page of a scanned manual
            # PT_VECTOR, which passes it through uncompressed AND drops it from the OCR
            # render (`skip_pages`), with no report column exposing either.
            if _visible_text_chars(page, boiler=boiler):
                return PageClass(PT_VECTOR, None)
        except Exception:
            pass

    # ONE render feeds every check: it is at the source's own resolution and in colour,
    # so nothing here is judged on a degraded image and nothing needs re-rendering.
    rgb = np.asarray(Image.open(png).convert('RGB'))
    g = np.asarray(Image.fromarray(rgb).convert('L'))
    cov = photo_coverage(g, dpi) if detect_photos else 0.0

    if detect_photos:
        colour = _is_color(rgb.astype(np.int16))
        if cov > photo_thresh:                    # continuous tone -> photo page
            return PageClass(PT_PHOTO_COLOR if colour else PT_PHOTO_GRAY, Path(png))
        if colour:                                # colour LINE ART (wiring diagrams)
            return PageClass(PT_COLOR_LINE, None)

    if float((g < 100).mean()) < blank_ink and cov <= photo_thresh:
        return PageClass(PT_BLANK, None)
    return PageClass(PT_LINE, None)


def photo_seg_pdf(pc: PageClass, out_pdf: Path, work: Path, page_no: int,
                  d: int, quality: int, descreen: float = 0.6, src_dpi: int = 0):
    """Strategy for PHOTO_GRAY / PHOTO_COLOR: JPEG the page render and wrap it to a
    1-page PDF sized (via embedded dpi) to match the bitonal pages. Colour pages are kept
    as-is; grayscale (B&W photo/mixed/stipple) pages get descreen + paper-whitening +
    dark scan-edge cleanup (skipped on a full-bleed photo with little paper).

    THIS is where downsampling happens — the page was rendered at its source resolution
    so every check saw it undegraded, and only now, producing the output, is it reduced
    to `d` dpi. Never upsampled: a page whose source is already below `d` is left alone."""
    im = Image.open(pc.color_png).convert('RGB')
    if src_dpi and d and src_dpi > d:                 # final-encode downsample
        w2 = max(1, round(im.width * d / src_dpi))
        h2 = max(1, round(im.height * d / src_dpi))
        im = im.resize((w2, h2), Image.LANCZOS)
    elif src_dpi and d and src_dpi < d:
        d = src_dpi                                   # don't invent pixels
    if pc.type == PT_PHOTO_COLOR:
        out_im = im
    else:
        g = np.asarray(im.convert('L'))
        if float((g > 200).mean()) > 0.10:  # paper present -> document page, not full-bleed
            g = _clean_paper(g, d, descreen)
        out_im = Image.fromarray(g)
    jpg = work / f'photo{page_no}.jpg'
    out_im.save(jpg, 'JPEG', quality=quality, dpi=(d, d))
    pc.color_png.unlink(missing_ok=True)
    with open(out_pdf, 'wb') as f:
        f.write(img2pdf.convert(str(jpg)))


def _color_line_seg(src_pdf: Path, page_no: int, out_pdf: Path) -> None:
    """Strategy for PT_COLOR_LINE: copy the ORIGINAL page through LOSSLESSLY (no
    re-encode) so a colour wiring diagram keeps its exact colours and crisp lines at a
    tiny size — the whole point of not binarizing it. Falls back to a re-rendered,
    palette-quantized PNG only if the lossless page copy fails (near-never)."""
    try:
        r = PdfReader(str(src_pdf))
        w = PdfWriter()
        w.add_page(r.pages[page_no - 1])
        with open(out_pdf, 'wb') as f:
            w.write(f)
        if out_pdf.stat().st_size > 0:
            return
    except Exception:
        pass
    # fallback: re-render colour, quantize to a small lossless indexed PNG, wrap to PDF
    tmp = out_pdf.with_name(out_pdf.stem + '_clr.png')
    if _render_color(src_pdf, page_no, tmp, 200):
        try:
            Image.open(tmp).convert('RGB').quantize(colors=64).save(tmp, 'PNG', dpi=(200, 200))
        except Exception:
            pass
        with open(out_pdf, 'wb') as f:
            f.write(img2pdf.convert(str(tmp), dpi=200))
    tmp.unlink(missing_ok=True)


def _page_render_dpis(src_p: Path, base_dpi: int, cap: int = MAX_RENDER_DPI) -> list:
    """Per-page render resolution, read from METADATA only (no pixels touched).

    Each page is rendered at its OWN source resolution so no check ever sees a degraded
    image and nothing has to be rendered twice. Floored at `base_dpi` because OCR needs
    the pixels — a 73 dpi scan OCR'd at 73 dpi yielded 11,728 characters against 16,319
    at a sane resolution, and upsampling loses nothing. Capped so a 600 dpi foldout
    cannot produce a multi-gigabyte render.

    Reads the dpi with `include_strips=False`, for the reason `_page_render_dpi` gives: a
    scan stored as full-width strips really is 600 dpi, but rendering it there measured 2x
    the output bytes and 2x the runtime, while image interpolation already recovers the
    hairlines the reduction was breaking — at 7.7% SMALLER output. THIS is the function the
    render loop calls; the singular `_page_render_dpi` only serves the photo re-render, so a
    change made there alone silently does nothing."""
    try:
        r = PdfReader(str(src_p))
        out = []
        for pg in r.pages:
            try:
                d = _largest_image_dpi(pg, include_strips=False)
            except Exception:
                d = 0.0
            out.append(int(max(base_dpi, min(round(d) or base_dpi, cap))))
        return out
    except Exception:
        pass
    # THE LIST IS THE RENDER PLAN, so returning [] here does not mean "no opinion about
    # resolution" -- it means NO PAGES. `_render_windows` then makes one window of zero
    # pages, `_render_jobs` produces no bands, and Ghostscript is never called at all.
    # Measured on the 1,904-page Wrangler YJ, which pypdf cannot open: 0 render jobs
    # planned, 0 pages rendered, and what shipped was the repair fallback's 1-page
    # salvage. Ghostscript itself renders that file perfectly -- pages 1-5 and 1500-1503
    # both come out correct -- so nothing was wrong with the rendering, only with the plan.
    #
    # Fall back to the page count from `_page_count`, which asks pikepdf too. Every page
    # then renders at `base_dpi` rather than at its own: the per-page native-dpi read is an
    # optimisation, and losing it on a file no second reader can measure costs some
    # sharpness on a >base_dpi scan. Rendering the whole document slightly coarse beats
    # rendering none of it.
    n = _page_count(src_p)
    return [base_dpi] * n


RENDER_SHARD_MIN_PAGES = 50

# Ghostscript cannot always SEEK to a high page. Measured on seven large manuals (Avensis
# 2460p, Mirage 2007p, Liberty 1957p, Pajero 1625p, Sigma 1654p/1441p, L400 1159p): every
# one renders `-dFirstPage=1021` fine and dies on `-dFirstPage>=1022` with "Unrecoverable
# error, exit code 255", while rendering the SAME pages sequentially from page 1 succeeds.
#
# This is Ghostscript bug 709436 — a REGRESSION in 10.07.1 (10.06.0 is fine), where objects
# accumulate in the PDF interpreter's loop detector until they hit its cap. Fixed upstream
# in commit f2ba0735d9fd1b69aa901e5cd6d04b56bbc50e38 (2026-06-03) but NOT in any release as
# of 10.07.1, the current one. What decides whether a file trips it is its page tree: a FLAT
# tree (every page a direct kid of root /Pages, as old scanners and our own repair path
# write) walks one object per page and reaches the cap; a balanced tree touches a handful of
# nodes per lookup and never does — which is why some long files are unaffected.
#
# So it cannot be predicted from page count alone, only avoided: a long document is rendered
# window by window, each window extracted to its own PDF, so no page index handed to gs ever
# exceeds this. Independent of the gs version, and worth keeping after the fix ships — the
# cost is one cheap page-copy per window (1441 pages split in 1.7s).
MAX_SEEK_PAGE = 1000


def _render_bands(dpis: list, shards: int) -> list:
    """(first, last, dpi) bands to render, 1-based inclusive.

    Consecutive pages sharing a resolution belong to one Ghostscript call, so a uniformly
    scanned manual is one band; only genuinely mixed documents need several. A band longer
    than `RENDER_SHARD_MIN_PAGES * 2` is then split into up to `shards` roughly equal pieces
    that can render CONCURRENTLY — Ghostscript is single-threaded, so a 2910-page manual
    otherwise renders on one core (measured: 2h20m) while the rest of the box idles.

    Kept a pure function of (dpis, shards) so the split is testable without invoking gs, and
    so `shards=1` reproduces the original bands exactly."""
    if not dpis:
        return []
    bands, start = [], 0
    for i in range(1, len(dpis) + 1):
        if i == len(dpis) or dpis[i] != dpis[start]:
            bands.append((start + 1, i, dpis[start]))     # 1-based, inclusive
            start = i
    if shards <= 1:
        return bands
    out = []
    for first, last, d in bands:
        n = last - first + 1
        # only split what is worth splitting: below two shards' worth, one call is faster than
        # the process starts it would cost.
        k = min(shards, n // RENDER_SHARD_MIN_PAGES)
        if k <= 1:
            out.append((first, last, d))
            continue
        step = -(-n // k)                                  # ceil, so k pieces cover n pages
        for s in range(first, last + 1, step):
            out.append((s, min(s + step - 1, last), d))
    return out


def _extract_pages(src_p: Path, out: Path, first: int, last: int) -> Path:
    """Copy source pages [first..last] (1-based, inclusive) into their own PDF.

    Used to keep every page index handed to Ghostscript small — see `MAX_SEEK_PAGE`. Uses
    pikepdf for the same reason `_qpdf_repair` does: it is already a dependency and it
    rewrites structure rather than re-interpreting content, so nothing is re-encoded."""
    import pikepdf
    with pikepdf.open(str(src_p)) as p:
        q = pikepdf.Pdf.new()
        q.pages.extend(p.pages[first - 1:last])
        q.save(str(out))
    return out


def _render_windows(src_p: Path, work: Path, n_pages: int, size: int = 0) -> list:
    """[(pdf, page_offset, n_pages)] to render — the document itself when it is short
    enough to seek in, otherwise `size`-page slices of it written out as their own PDFs.

    Splitting is cheap next to rendering (a 1441-page, 53 MB manual splits in 1.7 s) and
    it keeps bands concurrent: without it, a document over `MAX_SEEK_PAGE` pages can only
    be rendered as one sequential gs call, which is what the concurrent-band work removed
    (that tail measured 2h20m at 12% CPU on a 2910-page file).

    `size` is resolved here rather than as a default argument so the module constant stays
    changeable at runtime (a default would bind its value at import)."""
    size = size or MAX_SEEK_PAGE
    if n_pages <= size:
        return [(src_p, 0, n_pages)]
    out = []
    for i, a in enumerate(range(0, n_pages, size)):
        cnt = min(size, n_pages - a)
        out.append((_extract_pages(src_p, work / f'w{i:03d}.pdf', a + 1, a + cnt), a, cnt))
    return out


def _render_jobs(windows: list, dpis: list, shards: int) -> list:
    """(pdf, first, last, dpi, page_offset) for every gs call, `first`/`last` being page
    numbers WITHIN that pdf and `page_offset` its position in the source document.

    Kept a pure function of (windows, dpis, shards) for the same reason `_render_bands` is:
    the page arithmetic is where an off-by-one would silently scramble or drop pages, and it
    must be testable without invoking Ghostscript."""
    runs = []
    for wsrc, off, cnt in windows:
        for first, last, d in _render_bands(dpis[off:off + cnt], shards):
            runs.append((wsrc, first, last, d, off))
    return runs


def _render_all(src_p: Path, work: Path, dpis: list, base_dpi: int, timeout: int,
                on_retry=None, shards: int = 0, stats: dict = None) -> bool:
    """Render every page ONCE, in COLOUR, at its own resolution. Ghostscript writes pages as
    it goes, so page count is a live progress signal for the stall watchdog — kept PER BAND,
    so a band is killed only when IT stops producing pages, never for being slow.

    Bands render concurrently (`shards`), because gs itself is single-threaded and the render
    is half the cost of a big manual. The threads here only wait on subprocesses.

    Each band renders into its own directory because Ghostscript restarts its %d counter
    at 1 for every invocation — writing straight into `work` would make one band overwrite
    another's pages. That renumber is also what makes sharding safe: output page numbers come
    from the band's own `first`, not from gs's counter."""
    if not dpis:
        dpis = [base_dpi]
    if shards <= 0:
        shards = _claim_threads(_ocr_jobs_for(len(dpis)))
        release = shards
    else:
        release = 0
    try:
        # Window the document so no page index ever exceeds MAX_SEEK_PAGE, then band each
        # window as before. A short document is one window and behaves exactly as it did.
        try:
            windows = _render_windows(src_p, work, len(dpis))
        except Exception:
            windows = [(src_p, 0, len(dpis))]     # split failed: try seeking anyway
        runs = _render_jobs(windows, dpis, shards)
        if stats is not None:
            stats['bands'] = len(runs)
            stats['shards'] = min(shards, len(runs)) if runs else 0
            if len(windows) > 1:
                stats['windows'] = len(windows)

        def _gs_band(src, sub: Path, first: int, last: int, d: int):
            sub.mkdir(exist_ok=True)
            cmd = [GS, '-sDEVICE=png16m', f'-r{d}', f'-dFirstPage={first}',
                   f'-dLastPage={last}', '-dNOPAUSE', '-dBATCH', '-dQUIET', _GS_INTERPOLATE,
                   '-sOutputFile=' + str(sub / 'p%04d.png'), win_long(src)]
            return _run_retry(lambda: _run_stalled(
                cmd, lambda: len(list(sub.glob('p*.png'))), timeout, text=True))

        def _note(rr, first, last, d, got, want):
            """Keep WHY a band failed. Discarding gs's stderr here left every failure in
            the report as a bare 'render failed', so locating one bad page needed a
            37-minute band replay."""
            if stats is None or 'error' in stats:
                return
            msg = ''
            if rr is None:
                msg = 'no result (killed)'
            elif rr.returncode != 0:
                err = (getattr(rr, 'stderr', '') or '').strip().splitlines()
                msg = f'rc={rr.returncode}' + (f': {err[-1][:120]}' if err else '')
            else:
                msg = f'wrote {got} of {want} pages without an error'
            stats['error'] = f'pages {first}-{last} @ {d}dpi: {msg}'

        def _one(n_band) -> bool:
            n, (wsrc, first, last, d, off) = n_band
            sub = work / f'r{n:04d}'
            rr, tries = _gs_band(wsrc, sub, first, last, d)
            if tries > 1 and on_retry:
                on_retry(tries - 1)
            want = last - first + 1
            got = len(list(sub.glob('p*.png')))
            # A band that returns 0 is a failure; one that returns FEWER pages than asked
            # for without erroring is worse, because it is silent — a 494-page file shipped
            # 432 rendered pages and only the page-loss guard noticed.
            if rr is None or rr.returncode != 0 or got != want:
                _note(rr, off + first, off + last, d, got, want)
                # LAST RESORT: give this band its own document, so gs renders it whole and
                # never seeks. Cheaper and safer than re-rendering the file at a single
                # resolution, which would flatten the per-page dpi this band exists for.
                shutil.rmtree(sub, ignore_errors=True)
                try:
                    solo = _extract_pages(wsrc, work / f'b{n:04d}.pdf', first, last)
                except Exception:
                    return False
                rr2, _ = _gs_band(solo, sub, 1, want, d)
                solo.unlink(missing_ok=True)
                if rr2 is None or rr2.returncode != 0 or len(list(sub.glob('p*.png'))) != want:
                    return False
                if stats is not None:
                    stats['band_solo'] = stats.get('band_solo', 0) + 1
            for k, f in enumerate(sorted(sub.glob('p*.png'))):   # renumber to global index
                f.replace(work / f'p{off + first + k:04d}.png')
            shutil.rmtree(sub, ignore_errors=True)
            return True

        if shards <= 1 or len(runs) == 1:
            # EVERY band, sequentially — a mixed-dpi document has one band per resolution run
            # and all of them must render. Rendering only the first shipped a 43-page manual
            # with 1 page (caught by the page-loss guard, original kept), because a document
            # under the shard floor still has many bands: `_render_bands` returned 16 for it.
            try:
                for n, band in enumerate(runs):
                    if not _one((n, band)):
                        return False
                return True
            except subprocess.TimeoutExpired:
                raise        # a STALL must surface as such, not as a generic failure
            except Exception:
                return False
        # Concurrent bands. A stall in ANY band must still surface as TimeoutExpired rather
        # than a generic failure, so the caller keeps treating stalls and crashes differently.
        stalled, failed = [], False
        with cf.ThreadPoolExecutor(max_workers=min(shards, len(runs))) as tp:
            futs = [tp.submit(_one, nb) for nb in enumerate(runs)]
            for fut in futs:
                try:
                    if not fut.result():
                        failed = True
                except subprocess.TimeoutExpired as ex:
                    stalled.append(ex)
                except Exception:
                    failed = True
        if stalled:
            raise stalled[0]
        return not failed
    finally:
        _release_threads(release)
        for w in work.glob('w*.pdf'):        # window copies: scratch, never output
            w.unlink(missing_ok=True)


def _ocr_render_pdf(work: Path, pngs, page_dpi: dict, base_dpi: int,
                    skip_pages: set) -> tuple:
    """Wrap OUR OWN page renders into a text-free PDF for OCR, returning (pdf, mapping).

    OCR must read the source pixels, never our lossy output — but it does NOT have to
    read the source FILE. Handing ocrmypdf the original forced --force-ocr, because any
    text already on a page makes --skip-text skip it (a bare page number left a 311-page
    manual unsearchable) and --redo-ocr leave an empty text layer behind. --force-ocr then
    rasterised every page a second time, at full resolution, on top of the render we had
    already done — measured as a 2.6x slowdown over the whole run.

    These renders carry NO text by construction, so plain --skip-text OCRs every page,
    and the expensive second rasterisation disappears. Must be called BEFORE the bitonal
    pages are binarised in place — OCR wants the grayscale, not the 1-bit version.
    Vector pages are excluded: they keep the real text they already carry."""
    pages, mapping = [], {}
    for k, name in enumerate(pngs):
        if k in skip_pages:
            continue
        src = work / name
        if not src.exists():
            continue
        d = page_dpi.get(k, base_dpi)
        try:
            one = work / f'ocrin_{k:05d}.pdf'
            with open(one, 'wb') as f:
                f.write(img2pdf.convert(str(src), dpi=d))   # lossless: no re-encode
            mapping[k] = len(pages)
            pages.append(one)
        except Exception:
            continue
    if not pages:
        return None, {}
    out = work / 'ocr_input.pdf'
    try:
        if len(pages) == 1:
            os.replace(str(pages[0]), str(out))
        else:
            w = PdfWriter()
            for pg in pages:
                w.append(str(pg))
            with open(out, 'wb') as f:
                w.write(f)
    except Exception:
        return None, {}
    finally:
        for pg in pages:
            pg.unlink(missing_ok=True)
    return out, mapping


def _page_count(p: Path) -> int:
    """How many pages `p` has, or 0 if nothing here can tell. ASK BOTH READERS.

    Every downstream guard is conditioned on this number being known, so a reader that
    gives up takes the guards down with it. Measured on a 1,904-page ABBYY FineReader 9.0
    manual (1987 Wrangler YJ): pypdf raises AttributeError("'NullObject' object has no
    attribute 'get'") while pikepdf opens it and counts 1,904. That zero skipped the
    page-loss check, made `expect_pages` fall back to the rendered count, and let
    `_audit_output` compare a collapsed 1-page output against a 1 derived from the same
    collapsed render -- so the run destroyed the file and reported "saved 56 MB, failed 0".

    pikepdf is the more tolerant of the two and is already a hard dependency, so it is
    worth the second open on the rare file that needs it; pypdf stays first because it is
    the cheaper read and succeeds on almost everything.
    """
    import pikepdf                       # imported lazily here as everywhere else in this
    try:                                  # module -- a module-level name would be a
        return len(PdfReader(str(p)).pages)   # NameError swallowed by the except below,
    except Exception:                     # which is the very bug this function exists for
        pass
    try:
        with pikepdf.open(str(p)) as pdf:
            return len(pdf.pages)
    except Exception:
        return 0


def _has_acroform(p: Path) -> bool:
    """True if the PDF carries a fillable form. ocrmypdf REFUSES --redo-ocr outright on
    these (InputFileError: 'This PDF has a user fillable form'), which is how a scanned
    manual whose only form field is a stamped note ends up with no text layer at all.

    The test mirrors ocrmypdf's own (pdfinfo/info.py): /AcroForm present AND either a
    non-empty /Fields or an /XFA. Matching it exactly matters — guessing wider would send
    files down the slower donor path for nothing, guessing narrower would still fail."""
    try:
        root = PdfReader(str(p)).trailer['/Root']
        af = root.get('/AcroForm')
        if af is None:
            return False
        af = af.get_object()
        fields = af.get('/Fields')
        fields = fields.get_object() if fields is not None else []
        return bool(len(fields)) or '/XFA' in af
    except Exception:
        return False


# PIL refuses an image over 500 megapixels as a possible decompression bomb, and ocrmypdf
# hits that limit on pages whose declared size is absurd rather than large. Budget below it,
# with headroom for the RGB copy ocrmypdf makes alongside.
_OCR_RASTER_BUDGET_MP = 400.0


def _page_geometry(page) -> tuple:
    """(width_in, height_in, largest_image_px_w, largest_image_px_h) for one source page."""
    try:
        mb = [float(v) for v in page['/MediaBox']]
        w_in, h_in = abs(mb[2] - mb[0]) / 72.0, abs(mb[3] - mb[1]) / 72.0
    except Exception:
        return 0.0, 0.0, 0, 0
    best, bw, bh = 0, 0, 0
    try:
        xo = page['/Resources']['/XObject'].get_object()
        for nm in xo.keys():
            o = xo[nm].get_object()
            if o.get('/Subtype') != '/Image':
                continue
            pw, ph = int(o.get('/Width', 0)), int(o.get('/Height', 0))
            if pw * ph > best:
                best, bw, bh = pw * ph, pw, ph
    except Exception:
        pass
    return w_in, h_in, bw, bh


def _stencil_only_pages(src_p: Path) -> list:
    """1-based numbers of the pages whose every image is an /ImageMask stencil.

    ocrmypdf does not count a stencil as a renderable image, so such a page reads as 0 dpi
    to it. With an engine that hands it a ready OCR tree (the paddle and yomitoku plugins)
    it then builds the text layer at that dpi and divides by it: measured (paddle) on a
    26-page dealer-CD part whose six pages had been re-saved by Illustrator (the scan
    wrapped in a `/Layer` marked-content block, its 1-bit image turned into a stencil),
    `ZeroDivisionError` in ocrmypdf's fpdf renderer, the whole file FAILED with no text
    layer. Tesseract is not affected: its hOCR carries the raster's dpi, which ocrmypdf
    prefers there."""
    import pikepdf
    out = []

    def kinds(res, depth=0):
        got = []
        if res is None or depth > _FORM_MAX_DEPTH:
            return got
        xo = res.get('/XObject') or {}
        for name in list(xo.keys()):
            x = xo[name]
            sub = x.get('/Subtype')
            if sub == '/Image':
                got.append(bool(x.get('/ImageMask', False)))
            elif sub == '/Form':
                got += kinds(x.get('/Resources'), depth + 1)
        return got

    try:
        with pikepdf.open(str(src_p)) as p:
            for k, page in enumerate(p.pages):
                try:
                    masks = kinds(_inherited_resources(page.obj))
                except Exception:
                    continue
                if masks and all(masks):
                    out.append(k + 1)
    except Exception:
        return []
    return out


def _ocrmypdf_raster_mp(src_p: Path, sample: int = 40) -> tuple:
    """(worst_megapixels, page_no, native_dpi) that ocrmypdf would rasterise for OCR.

    It rasterises at `max(image dpi, 400 if the page has text or vector content)` — see
    `get_page_square_dpi` in its `_pipeline`. So a page whose declared size does not match
    its raster gets blown up by whatever ratio separates the two, and the 400 is a FLOOR
    that no CLI option lowers.

    Measured on `180SX_SR20DET.pdf`: its producer laid every image out at one pixel per
    POINT, so 92 of 101 pages declare 70.78 x 97.19 in while holding ~29 MP of scan — a
    native ~60 dpi. At the forced 400 that is 28311 x 38878 = 1,100,675,058 px, which is
    exactly the number PIL refused, and 40x more pixels than the page actually contains.
    Nothing is corrupt: the page box is a unit mistake, not a giant sheet."""
    worst, worst_pg, worst_native = 0.0, 0, 0.0
    try:
        r = PdfReader(str(src_p))
    except Exception:
        return 0.0, 0, 0.0
    n = len(r.pages)
    idxs = range(n) if n <= sample else sorted(
        {round(i * (n - 1) / (sample - 1)) for i in range(sample)})
    for i in idxs:
        try:
            w_in, h_in, bw, bh = _page_geometry(r.pages[i])
        except Exception:
            continue
        if w_in <= 0 or h_in <= 0:
            continue
        native = max(bw / w_in, bh / h_in) if bw and bh else 0.0
        dpi = max(native, 400.0)               # 400 is ocrmypdf's floor, not a choice
        mp = (w_in * dpi) * (h_in * dpi) / 1e6
        if mp > worst:
            worst, worst_pg, worst_native = mp, i + 1, native
    return worst, worst_pg, worst_native


# What an ocrmypdf exit code MEANS. The bare number told a reviewer nothing: measured, a
# report said "exit 3221225477", which is 0xC0000005, an access violation inside the OCR
# engine — a crash, not a bad file. ocrmypdf's own codes are `ocrmypdf.exceptions.ExitCode`;
# the large ones are the Windows status a native crash surfaces as.
_OCRMYPDF_EXIT = {1: 'bad arguments', 2: 'input file problem', 3: 'missing dependency',
                  4: 'produced an invalid PDF', 5: 'file access error',
                  6: 'page already has text', 7: 'a child process failed',
                  8: 'encrypted PDF', 9: 'invalid configuration',
                  10: 'PDF/A conversion failed', 15: 'other error', 130: 'interrupted'}
_WIN_STATUS = {0xC0000005: 'access violation: the OCR engine crashed',
               0xC0000409: 'stack buffer overrun: the OCR engine crashed',
               0xC00000FD: 'stack overflow: the OCR engine crashed',
               0xC0000017: 'out of memory',
               0xC000013A: 'interrupted'}


def _exit_meaning(code: int) -> str:
    """'exit N (what it means)' for an ocrmypdf return code."""
    if code in _OCRMYPDF_EXIT:
        return f'exit {code} ({_OCRMYPDF_EXIT[code]})'
    u = code & 0xFFFFFFFF
    if u in _WIN_STATUS:
        return f'exit {u:#010x} ({_WIN_STATUS[u]})'
    if code < 0:                             # POSIX: killed by a signal
        import signal
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f'signal {-code}'
        return f'killed by {name}' + (' (often the out-of-memory killer)' if -code == 9 else '')
    return f'exit {code}'


def _ocr_failed_err(why: str) -> str:
    """The FAILED row for a file whose OCR produced no text layer: the cause, and what can
    be done about it.

    A failed OCR used to ship the file anyway — compressed, textless, and counted as a
    success. Measured on a 138-page Japanese manual: the OCR engine crashed on every try, the
    run said "processed 1 ... failed 0", and only a column few would read said `failed`. A
    scan's text layer is the half of this tool's output that cannot be added later without
    the original, so a file without one is not finished: the original is kept and the row
    says why."""
    opts = ['clear the cause and re-run it with --retry-failed <report>.csv']
    if OCR_ENGINE in ENGINE_PLUGINS:
        opts.append('--ocr-engine tesseract to OCR it with Tesseract instead')
    opts.append('--no-ocr to process it without a text layer')
    why = why.replace('(OCR FAILED - ', '(').strip()
    return f'OCR failed {why} — original kept. Options: ' + '; '.join(opts)


def _ocr_donor_from_render(src_p: Path, work: Path, language: str, timeout: int,
                           jobs: int) -> tuple:
    """OCR a render made at each page's OWN native dpi, and return (donor_pdf, note).

    For pages ocrmypdf would blow up on. It rasterises at a 400 dpi floor whenever a page
    carries text or vector content, and that floor is not adjustable — so the only way to
    OCR at the resolution the page actually holds is to do the rasterising here and hand
    ocrmypdf a plain image PDF. The render carries no text by construction, so --skip-text
    OCRs every page, and the caller grafts the text onto the untouched original.

    Rendering at NATIVE dpi is the point: it produces exactly the pixels the page has, so
    OCR sees no less detail than the source holds while the raster stays sane (~29 MP
    instead of 1,101 MP on the file this was written for)."""
    try:
        r = PdfReader(str(src_p))
        n = len(r.pages)
    except Exception as ex:
        return None, f' (native-render OCR failed: unreadable source: {ex})'
    pages = []
    for i in range(n):
        w_in, h_in, bw, bh = _page_geometry(r.pages[i])
        if w_in <= 0 or h_in <= 0:
            continue
        native = max(bw / w_in, bh / h_in) if bw and bh else 0.0
        # Clamped: below 72 there is nothing for OCR to read, and above 300 a page with a
        # genuinely huge box would put us back where we started.
        dpi = int(max(72.0, min(native or 200.0, 300.0)))
        while (w_in * dpi) * (h_in * dpi) / 1e6 > _OCR_RASTER_BUDGET_MP and dpi > 72:
            dpi = max(72, int(dpi * 0.75))
        png = work / f'nat_{i:05d}.png'
        png.unlink(missing_ok=True)
        try:
            subprocess.run([GS, '-sDEVICE=pnggray', f'-r{dpi}', '-dNOPAUSE', '-dBATCH',
                            '-dQUIET', f'-dFirstPage={i + 1}', f'-dLastPage={i + 1}',
                            _GS_INTERPOLATE, '-sOutputFile=' + str(png),
                            win_long(src_p)], capture_output=True, timeout=timeout or 600)
        except Exception:
            continue
        if not png.exists() or not png.stat().st_size:
            continue
        one = work / f'natin_{i:05d}.pdf'
        try:
            with open(one, 'wb') as f:
                f.write(img2pdf.convert(str(png), dpi=dpi))
            pages.append(one)
        except Exception:
            pass
        finally:
            png.unlink(missing_ok=True)
    if len(pages) != n:
        return None, (f' (native-render OCR failed: rendered {len(pages)} of {n} pages)')
    merged = work / 'native_render.pdf'
    try:
        w = PdfWriter()
        for one in pages:
            w.append(str(one))
        with open(merged, 'wb') as f:
            w.write(f)
    except Exception as ex:
        return None, f' (native-render OCR failed: merge: {ex})'
    out = work / 'native_ocr.pdf'
    eargs, enote = _engine_args(language)
    with _gpu_turn():
        r2, _tries = _run_retry(lambda: subprocess.run(
            OCRMYPDF + eargs + ['--language', language, '--optimize', '0', '--output-type',
                                'pdf', '--skip-text', '--quiet', '--jobs', str(jobs),
                                str(merged), str(out)],
            capture_output=True, text=True))
    if r2 is None or r2.returncode != 0 or not out.exists() or not out.stat().st_size:
        tail = ''
        if r2 is not None:
            lines = [x.strip() for x in ((r2.stderr or '') + (r2.stdout or '')).splitlines()
                     if x.strip()]
            tail = f' {_exit_meaning(r2.returncode)}' + (f': {lines[-1][:160]}' if lines else '')
        return None, f' (native-render OCR failed{tail})'
    return out, enote


def _inherited_stream_errors(src_p: Path, out_p: Path):
    """The output's undecodable streams, when EVERY reason ocrmypdf has to call `out_p` invalid is
    a stream byte-identical to one in `src_p` that fails the same check there; else None.

    ocrmypdf exits 4 ("The generated PDF is INVALID") when any stream of its output fails to
    decode, including images it never touched. Measured on a 413-page 1993 service highlights
    scan: its two covers are JPEG 2000 that Pillow's OpenJPEG 2.5.4 rejects at every reduction
    ("broken data stream when reading image file") while MuPDF and Ghostscript draw them whole
    and each codestream ends in its EOC marker. Those streams pass through --force-ocr
    unchanged, so the file was FAILED, original kept, unsearchable, over bytes it already had.

    Differential, like the audit: a stream counts as inherited only if its raw bytes equal a
    source stream's and that source stream fails the very check ocrmypdf ran. Anything else
    ocrmypdf would object to -- a stream we changed, a content stream that does not parse, a
    qpdf warning -- returns None and the failure stands."""
    import pikepdf
    try:
        from ocrmypdf._stream_check import _check_stream, check_streams
        from ocrmypdf.helpers import _DiscardingParser
    except Exception:
        return None                       # ocrmypdf moved its checker: no verdict, keep failing
    num = re.compile(r'stream (\d+) (\d+) R')
    try:
        with pikepdf.open(str(out_p)) as o:
            if o.get_warnings():
                return None
            for page in o.pages:
                page.parse_contents(_DiscardingParser())
            bad = {}
            for msg in check_streams(o):
                m = num.search(msg)
                if not m:
                    return None
                bad[(int(m[1]), int(m[2]))] = o.get_object(int(m[1]), int(m[2])).read_raw_bytes()
        if not bad:
            return None
        want = {len(b) for b in bad.values()}
        found = set()
        with pikepdf.open(str(src_p)) as s:
            for obj in s.objects:
                if not isinstance(obj, pikepdf.Stream):
                    continue
                raw = obj.read_raw_bytes()
                if len(raw) not in want:
                    continue
                for og, b in bad.items():
                    if og not in found and raw == b:
                        try:
                            _check_stream(obj)
                        except Exception:
                            found.add(og)    # fails in the source too: not ours
        return sorted(found) if found == set(bad) else None
    except Exception:
        return None


def _ocr_source(src_p: Path, work: Path, language: str, has_vector: bool,
                timeout: int = 0, preserve_images: bool = False, pages: int = 0,
                lang_src: Path = None) -> tuple:
    """Run OCR on the SOURCE at full resolution and return (ocr'd_pdf, language, note).

    OCR must read the ORIGINAL, never our own output: every compression we apply is
    lossy, so OCR'ing the result reads a degraded image. Measured on a real Russian
    manual — OCR of the source at 400 dpi made ~1 word error per 70, while OCR of the
    shipped 150-dpi page made ~5, because the detail was already thrown away (and
    re-rendering the downsampled page at higher dpi cannot bring it back).

    ocrmypdf writes its text layer as a self-contained Form XObject, which the graft
    then carries onto the compressed pages — so image compression and text quality are
    fully decoupled. Mode matters: --redo-ocr upgrades a stale OCR layer, but on a
    VECTOR page it stacks OCR text on top of real text (measured: 1467 -> 2937 chars),
    so it is only used when the file has no vector pages."""
    # Resolve the language from `lang_src` when given: on the compress path `src_p` is OUR OWN
    # render, which `_ocr_render_pdf` builds text-free BY CONSTRUCTION, so the text-layer script
    # guard in `_resolve_language` has nothing to read and silently adds nothing. Measured on a
    # 173-page Japanese owner's manual: the source samples 1653 CJK letters of 1718, `jpn` is
    # installed, and it still OCR'd as `eng` — word recall 0.01 against its own source, and the
    # audit threw the whole file away. The language must be decided from the file that actually
    # carries the text.
    language, _lnote = _resolve_language(lang_src or src_p, work, language, timeout)
    language = _available_ocr_lang(language)
    # Mode matters, and the harvestable place for the text is the /OCR-* Form XObject:
    #  --skip-text  skips any page carrying ANY text, so a page holding just a page number
    #               (measured: 20 chars, a Lexus manual) ships unsearchable.
    #  --redo-ocr   leaves a publisher's hidden inline text in place and adds an EMPTY OCR
    #               XObject, so nothing survives the graft (measured on a RAV4 manual:
    #               731 chars inline, 0 in the XObject -> 0 chars in the output).
    #  --force-ocr  always writes a real layer into the XObject (806 chars on that page).
    # force-ocr RASTERISES every page. That is free when we are about to replace all the
    # images anyway (the compress path), but ruinous when the ORIGINAL images are what we
    # ship: it re-encoded a 41 MB Lexus manual into 616 MB, and blew small colour diagrams
    # up 4-9x. So callers that keep the source images pass preserve_images=True and get
    # --redo-ocr, which refreshes the text layer without touching the images.
    donor = False
    if has_vector:
        mode = '--skip-text'                  # never re-OCR on top of real vector text
    elif preserve_images:
        mode = '--redo-ocr'                   # images are the output — must not rasterise
        # ...except that ocrmypdf REFUSES --redo-ocr on a PDF with a fillable form, so on
        # those this path produced no text layer at all. Reaching the text a different way:
        # run --force-ocr purely as a TEXT DONOR and graft its /OCR-* Form XObjects onto an
        # untouched copy of the source, exactly as the compress path already does. The
        # donor's rasterised images are discarded, so the shipped file keeps the originals
        # and only gains text. Measured on Nissan R50/R51 `fwd.pdf` (4 pages, one blue
        # stamped note in a /Widget): --redo-ocr failed outright; the donor graft leaves all
        # four images the source's own 1-bit CCITTFax, keeps 25 bookmarks and 21 link
        # annotations, and takes the pages from ~1 char to 750-3302 for +14% bytes - against
        # the 5.05x this file grows if --force-ocr's own output is shipped instead.
        if _has_acroform(src_p):
            mode, donor = '--force-ocr', True
    else:
        mode = '--force-ocr'                  # images will be replaced by compressed ones
    out = work / 'src_ocr.pdf'
    # A page whose declared size does not match its raster makes ocrmypdf rasterise at a
    # ratio, not a resolution: it uses a 400 dpi FLOOR whenever a page has text or vector
    # content, and no CLI option lowers it. Past PIL's 500 MP bomb guard that is not a
    # slow OCR, it is a hard failure and no text layer at all. So rasterise HERE instead,
    # at each page's own native dpi, and graft the text onto the untouched original.
    if preserve_images or has_vector:
        worst_mp, worst_pg, native = _ocrmypdf_raster_mp(src_p)
        # The same render-and-graft route also takes a file ocrmypdf would read as 0 dpi on
        # some page under a plugin engine -- see `_stencil_only_pages`.
        stencils = (_stencil_only_pages(src_p)
                    if OCR_ENGINE in ENGINE_PLUGINS and worst_mp <= _OCR_RASTER_BUDGET_MP else [])
        if worst_mp > _OCR_RASTER_BUDGET_MP or stencils:
            why = (f'{len(stencils)} pg hold their scan as a stencil mask, which ocrmypdf'
                   f' reads as 0 dpi' if stencils else
                   f'page {worst_pg} declares a box ocrmypdf would rasterise to'
                   f' {worst_mp:.0f} MP')
            with _threads(_ocr_jobs_budget(src_p, pages)) as jobs:
                got, nnote = _ocr_donor_from_render(src_p, work, language, timeout, jobs)
            if got is None:
                return None, language, nnote
            shipped = work / 'src_ocr_native.pdf'
            try:
                shutil.copyfile(str(src_p), str(shipped))
                _graft_into_source(src_p, shipped, got,
                                   {k: k for k in range(_page_count(got))})
            except Exception as ex:
                return None, language, (' (OCR FAILED - native-render graft onto the'
                                        ' untouched source failed: ' + repr(ex) + ')')
            return shipped, language, (
                f' (lang:{language}, OCR at native ~{native:.0f} dpi: {why})' + nnote)
    # Budget from THIS file's page count, held for the whole call. `--jobs` cannot be changed
    # on a running process, so a number sampled from queue state here is frozen for however
    # long the file takes — hours, on the manuals that need the threads most.
    eargs, enote = _engine_args(language)
    with _gpu_turn(), _threads(_ocr_jobs_budget(src_p, pages)) as jobs:
        r, tries = _run_retry(lambda: subprocess.run(
            OCRMYPDF + eargs + ['--language', language, '--optimize', '0', '--output-type',
                                'pdf', mode, '--quiet', '--jobs', str(jobs), str(src_p),
                                str(out)],
            capture_output=True, text=True), final=(4,))
    note = enote + f' (lang:{language}'
    # the MODE, not a claim about the outcome: --redo-ocr is chosen to protect the images,
    # and it runs on files that have no text layer to redo at all. Whether this was a first
    # OCR or a replacement is reported by the `ocr` column, which reads the source.
    note += f', mode {mode}' if mode == '--redo-ocr' else ''
    # Only worth saying when it is not the saturated-pool default: it is how you confirm the
    # tail of a run actually got the idle cores, from the report alone.
    note += f', jobs {jobs}' if jobs > 1 else ''
    note += f', retried x{tries - 1}' if tries > 1 else ''
    note += ')'
    if r is not None and r.returncode == 4 and out.exists() and out.stat().st_size > 0:
        inherited = _inherited_stream_errors(src_p, out)
        if inherited:
            r.returncode = 0
            note += (f' ({len(inherited)} image stream(s) Pillow cannot decode, passed through '
                     f'byte-identical from the source)')
    if r is not None and r.returncode == 0 and out.exists() and out.stat().st_size > 0:
        if not donor:
            return out, language, note
        # Harvest the donor's text onto the UNTOUCHED source. On any failure the file is
        # reported as OCR-failed rather than shipping the donor: its images are rasterised,
        # and quietly shipping those is the 5x blow-up this whole path exists to avoid.
        shipped = work / 'src_ocr_form.pdf'
        try:
            shutil.copyfile(str(src_p), str(shipped))
            _graft_into_source(src_p, shipped, out, {n: n for n in range(_page_count(out))})
        except Exception as ex:
            return None, language, (' (OCR FAILED - fillable form: text graft onto'
                                    ' the untouched source failed: ' + repr(ex) + ')')
        return shipped, language, note + ' (fillable form: text grafted, images untouched)'
    # WHY it failed, not just that it did. A bare '(OCR FAILED)' threw ocrmypdf's own
    # stderr away, so the report named no cause and the only way to learn one was to
    # re-run the command by hand outside the tool. ocrmypdf explains itself well; the
    # last non-empty stderr line is almost always the actual reason.
    why = ''
    if r is None:
        why = 'ocrmypdf did not run (crashed or stalled past the timeout)'
    else:
        tail = [x.strip() for x in ((r.stderr or '') + '\n' + (r.stdout or '')).splitlines()
                if x.strip()]
        why = _exit_meaning(r.returncode)
        if tail:
            # Both ends of a long line: DirectML's message is a source path first and its
            # cause last ("8007000E Not enough memory resources..."), so a 200-character
            # head named a file in Microsoft's build tree and no cause, three runs running.
            last = tail[-1]
            why += ': ' + (last if len(last) <= 400 else f'{last[:160]} ... {last[-240:]}')
        if not out.exists():
            why += ' (no output file)'
        elif not out.stat().st_size:
            why += ' (empty output file)'
    return None, language, f' (OCR FAILED - {why})'


_TEXT_SHOW = re.compile(rb"(?<![A-Za-z0-9])(Tj|TJ|'|\")(?![A-Za-z0-9])")
_TR_MODE = re.compile(rb"(?<![\d.])(\d)\s+Tr(?![A-Za-z0-9])")


def _xobjects(resources):
    """{name: object} for the /XObject entries of a resource dict, or {} — resolved and
    exception-proof, so callers can just iterate."""
    try:
        xo = resources.get_object().get('/XObject')
        if not xo:
            return {}
        xo = xo.get_object()
        return {str(n): xo[n].get_object() for n in xo.keys()}
    except Exception:
        return {}


_BT_ET = re.compile(rb'(?<![A-Za-z0-9])BT(?![A-Za-z0-9]).*?(?<![A-Za-z0-9])ET(?![A-Za-z0-9])',
                    re.S)


def _pdf_strings(data: bytes) -> list:
    """Every literal string in a content-stream fragment: `(…)` with balanced nesting and
    backslash escapes, plus `<hex>`. Hand-scanned rather than regex'd because a PDF string
    may contain unescaped balanced parens, which no regex handles.

    Byte-level on purpose: matching a stamp does not need a font's ToUnicode map, and a CID
    font's glyph bytes simply will not match, which is the safe direction — see
    `_block_draws_only`."""
    out, i, n = [], 0, len(data)
    while i < n:
        c = data[i:i + 1]
        if c == b'(':
            depth, j, buf = 1, i + 1, bytearray()
            while j < n:
                ch = data[j:j + 1]
                if ch == b'\\':
                    buf += data[j + 1:j + 2]
                    j += 2
                    continue
                if ch == b'(':
                    depth += 1
                elif ch == b')':
                    depth -= 1
                    if not depth:
                        break
                buf += ch
                j += 1
            out.append(bytes(buf))
            i = j + 1
        elif c == b'<' and data[i + 1:i + 2] != b'<':
            j = data.find(b'>', i)
            if j < 0:
                break
            try:
                out.append(bytes.fromhex(re.sub(rb'\s', b'', data[i + 1:j]).decode('ascii')))
            except Exception:
                out.append(b'')
            i = j + 1
        else:
            i += 1
    return out


def _block_draws_only(block: bytes, boiler) -> bool:
    """True when every string this BT…ET block draws is boilerplate — a stamp, not content.

    Anything that cannot be read as one of the boilerplate lines counts as real text: a CID
    or Identity-H font's bytes will not match, so such a stamp is simply not discounted and
    today's behaviour cannot regress. Failing towards 'this is real' is the only safe
    direction here, because the caller's next move is to allow rasterising the page."""
    if not boiler:
        return False
    strs = _pdf_strings(block)
    if not strs:
        return False
    line = _norm_line(''.join(s.decode('latin1', 'replace') for s in strs))
    return bool(line) and line in boiler


def _stream_visible_text(data: bytes, resources, depth: int = 0,
                         boiler=frozenset()) -> bool:
    """Is any VISIBLE text drawn by this content stream, or by a Form XObject it paints
    on top of its own imagery?

    Split out of `_visible_text_chars` so the same judgement can be applied one level
    down. Producers routinely wrap an entire page in a single Form XObject — measured on
    two Subaru manuals (iText) whose page stream is 27 bytes, `q /Xf1 Do Q`, with all 42
    text ops and every raster nested inside `/Xf1`. Looking only at the page stream saw no
    text at all and let real publisher type be rasterised and re-OCR'd.

    With `boiler`, a show op inside a BT…ET block that draws NOTHING but repeated
    boilerplate does not count. Without that, a stamp longer than the caller's min_chars
    makes a scanned page read as a real-text page — which routes a whole scanned manual to
    'born digital' and skips it entirely, and makes `classify_page` return PT_VECTOR so the
    page is dropped from the OCR render. Both are the same bug as the one in `has_text`,
    one floor up."""
    if not data:
        return False
    xo = _xobjects(resources)
    img_names = {n for n, o in xo.items() if o.get('/Subtype') == '/Image'}
    forms = {n: o for n, o in xo.items() if o.get('/Subtype') == '/Form'}
    # Text painted BEFORE a full-page image is hidden underneath it — a searchable layer,
    # not something the reader sees. Verified on a Toyota RAV4 page: all 44 text ops
    # precede the image draw, and the rendered page is pixel-identical to the background
    # image alone. Judging by render mode alone wrongly called that "real text" and
    # blocked compression of a 258 MB manual. Ordering is only meaningful WITHIN one
    # stream, so this is evaluated per stream and never across the nesting boundary.
    last_img = -1
    form_calls = []
    for m in re.finditer(rb'(/[A-Za-z0-9_.\-]+)\s+Do\b', data):
        name = m.group(1).decode('latin1', 'replace')
        if name in img_names:
            last_img = max(last_img, m.start())
        elif name in forms:
            form_calls.append((m.start(), name))
    modes = [(m.start(), int(m.group(1))) for m in _TR_MODE.finditer(data)]
    # Blocks are needed only to discount a stamp, so they are not parsed without one.
    blocks = [(m.start(), m.end(), m.group(0)) for m in _BT_ET.finditer(data)] if boiler else []
    for show in _TEXT_SHOW.finditer(data):
        if show.start() < last_img:
            continue                          # covered by the scan painted over it
        mode = 0                              # PDF default render mode is 0 = fill
        for pos, md in modes:
            if pos < show.start():
                mode = md
            else:
                break
        if mode == 3:                         # mode 3 = invisible OCR layer
            continue
        if any(a <= show.start() < b and _block_draws_only(blk, boiler)
               for a, b, blk in blocks):
            continue                          # a stamp, not the page's own text
        return True
    if depth >= _FORM_MAX_DEPTH:
        return False
    # Only recurse once this stream itself yielded nothing: the common (unwrapped) page
    # returns above, so form streams are decompressed only for pages that would otherwise
    # be judged text-free. Keeps the cost off the hot path on a 500-page manual.
    for pos, name in form_calls:
        if pos < last_img:
            continue                          # this form is painted under a later scan
        form = forms[name]
        try:
            sub_data = form.get_data()
        except Exception:
            continue
        # A Form without its own /Resources inherits the parent's, or nested names
        # (images, further forms) would not resolve.
        sub_res = form.get('/Resources') or resources
        if _stream_visible_text(sub_data, sub_res, depth + 1, boiler):
            return True
    return False


def _visible_text_chars(page, min_chars: int = 100, boiler=frozenset()) -> int:
    """Characters of REAL (visible) text on the page — 0 if its only text is an
    invisible OCR layer, or a repeated stamp.

    This is the line between text we may destroy and text we may not. An OCR layer is
    drawn in text-render mode 3 (invisible): rasterising the page loses nothing we
    cannot regenerate by OCR'ing it again. Text drawn visibly is publisher content —
    real vector type over a background scan — and rasterising it destroys the original
    permanently (measured on a Toyota RAV4 manual: 731 chars of visible 6.5-15pt text
    on pages that also carry a full-page image, so the DPI test alone called them scans).
    Pages below `min_chars` are ignored so a bare page number does not veto compression.

    The visibility test runs over the page stream AND any Form XObject it draws (see
    `_stream_visible_text`); `extract_text()` already recurses, so the `min_chars` floor
    keeps a bare page number inside a wrapper from vetoing compression.

    `boiler` discounts a repeated stamp on BOTH counts — the visibility test ignores a
    BT…ET block that draws only boilerplate, and the returned character count is net of
    those lines. Neither alone is enough: this function is a visibility GATE followed by a
    RAW count, so one visible stamp word used to make an entire invisible OCR layer count
    as visible publisher text."""
    try:
        data = page.get_contents().get_data()
    except Exception:
        return 0
    if not data:
        return 0
    try:
        res = page.get_inherited('/Resources')
    except Exception:
        res = None
    if res is None:
        res = page.get('/Resources')
    if not _stream_visible_text(data, res, 0, boiler):
        return 0
    try:
        n = len(_minus_boilerplate((page.extract_text() or '').strip(), boiler).strip())
    except Exception:
        return 0
    return n if n >= min_chars else 0


def _has_vector_pages(pdf: Path, sample: int = 8) -> bool:
    """Does this PDF contain born-digital/vector pages (no full-page raster)? Metadata
    only, no rendering. Used to pick a safe OCR mode: real vector text must never be
    re-OCR'd on top of."""
    try:
        r = PdfReader(str(pdf))
        n = len(r.pages)
        if n == 0:
            return False
        k = min(sample, n)
        idxs = sorted({round(i * (n - 1) / max(1, k - 1)) for i in range(k)})
        for i in idxs:
            try:
                pg = r.pages[i]
                if _largest_image_dpi(pg) < VECTOR_DPI_FLOOR and not _is_bare_image_page(pg):
                    return True
            except Exception:
                return True                    # unsure -> take the safe mode
    except Exception:
        return True
    return False


def _page_ocr_xobjects(page):
    """The /OCR-* Form XObjects ocrmypdf put on a page (its invisible text layer)."""
    try:
        xo = page.obj.get('/Resources', {}).get('/XObject', {})
        return {str(n): xo[n] for n in xo.keys() if str(n).startswith('/OCR')}
    except Exception:
        return {}


# ── carrying a source's OWN invisible text layer onto the compressed page ─────────────
#
# A scan that an OCR engine already made searchable used to be re-OCR'd by Tesseract on the
# compress path, because the graft swaps each page's /Contents wholesale and the engine's
# text lives in that very stream. The audit then compares Tesseract's text with the source's,
# which is right, and refuses the file whenever Tesseract is the worse reader. Measured on a
# 138-page, 89 MB Japanese Subaru wiring manual made searchable by ABBYY FineReader: word
# recall 0.20, file FAILED, original kept — although the same scan without a text layer
# compresses to 4.8 MB. The source's layer is the better one, so it is the one to ship.
#
# It can be lifted out only when it is SEPARABLE: every glyph the page shows is invisible
# (Tr 3), so dropping everything else loses nothing a viewer can see — the render has the
# pixels. ABBYY's shape, on 137 of those 138 pages: `q /Fg Do Q` for the scan, then ONE
# BT..ET whose only render mode is 3. A page that shows any glyph visibly, or draws a Form
# that holds text of its own, keeps going through OCR exactly as before.

_TEXT_SHOW_OPS = frozenset(('Tj', 'TJ', "'", '"'))
# Inside BT..ET only these are kept. Colour and line-style operators are dropped: under
# Tr 3 they paint nothing, and keeping them would drag colour spaces and patterns (which
# can hold images) into the text layer's resources.
_TEXT_KEEP_OPS = frozenset(('BT', 'ET', 'Tf', 'Tc', 'Tw', 'Tz', 'TL', 'Ts', 'Tr', 'Td',
                            'TD', 'Tm', 'T*', 'BMC', 'BDC', 'EMC', 'MP', 'DP')) | _TEXT_SHOW_OPS
_TEXT_STATE_OPS = frozenset(('Tf', 'Tc', 'Tw', 'Tz', 'TL', 'Ts', 'Tr'))   # legal outside BT
_TR_INVISIBLE = 3


def _inherited_resources(page_obj):
    """A page's /Resources, walking /Parent — the key is inheritable, and a page that
    inherits it has none of its own."""
    node, hops = page_obj, 0
    while node is not None and hops < 64:
        res = node.get('/Resources')
        if res is not None:
            return res
        node, hops = node.get('/Parent'), hops + 1
    return None


def _forms_draw_text(res, seen: set, depth: int = 0) -> bool:
    """True if any Form XObject reachable from `res` opens a text object. Such text is not
    carried (only the page's own stream is), so its page must not be treated as separable.
    Unsure — unparseable, or nested implausibly deep — answers True, the safe side."""
    import pikepdf
    try:
        xo = res.get('/XObject') if res is not None else None
        if not xo:
            return False
        for name in list(xo.keys()):
            x = xo[name]
            if x.get('/Subtype') != '/Form':
                continue
            key = x.objgen if x.objgen != (0, 0) else id(x)
            if key in seen:
                continue
            seen.add(key)
            if depth > 8:
                return True
            if any(str(op) == 'BT' for _, op in pikepdf.parse_content_stream(x)):
                return True
            if _forms_draw_text(x.get('/Resources'), seen, depth + 1):
                return True
    except Exception:
        return True
    return False


def _invisible_text_ops(page):
    """(content bytes, resources) of the page's own text layer, or None if it is not
    separable. See the section comment above for what separable means and why.

    Also None for a page that is rotated or cropped: Ghostscript bakes both into the render,
    so the compressed page's geometry no longer maps onto the source's by a plain scale,
    and text carried across by one would land in the wrong place. Those pages go to OCR."""
    import pikepdf
    try:
        obj = page.obj
        if int(obj.get('/Rotate', 0)) % 360:
            return None
        mb = [float(v) for v in page.mediabox]
        if [float(v) for v in page.cropbox] != mb:
            return None
        res = _inherited_resources(obj)
        if res is None:
            return None
        fonts = res.get('/Font') or {}
        # Tr does not govern a Type 3 glyph, whose procedure paints whatever it paints.
        if any(fonts[n].get('/Subtype') == '/Type3' for n in fonts.keys()):
            return None
        if _forms_draw_text(res, set()):
            return None
        gstates = res.get('/ExtGState') or {}
        ops = pikepdf.parse_content_stream(page)
    except Exception:
        return None
    keep, stack, tr, in_bt, shown = [], [], 0, False, 0
    for operands, op in ops:
        o = str(op)
        if o == 'q':
            stack.append(tr)
            keep.append((operands, op))
        elif o == 'Q':
            tr = stack.pop() if stack else 0
            keep.append((operands, op))
        elif o == 'cm':
            keep.append((operands, op))
        elif o == 'BT':
            in_bt = True
            keep.append((operands, op))
        elif o == 'ET':
            in_bt = False
            keep.append((operands, op))
        elif o == 'gs':
            # Dropped, but an ExtGState can SET the font, and text drawn in it would then
            # come out without one. Refuse rather than guess.
            try:
                if '/Font' in gstates[operands[0]]:
                    return None
            except Exception:
                return None
        elif o in _TEXT_SHOW_OPS:
            if not in_bt or tr != _TR_INVISIBLE:
                return None
            shown += 1
            keep.append((operands, op))
        elif o == 'Tr':
            try:
                tr = int(operands[0])
            except Exception:
                return None
            keep.append((operands, op))
        elif (in_bt and o in _TEXT_KEEP_OPS) or o in _TEXT_STATE_OPS:
            keep.append((operands, op))
        # anything else (the scan's Do, inline images, paths, colour) is what the render has
    if not shown:
        return None
    kres = pikepdf.Dictionary(Font=fonts)
    if '/Properties' in res:
        kres['/Properties'] = res['/Properties']
    return pikepdf.unparse_content_stream(keep), kres


def _carried_text_pages(pdf: Path, boiler=frozenset()) -> set:
    """0-based indexes of the pages whose own text layer is separable and says something
    beyond the file's repeated boilerplate — the pages to carry rather than re-OCR.

    Boilerplate is discounted for the reason `has_text` discounts it: a page whose only
    text is a stamp has no text layer worth keeping, and carrying the stamp would stand in
    for the OCR that page actually needs."""
    import pikepdf
    out = set()
    try:
        rd = PdfReader(str(pdf))
        with pikepdf.open(str(pdf)) as p:
            for k, page in enumerate(p.pages):
                if _invisible_text_ops(page) is None:
                    continue
                try:
                    t = rd.pages[k].extract_text() or ''
                except Exception:
                    continue
                if _minus_boilerplate(t, boiler).strip():
                    out.add(k)
    except Exception:
        return set()
    return out


# Operators a Form may use and still paint nothing when its only glyphs are Tr 3: graphics
# and text state, colour, marked content, and path construction ended by `n` (no paint).
_NO_PAINT_OPS = frozenset(('q', 'Q', 'cm', 'w', 'J', 'j', 'M', 'd', 'ri', 'i', 'gs',
                           'CS', 'cs', 'SC', 'SCN', 'sc', 'scn', 'G', 'g', 'RG', 'rg', 'K', 'k',
                           'm', 'l', 'c', 'v', 'y', 'h', 're', 'n', 'W', 'W*')) | _TEXT_KEEP_OPS


def _invisible_form(x) -> bool:
    """True if Form XObject `x` draws nothing but invisible (Tr 3) glyphs -- the shape of the
    text layer OCRmyPDF writes (`q /OCR-... Do Q`, measured on this tool's own output). A
    Form that paints anything, draws another XObject, or uses a Type 3 font (whose glyph
    procedures Tr does not govern) is not one. Unsure answers False, the safe side."""
    import pikepdf
    try:
        if x.get('/Subtype') != '/Form':
            return False
        fonts = (x.get('/Resources') or {}).get('/Font') or {}
        if any(fonts[n].get('/Subtype') == '/Type3' for n in fonts.keys()):
            return False
        tr, stack, shown = 0, [], 0
        for operands, op in pikepdf.parse_content_stream(x):
            o = str(op)
            if o == 'q':
                stack.append(tr)
            elif o == 'Q':
                tr = stack.pop() if stack else 0
            elif o == 'Tr':
                tr = int(operands[0])
            elif o in _TEXT_SHOW_OPS:
                if tr != _TR_INVISIBLE:
                    return False
                shown += 1
            elif o not in _NO_PAINT_OPS:
                return False
        return shown > 0
    except Exception:
        return False


def _invisible_form_names(page) -> set:
    """Names of the page's Form XObjects that draw only invisible text (`_invisible_form`)."""
    res = _inherited_resources(page.obj)
    xo = res.get('/XObject') if res is not None else None
    if not xo:
        return set()
    return {str(n) for n in xo.keys() if _invisible_form(xo[n])}


def _opaque_image_names(page) -> set:
    """Names of the page's Image XObjects that paint every pixel of their box: no /SMask,
    /Mask or /SMaskInData, not an /ImageMask stencil. What such an image covers is hidden."""
    res = _inherited_resources(page.obj)
    xo = res.get('/XObject') if res is not None else None
    if not xo:
        return set()
    out = set()
    for n in xo.keys():
        try:
            x = xo[n]
            if (x.get('/Subtype') == '/Image' and not x.get('/ImageMask', False)
                    and '/SMask' not in x and '/Mask' not in x
                    and not int(x.get('/SMaskInData', 0))):
                out.add(str(n))
        except Exception:
            continue
    return out


def _covers_page(ctm, box) -> bool:
    """Does the unit square, mapped through an axis-aligned `ctm`, cover all of `box`?"""
    a, b, c, d, e, f = ctm
    if abs(b) > 1e-6 or abs(c) > 1e-6:
        return False
    xs, ys = sorted((e, e + a)), sorted((f, f + d))
    tol = 1.0
    return (xs[0] <= box[0] + tol and xs[1] >= box[2] - tol
            and ys[0] <= box[1] + tol and ys[1] >= box[3] - tol)


_BLANK_CODES = frozenset(b' \t\r\n\xa0')


def _shows_only_blanks(operands, op, fonts, font) -> bool:
    """True if this text-show operator draws only blank characters (space, tab, CR, LF,
    no-break space) in a simple font, i.e. paints nothing whatever its render mode.

    Some scan-to-PDF tools leave such a stub on every page: `BT /F0 12 Tf ( ) Tj ... ET` in
    plain fill mode after the scan image. Measured on an AW4 overhaul manual (124 pages, 111
    of them so): ocrmypdf --skip-text counts the stub as text and OCRs none of those pages,
    and before this they were not 'invisible' either, so --replace-text left them alone too.
    Only a simple font (not Type0 / Type3) whose /Differences leave those codes alone
    qualifies: there the byte IS the character. Unsure answers False, the safe side."""
    import pikepdf
    try:
        f = fonts.get(font) if font else None
        if f is None or f.get('/Subtype') in ('/Type0', '/Type3'):
            return False
        enc = f.get('/Encoding')
        if isinstance(enc, pikepdf.Dictionary) and '/Differences' in enc:
            code = None
            for d in enc['/Differences']:
                if isinstance(d, pikepdf.Name):
                    if code in _BLANK_CODES and str(d) not in ('/space', '/nbspace', '/nonbreakingspace'):
                        return False
                    code = None if code is None else code + 1
                else:
                    code = int(d)
        strs = []
        o = str(op)
        if o == 'TJ':
            for x in operands[0]:
                if isinstance(x, pikepdf.String):
                    strs.append(bytes(x))
                elif isinstance(x, (pikepdf.Array, pikepdf.Dictionary, pikepdf.Name)):
                    return False                # not a kerning number: unsure

        elif operands and isinstance(operands[-1], pikepdf.String):
            strs.append(bytes(operands[-1]))
        else:
            return False
        return all(b in _BLANK_CODES for s in strs for b in s)
    except Exception:
        return False


def _strip_invisible_ops(page):
    """The page's content with every text object that draws nothing removed, or None if
    there is no such object. A text object draws nothing when it shows ONLY invisible (Tr 3)
    glyphs, or only blank characters (`_shows_only_blanks`), or when an opaque image covering
    the whole page is painted over it later in the
    same stream. A text object that shows any glyph that stays visible is kept whole:
    dropping one show operator out of it would move the glyphs after it, since each one
    advances the text matrix.

    The covered case is how ABBYY FineReader Engine 11 stores its layer: plain fill-mode
    text, then the scan drawn on top with `W 0 0 H 0 0 cm /BG Do`. Measured on a 1996
    Japanese new-model manual (84 pages, 83 of them so): with only Tr 3 recognised, nothing
    was stripped, the layer counted as visible text, and the re-OCR'd file was refused by
    the audit for losing it (word recall 0.36). Covered means: an Image XObject with no mask
    of any kind, drawn axis-aligned over the whole MediaBox, with no clip and no `gs` in
    force (an ExtGState could make it translucent or blend it). The caller's render check
    still compares the pages before and after.

    A Form XObject is dropped (its `Do`) only when it draws nothing but invisible text: that is
    how OCRmyPDF stores its layer, so without this --replace-text could not replace a layer
    this tool wrote itself (measured: a re-run on its own Japanese wiring manual reported
    'had text, OCR skipped' on every page). `Do` restores the graphics state, text state
    included, so dropping one changes nothing that follows it.

    Text state (Tr, Tf, Tc ...) outlives ET, so a block kept AFTER a dropped one could have
    been relying on state the dropped one set. Such a page is left whole (None) rather than
    reconstructed; the caller counts it as still carrying text."""
    import pikepdf
    try:
        ops = pikepdf.parse_content_stream(page)
        forms = _invisible_form_names(page)
        opaque = _opaque_image_names(page)
        fonts = (_inherited_resources(page.obj) or {}).get('/Font') or {}
        box = [float(v) for v in page.mediabox]
        box = [min(box[0], box[2]), min(box[1], box[3]), max(box[0], box[2]), max(box[1], box[3])]
    except Exception:
        return None
    # items: ('op', operands, op) | ['block', ops, visible, dropped]
    items, block, stack, tr, dropped_forms = [], None, [], 0, 0
    ctm, clip, gs = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0), False, False
    visible, font = False, None
    for operands, op in ops:
        o = str(op)
        if block is not None:
            block.append((operands, op))
            if o == 'Tr':
                try:
                    tr = int(operands[0])
                except Exception:
                    visible = True              # unreadable mode: keep the block, the safe side
            elif o == 'Tf':
                font = str(operands[0]) if operands else None
            elif o in _TEXT_SHOW_OPS and tr != _TR_INVISIBLE \
                    and not _shows_only_blanks(operands, op, fonts, font):
                visible = True
            elif o == 'ET':
                items.append(['block', block, visible, not visible])
                block = None
            continue
        if o == 'BT':
            block, visible = [(operands, op)], False
            continue
        if o == 'Do' and operands and str(operands[0]) in forms:
            dropped_forms += 1
            continue
        if o == 'Do' and operands and str(operands[0]) in opaque and not clip and not gs                 and _covers_page(ctm, box):
            for it in items:                    # everything painted so far is under it
                if it[0] == 'block' and it[2]:
                    it[3] = True
        if o == 'q':
            stack.append((tr, ctm, clip, gs, font))
        elif o == 'Q':
            tr, ctm, clip, gs, font = stack.pop() if stack else (
                0, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0), False, False, None)
        elif o == 'Tf':
            font = str(operands[0]) if operands else None
        elif o == 'Tr':
            try:
                tr = int(operands[0])
            except Exception:
                pass
        elif o == 'cm':
            try:
                a, b, c, d, e, f = (float(v) for v in operands)
                A, B, C, D, E, F = ctm
                ctm = (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
                       e * A + f * C + E, e * B + f * D + F)
            except Exception:
                clip = True                     # unknown placement: treat nothing as covered
        elif o in ('W', 'W*'):
            clip = True
        elif o == 'gs':
            gs = True
        items.append(('op', operands, op))
    if block is not None:                         # unterminated BT: leave the page alone
        return None
    keep, dropped = [], 0
    for it in items:
        if it[0] == 'op':
            keep.append((it[1], it[2]))
        elif it[3]:
            dropped += 1
        else:
            if dropped:
                return None
            keep.extend(it[1])
    if not (dropped or dropped_forms):
        return None
    return pikepdf.unparse_content_stream(keep)


def _prune_invisible_forms(pdf, page, data: bytes):
    """Remove from the page's /XObject the invisible-text Forms its new content `data` no
    longer draws, so the old layer does not travel on as dead bytes. The resources are copied
    first: they can be inherited or shared with other pages, which keep theirs."""
    import pikepdf
    gone = {n for n in _invisible_form_names(page)
            if not re.search(re.escape(n.encode()) + rb'\s+Do\b', data)}
    if not gone:
        return
    res = _inherited_resources(page.obj)
    new_res = pikepdf.Dictionary({k: v for k, v in res.items()})
    new_res['/XObject'] = pikepdf.Dictionary(
        {k: v for k, v in res['/XObject'].items() if str(k) not in gone})
    page.obj['/Resources'] = pdf.make_indirect(new_res)


def _strip_text_layer(src_p: Path, out: Path) -> dict:
    """Write `src_p` to `out` without its invisible text layer, for --replace-text.

    For a set whose existing OCR layer is worse than what this tool would write. Measured on
    a 1998 Japanese service manual from a dealer CD (432 pages): an old engine's layer, one
    `BT 3 Tr ... ET` per page, read the kanji as Latin noise on a sixth of its pages and was
    missing from 54. Carried or kept, that layer ships; only removing it first gets every page
    OCR'd. Since the layer draws nothing, the pages must render exactly as before -- checked on
    a spread of pages, and the rewrite is refused (`err`) if any differs.

    Returns {'pages': n changed, 'left': pages still carrying text, 'err': str or None}."""
    import pikepdf
    from PIL import Image, ImageChops
    res = {'pages': 0, 'left': 0, 'err': None}
    try:
        with pikepdf.open(str(src_p)) as p:
            for page in p.pages:
                data = _strip_invisible_ops(page)
                if data is None:
                    continue
                page.obj.Contents = p.make_stream(data)
                _prune_invisible_forms(p, page, data)
                res['pages'] += 1
            if not res['pages']:
                return res
            out.parent.mkdir(parents=True, exist_ok=True)
            p.save(str(out))
    except Exception as ex:
        res['err'] = f'{ex.__class__.__name__}: {ex}'
        return res
    n = _page_count(out)
    if n != _page_count(src_p):
        res['err'] = f'page count {_page_count(src_p)} -> {n}'
        return res
    tmp = Path(tempfile.mkdtemp(prefix='rt_'))
    try:
        for i in _lossless_sample_pages(n):
            a, b = tmp / 'a.png', tmp / 'b.png'
            if not (_render_page_gray(src_p, i + 1, a, 50) and _render_page_gray(out, i + 1, b, 50)):
                res['err'] = f'page {i + 1}: could not render to compare'
                return res
            with Image.open(a) as ia, Image.open(b) as ib:
                if ia.size != ib.size or ImageChops.difference(ia, ib).getbbox() is not None:
                    res['err'] = f'page {i + 1}: renders differently without its text layer'
                    return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        res['left'] = sum(1 for pg in PdfReader(str(out)).pages
                          if (pg.extract_text() or '').strip())
    except Exception:
        pass
    return res


def _carried_text_xobject(pdf, page, dst_box):
    """A Form XObject, owned by `pdf`, holding `page`'s separable text layer, mapped from
    the source page's box onto `dst_box` (the compressed page's). Must be called BEFORE
    the page's /Contents are replaced. None if the layer is not separable."""
    import pikepdf
    got = _invisible_text_ops(page)
    if got is None:
        return None
    data, kres = got
    sb = [float(v) for v in page.mediabox]
    db = [float(v) for v in dst_box]
    sx = (db[2] - db[0]) / (sb[2] - sb[0])
    sy = (db[3] - db[1]) / (sb[3] - sb[1])
    form = pikepdf.Stream(pdf, data)
    form['/Type'] = pikepdf.Name('/XObject')
    form['/Subtype'] = pikepdf.Name('/Form')
    form['/BBox'] = pikepdf.Array(sb)
    form['/Matrix'] = pikepdf.Array([sx, 0, 0, sy, db[0] - sx * sb[0], db[1] - sy * sb[1]])
    form['/Resources'] = kres
    return pdf.make_indirect(form)


class GraftFailed(Exception):
    """`_graft_into_source` could not put the compressed pages back into the original.

    Exists so the reason is not thrown away. Every failure used to funnel into a bare
    `return False` — a page-count mismatch, a missing pikepdf and a save error were
    indistinguishable, and the caller silently shipped a rebuild that carries pages only.
    Measured across 18 run reports and 318 files that took the compress path, this has fired
    ZERO times, so the silence protected nothing and only discarded diagnostics."""


def _graft_into_source(src_pdf: Path, comp_path: Path, ocr_pdf: Path = None,
                       ocr_map: dict = None, keep_text: set = frozenset()) -> bool:
    """Put the COMPRESSED page content back into the ORIGINAL document, instead of
    shipping a freshly-built PDF that carries only pages.

    Rebuilding a PDF from rendered pages silently drops everything that is not page
    content: link annotations (internal, URI and cross-file /GoToR), bookmarks, named
    destinations, and document metadata. Re-attaching each of those one at a time is a
    losing game — measured on one 36-page manual, the rebuild kept 5 of 249 links, and a
    Lexus file lost all 248 bookmarks because their destinations point at other files and
    so resolve to no page number.

    So: open the source, swap each page's /Contents and /Resources for the compressed
    ones, and save. Everything else is inherited by construction. qpdf drops the now
    unreferenced original images on write (object streams), so the size stays close to
    the rebuilt file. Requires an exact page-count match; returns False (leaving
    comp_path untouched) on any problem, so the caller just ships the rebuild.

    Raises `GraftFailed` with the reason rather than returning a bare False: the caller still
    falls back to the rebuild, but the cause reaches the report instead of being discarded.

    `keep_text` names the pages whose OWN invisible text layer is carried across instead of
    an OCR layer (see `_carried_text_pages`); it is lifted out of the source stream before
    that stream is replaced."""
    try:
        import pikepdf
    except Exception as ex:
        raise GraftFailed(f'pikepdf unavailable: {ex}') from ex
    tmp = comp_path.with_name(comp_path.stem + '_graft.pdf')
    try:
        ctx = pikepdf.open(str(ocr_pdf)) if ocr_pdf else None
        with pikepdf.open(str(src_pdf)) as s, pikepdf.open(str(comp_path)) as c:
            if not len(s.pages):
                raise GraftFailed('source has no pages')
            if len(s.pages) != len(c.pages):
                raise GraftFailed(f'page count {len(s.pages)} vs compressed {len(c.pages)}')
            for idx, (sp, cp) in enumerate(zip(s.pages, c.pages)):
                # Keep this page's OCR text layer (a self-contained Form XObject) before
                # its content is replaced: the text was read from the ORIGINAL at full
                # resolution and must survive onto the compressed page, so image
                # compression never degrades searchability. When the text was produced in
                # a separate scan-pages-only document, take it from the mapped page there.
                if ctx is not None and ocr_map is not None:
                    j = ocr_map.get(idx)
                    ocr_xo = ({k: s.copy_foreign(v)
                               for k, v in _page_ocr_xobjects(ctx.pages[j]).items()}
                              if j is not None and j < len(ctx.pages) else {})
                else:
                    ocr_xo = _page_ocr_xobjects(sp)
                fp = s.copy_foreign(cp.obj)      # bring the compressed page across
                if idx in keep_text:
                    kept = _carried_text_xobject(s, sp, fp.get('/MediaBox', sp.mediabox))
                    if kept is None:
                        # The plan said separable; the page says otherwise. Shipping it
                        # without text would be the loss this exists to prevent.
                        raise GraftFailed(f'page {idx + 1}: source text layer is no '
                                          f'longer separable')
                    ocr_xo = {**ocr_xo, '/OCR-kept': kept}
                sp.Contents = fp.Contents
                sp.Resources = fp.Resources
                if ocr_xo:
                    res = sp.obj.get('/Resources')
                    if '/XObject' not in res:
                        res['/XObject'] = pikepdf.Dictionary()
                    draw = []
                    for name, xobj in ocr_xo.items():
                        res['/XObject'][name] = xobj
                        draw.append(f'q {name} Do Q'.encode())
                    # /Contents is legally EITHER one stream OR an array of them, and
                    # read_bytes() on an array raises 'operation for stream attempted on
                    # object of type array'. That aborted the whole graft, and the caller's
                    # fallback rebuild carries no navigation — so a page shape this common
                    # cost the file every bookmark and link it had. Measured on Nissan
                    # R50/R51 `fwd.pdf`: all 4 pages ship a 2-element /Contents array, and
                    # its 25 cross-file /GoToR + /URI bookmarks (the manual's whole
                    # inter-file TOC) were reported lost 25->0. contents_add appends to
                    # either shape, and leaves the original streams untouched.
                    sp.contents_add(b'\n' + b'\n'.join(draw) + b'\n')
                if '/MediaBox' in fp.keys():
                    sp['/MediaBox'] = fp['/MediaBox']
                # /Rotate must be SET, not copied-if-present. Ghostscript BAKES the source
                # rotation into the render, so a compressed page's image is already upright
                # and its /MediaBox describes the rotated geometry; img2pdf then writes no
                # /Rotate at all. Leaving the source's value in place rotates the page a
                # SECOND time — measured: a 533-page Daihatsu manual shipped entirely
                # sideways, and no guard caught it because page count, colour, text and
                # links all survive a rotation. Deleting the key is not enough either:
                # /Rotate is inheritable, so a value on an ancestor /Pages node would still
                # apply. Writing 0 explicitly overrides that. A losslessly passed-through
                # page (vector / colour line art) keeps its own value, because for those
                # `fp` IS the original page and carries the real /Rotate.
                sp['/Rotate'] = fp.get('/Rotate', 0)
            if ctx is not None:
                ctx.close()
            s.remove_unreferenced_resources()
            s.save(str(tmp), recompress_flate=True,
                   object_stream_mode=pikepdf.ObjectStreamMode.generate)
        if tmp.stat().st_size == 0:
            raise GraftFailed('graft produced an empty file')
        os.replace(str(tmp), str(comp_path))
        return True
    except Exception as ex:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        if isinstance(ex, GraftFailed):
            raise
        raise GraftFailed(repr(ex)) from ex


# ── Stamped boilerplate (paywall watermarks) ─────────────────────────────────
#
# A TEXT LAYER says something different on every page. A STAMP says the same thing on all of
# them. That is the whole discriminator, it needs no watermark-specific knowledge, and it is
# what the OCR decision should have been measuring all along.
#
# Measured on Supplement_A.pdf (Mitsubishi Carisma 1996-2000 supplement, 21,273,852 bytes,
# 256 pages), where every page carries exactly 66 chars and nothing else:
#     "www.WorkshopManuals.co.uk\nPurchased from www.WorkshopManuals.co.uk"
# 66 >= has_text's min_chars of 40 on all 8 sampled pages, so has_text said the file was
# already searchable, `_ship_original` returned OCR_KEPT, and ocrmypdf was never run.
# `looks_born_digital` got the same file RIGHT (66 < its own min_chars of 100 -> scan_frac
# 1.0, text_pages 0) and lost the argument, because `_ship_original` does not ask it.
#
# The cost of that disagreement is the whole point: the file's images are already
# /CCITTFaxDecode G4 at 595.7 dpi, so the sample projects 103% of original and it cannot be
# compressed at all. A text layer was the ONLY thing this tool had to offer it, and that is
# precisely what it silently withheld.

_BOILER_COVERED = 0.9      # a line must be on ~every sampled page. Not 1.0: one blank or
                           # unreadable page must not be able to hide a stamp.
_BOILER_MIN_PAGES = 3      # two pages that say the same thing is a coincidence, not a repeat
_BOILER_MAX_LINES = 4      # a stamp is a line or two (measured: 2 lines, 66 chars). Twenty
_BOILER_MAX_CHARS = 400    # identical lines is a form template, and a template is content.

_WS = re.compile(r'\s+')


def _norm_line(s: str) -> str:
    """A line reduced to what a repeat test may compare: casefolded, inner whitespace
    collapsed, ends stripped. Case and spacing are what a stamping tool varies between
    pages — the measured stamp draws its two lines at 25pt and 12pt from different Tm."""
    return _WS.sub(' ', s).strip().casefold()


def _boilerplate_lines(texts: dict) -> frozenset:
    """The normalised lines that appear on (nearly) EVERY page with text — a stamp.

    Deliberately narrow, because everything downstream treats these lines as worthless:
      * needs `_BOILER_MIN_PAGES` pages carrying text — a 2-page file cannot show a repeat;
      * a line must be on `_BOILER_COVERED` of them, not all of them, so one blank or
        unreadable page cannot hide the stamp;
      * at most `_BOILER_MAX_LINES` lines totalling `_BOILER_MAX_CHARS` chars, because a
        stamp is short. A page of twenty identical lines is a form template, and a template
        is the document's content, not an overlay on it.

    A page that repeats ONE line and says something different on the rest is a running
    header: the line is boilerplate, the page still has a text layer, and `has_text` still
    says so because the body survives `_minus_boilerplate`."""
    with_text = [t for t in texts.values() if t and t.strip()]
    if len(with_text) < _BOILER_MIN_PAGES:
        return frozenset()
    counts = Counter()
    for t in with_text:
        counts.update({ln for ln in (_norm_line(x) for x in t.splitlines()) if ln})
    need = _BOILER_COVERED * len(with_text)
    lines = frozenset(ln for ln, n in counts.items() if n >= need)
    if not lines or len(lines) > _BOILER_MAX_LINES or \
            sum(len(ln) for ln in lines) > _BOILER_MAX_CHARS:
        return frozenset()
    return lines


def _minus_boilerplate(text: str, boiler) -> str:
    """`text` with its boilerplate lines dropped. Line-wise, so a page that shares one LINE
    with a stamp loses only that line and keeps everything else."""
    if not boiler or not text:
        return text or ''
    return '\n'.join(ln for ln in text.splitlines() if _norm_line(ln) not in boiler)


class TextSample(NamedTuple):
    """Everything the text/scan gates need from one file, read ONCE.

    `has_text`, `has_any_text` and `looks_born_digital` each opened the PDF and sampled the
    same 8 pages independently — four opens and up to 32 extract_text() calls per file for
    three answers about the same pages — and the boilerplate set has to be computed across
    those pages anyway. Sharing it makes the discount free rather than a fourth pass.

    Per sampled page index: `text` is the RAW extract_text(), `net` the length of that text
    with the boilerplate lines removed, `dpi` is `_largest_image_dpi`. Callers apply their
    OWN min_chars floor to `net`, so has_text's 40 and looks_born_digital's 100 stay
    independent, exactly as they are today."""
    pages: int          # total pages in the file, not in the sample
    idxs: tuple         # 0-based page indexes actually read
    text: dict          # {idx: str}
    net: dict           # {idx: int}
    dpi: dict           # {idx: float}
    boiler: frozenset   # normalised lines (nearly) every sampled page repeats
    err: str            # '' or why the sample is empty/partial


@functools.lru_cache(maxsize=8)
def _text_sample_cached(path: str, size: int, mtime_ns: int, sample: int) -> TextSample:
    """See `_text_sample`. Keyed on size+mtime as well as the path, so a file rewritten
    under the same name (a repair, a graft) can never be served a stale answer. Only ints,
    floats, strings and frozensets are retained — no pypdf reader stays alive."""
    text, net, dpi = {}, {}, {}
    try:
        r = PdfReader(path)
        n = len(r.pages)
    except Exception as ex:
        return TextSample(0, (), {}, {}, {}, frozenset(), f'unreadable ({ex})')
    if n == 0:
        return TextSample(0, (), {}, {}, {}, frozenset(), 'no pages')
    k = min(sample, n)
    idxs = sorted({round(i * (n - 1) / max(1, k - 1)) for i in range(k)})
    read = []
    for i in idxs:
        try:
            page = r.pages[i]
        except Exception:
            continue
        read.append(i)
        try:
            text[i] = (page.extract_text() or '').strip()
        except Exception:
            text[i] = ''
        try:
            dpi[i] = _largest_image_dpi(page)
        except Exception:
            dpi[i] = 0.0
    boiler = _boilerplate_lines(text)
    for i in read:
        net[i] = len(_minus_boilerplate(text[i], boiler).strip())
    return TextSample(n, tuple(read), text, net, dpi, boiler,
                      '' if read else 'no readable pages')


def _text_sample(pdf: Path, sample: int = 8) -> TextSample:
    """Sample `sample` evenly-spaced pages and answer every text question about them at
    once, cached per (path, size, mtime)."""
    p = str(pdf)
    try:
        st = os.stat(p)
        return _text_sample_cached(p, st.st_size, st.st_mtime_ns, sample)
    except OSError as ex:
        return TextSample(0, (), {}, {}, {}, frozenset(), f'unreadable ({ex})')


def has_text(pdf: Path, sample: int = 8, min_chars: int = 40,
             covered: float = 0.8) -> bool:
    """True if the PDF ALREADY has a text layer on (essentially) every page, i.e. OCR
    would add nothing. Judged PER PAGE over pages sampled across the WHOLE file.

    Deliberately not a total-chars-over-the-first-few-pages test: on a MIXED manual
    (a vector TOC/nav page plus scanned content) one text-rich page would blow past a
    global threshold and suppress OCR for every scanned page, leaving the actual content
    unsearchable. Requiring most pages to carry text means a partly-scanned file still
    goes to ocrmypdf, whose --skip-text adds a layer only to the pages missing one.

    Chars are counted with the file's own repeated boilerplate DISCOUNTED. Counting raw
    extract_text() called a 256-page Carisma supplement searchable on the strength of 66
    chars of "www.WorkshopManuals.co.uk" per page — a paywall stamp, not a text layer — so
    it shipped with no text layer at all, because this function said it needed none. See
    the section comment above `_boilerplate_lines`."""
    ts = _text_sample(pdf, sample)
    if not ts.idxs:
        return False
    with_text = sum(1 for i in ts.idxs if ts.net[i] >= min_chars)
    return with_text >= covered * len(ts.idxs)


def _every_page_has_text(pdf: Path) -> bool:
    """True if EVERY page carries some extractable text -- the condition under which
    ocrmypdf --skip-text OCRs nothing at all. Stops at the first page without text, so a
    scan costs one page. pypdf finds text only where a text-showing operator draws it, which
    ocrmypdf also counts as text, so a True here never hides a page ocrmypdf would OCR;
    a False (unreadable file included) just keeps the old behaviour."""
    try:
        for page in PdfReader(str(pdf)).pages:
            if not (page.extract_text() or '').strip():
                return False
        return True
    except Exception:
        return False


def has_any_text(pdf: Path) -> bool:
    """True if ANY sampled page carries text — i.e. the file already has (at least a
    partial or stale) text layer.

    `has_text` answers a different question ("is it searchable everywhere, so OCR would
    add nothing"). This one separates a file that has never been OCR'd from one whose
    existing layer we are about to REPLACE, which is the distinction the report's `ocr`
    column has to make: those are 'new ocr' and 're-ocr', and they are not the same
    event to a reviewer deciding whether a manual was touched.

    Inherits the boilerplate discount, so a stamped-but-unOCR'd file reports 'new ocr'
    rather than claiming there was a layer to redo."""
    return has_text(pdf, covered=0.01)


def _largest_image_dpi(page, include_strips: bool = True) -> float:
    """Effective DPI of the raster content on a page. 0.0 if the page has no image.

    `include_strips=False` returns only the area reading below. That is not a correctness
    switch — the strip reading is the more accurate one — it exists because `_page_render_dpi`
    deliberately does not act on it: raising a striped 600 dpi page to a native-resolution
    render measured 2x the output bytes and 2x the runtime on the file it was found in, while
    image interpolation already fixes the hairline loss that motivated the change (and makes
    the file 7.7% smaller). Classification still wants the honest number, so that a striped
    600 dpi scan can never be read as a born-digital page.

    Two readings, and the HIGHER wins:

    * area: sqrt(largest_image_pixels / page_area_in²). Right when one image covers the
      page — a full-page scan yields its scan resolution, a stamp-sized logo yields a tiny
      number, which is the distinction this function exists to make.
    * width, but only for a STRIP (an image at least `_STRIP_ASPECT`:1 wider than tall):
      width_px / page_width_in. The area reading is only valid under the assumption it
      states — that the image covers the page — and striped scans break it. Measured on a
      600 dpi wiring diagram stored as 68 full-width strips of 4961x105 px: each strip
      covers 1/68 of the height, so dividing by the whole page area under-read the page as
      **73 dpi** against a true 604 — off by sqrt(68) = 8.2x. That made `_page_render_dpi`
      skip the native-resolution raise and reduce the page 3x (breaking its hairlines into
      2,455 fragments), and it left the reading only 23 dpi above VECTOR_DPI_FLOOR — one
      slightly shorter strip away from calling a 600 dpi scan born-digital. A full-width
      strip's width does not care how short it is: 4961 / 8.26 in = 600 dpi.

    The aspect gate matters: applied to every image, the width reading OVER-reads whenever
    an image is wide in pixels but not placed across the page (measured: a Subaru page went
    341 -> 525 dpi), and over-reading is the unsafe direction — it pushes a page above
    VECTOR_DPI_FLOOR and toward the raster path. Strips here are 47:1, far past the gate, so
    the fix applies exactly where the assumption is broken and nowhere else.

    A grid-tiled scan (tiles narrower than the page) still under-reads; summing pixels
    across images would cover that, but over-reads a page of many small icons.
    Recurses into Form XObjects, to the same depth as `_stream_visible_text`."""
    try:
        mb = page.mediabox
        w_in = max(float(mb.width) / 72.0, 1e-6)
        area_in = max(w_in * (float(mb.height) / 72.0), 1e-6)
    except Exception:
        return 0.0
    largest, widest = 0, 0

    def walk(res, depth=0):
        nonlocal largest, widest
        if not res or depth > _FORM_MAX_DEPTH:
            return
        try:
            xo = res.get_object().get('/XObject')
            if not xo:
                return
            xo = xo.get_object()
            for name in xo:
                obj = xo[name].get_object()
                sub = obj.get('/Subtype')
                if sub == '/Image':
                    w, h = int(obj.get('/Width', 0)), int(obj.get('/Height', 0))
                    largest = max(largest, w * h)
                    if include_strips and h and w >= h * _STRIP_ASPECT:   # full-width strip
                        widest = max(widest, w)
                elif sub == '/Form':
                    walk(obj.get('/Resources'), depth + 1)
        except Exception:
            return

    try:
        walk(page.get('/Resources'))
    except Exception:
        pass
    if not largest:
        return 0.0
    return max((largest / area_in) ** 0.5, widest / w_in)


_BARE_IMAGE_MAX_OPS = 256     # bytes: `q W 0 0 H X Y cm /Im0 Do Q` and a little slack
_BARE_IMAGE_ASPECT_TOL = 0.03


def _is_bare_image_page(page) -> bool:
    """True when the page is ONE image placed over the page and nothing else: no font, no
    form, a content stream too short to draw anything but that image, and the image shaped
    like the page.

    Such a page is a scan whatever its DPI reads. `_largest_image_dpi` divides pixels by the
    page area, so an image PDF exported at the wrong page size under-reads: measured on a
    74-page Honda E07A engine manual (Acrobat "Image Conversion"), 1147x1485 px images on
    2295x2970 pt pages read 36 dpi, under VECTOR_DPI_FLOOR, so no page counted as a scan, none
    as text, and the file was copied as born-digital with no text layer. Nothing on such a
    page can be damaged by rasterising it: there is no type and no vector art, only the image."""
    try:
        res = page.get('/Resources')
        res = res.get_object() if res is not None else None
        if res is None or res.get('/Font'):
            return False
        xo = res.get('/XObject')
        xo = xo.get_object() if xo is not None else None
        if not xo or len(xo) != 1:
            return False
        img = next(iter(xo.values())).get_object()
        if img.get('/Subtype') != '/Image':
            return False
        if len(page.get_contents().get_data()) > _BARE_IMAGE_MAX_OPS:
            return False
        w, h = int(img.get('/Width', 0)), int(img.get('/Height', 0))
        mb = page.mediabox
        pw, ph = float(mb.width), float(mb.height)
        if not (w and h and pw and ph):
            return False
        a, b = w / h, pw / ph                # either way round: the cm may turn the image
        return abs(a - b) <= _BARE_IMAGE_ASPECT_TOL * b or abs(h / w - b) <= _BARE_IMAGE_ASPECT_TOL * b
    except Exception:
        return False


def looks_born_digital(src_p: Path, scan_fraction: float = 0.5,
                       sample: int = 8, min_chars: int = 100, dpi_floor: int = 50):
    """SAFETY heuristic: is this a born-digital (vector/text) PDF rather than a scan?
    A scanned page is dominated by a full-page raster image; a born-digital page is
    text/vector with at most small images. We sample pages and count 'scan pages'
    (those carrying a full-page image, DPI-equiv >= dpi_floor AND no real visible text).
    The file is called born-digital when the scan-page fraction is below `scan_fraction`.

    Biased toward NEVER DAMAGING a file, not toward never skipping a scan: rasterising
    vector type is damage, while failing to compress a scan only costs savings. So a page
    carrying real VISIBLE text is a text page even when it also carries a full-page image
    — measured on two iText-produced Subaru manuals whose every page has both, where
    counting them as scans rasterised ~1000 chars/page of publisher type and re-OCR'd it.
    Visibility is judged by `_visible_text_chars`, never by raw `extract_text()`: a scanned
    page with an invisible mode-3 OCR layer has thousands of extractable chars, and keying
    off those would declare a genuinely scanned archive born-digital and skip it entirely.
    An all-raster 'image PDF' (images exported to PDF, no text) still reads as scanned and
    is compressed.

    Repeated boilerplate is discounted the same way an invisible layer is, and for the same
    reason: a stamp longer than `min_chars` would make every scanned page read as a text
    page, drop `scan_frac` below the threshold, and skip a whole scanned manual. That is a
    worse outcome than the `has_text` bug this discount was written for, because it skips
    the file entirely rather than just its OCR.
    Returns (is_born_digital, signals_dict) — signals go to the run log for review."""
    sig = {'sampled': 0, 'scan_pages': 0, 'text_pages': 0, 'scan_frac': 0.0, 'chars': 0}
    ts = _text_sample(src_p, sample)
    if ts.err and not ts.idxs:
        sig['error'] = ts.err
        return False, sig                      # let the normal path try (and error-report) it
    try:
        r = PdfReader(str(src_p))
    except Exception as ex:
        sig['error'] = f'unreadable ({ex})'
        return False, sig
    scan = text = readable = 0
    for i in ts.idxs:
        try:
            page = r.pages[i]
        except Exception:
            continue
        readable += 1
        nchars = len(ts.text.get(i, ''))
        sig['chars'] += nchars
        # Real visible text wins over the presence of a big image: a page can legitimately
        # be both (publisher type plus a photo figure), and rasterising it would destroy
        # the type. `_visible_text_chars` discounts an invisible OCR layer and a repeated
        # stamp, so a true scan is unaffected and still counts as a scan page.
        visible = _visible_text_chars(page, min_chars, ts.boiler)
        if visible >= min_chars:
            text += 1
        elif ts.dpi.get(i, 0.0) >= dpi_floor or _is_bare_image_page(page):
            scan += 1
        elif ts.net.get(i, 0) >= min_chars:
            text += 1
    if readable == 0:
        sig['error'] = 'no readable pages'
        return False, sig
    frac = scan / readable
    sig.update(sampled=readable, scan_pages=scan, text_pages=text, scan_frac=round(frac, 3))
    if ts.boiler:
        sig['boiler'] = sorted(ts.boiler)
    return frac < scan_fraction, sig


def _page_render_dpi(page, base_dpi: int, cap: int = MAX_RENDER_DPI) -> int:
    """Per-page render DPI: use the page's native scan resolution when it EXCEEDS the
    base (so a high-res scan isn't downsampled), capped to avoid a foldout blow-up; never
    below base (don't upsample a low-res page and bloat it). Returns base if unknown.

    Reads the dpi WITHOUT the strip correction, deliberately. A scan stored as full-width
    strips really is 600 dpi, but rendering it there measured 2x the output bytes and 2x the
    runtime, and image interpolation (`_GS_INTERPOLATE`) already recovers the hairlines that
    the reduction was breaking — at 7.7% SMALLER output. So the strip reading informs
    classification, not this cost decision. Raising this to the honest reading is a one-word
    change (`include_strips=True`) if fidelity ever outweighs the size on a given archive."""
    try:
        native = _largest_image_dpi(page, include_strips=False)
    except Exception:
        return base_dpi
    if native > base_dpi:
        return int(min(round(native), cap))
    return base_dpi


def _render_page_gray(src_p: Path, page_no: int, out_png: Path, dpi: int, timeout: int = 0) -> bool:
    """Render a single page to a grayscale PNG at `dpi` (used to re-render one high-res
    bitonal page at its native resolution). Returns True on success."""
    try:
        subprocess.run([GS, '-sDEVICE=pnggray', f'-r{dpi}', f'-dFirstPage={page_no}',
                        f'-dLastPage={page_no}', '-dNOPAUSE', '-dBATCH', '-dQUIET',
                        _GS_INTERPOLATE,
                        '-sOutputFile=' + str(out_png), win_long(src_p)],
                       capture_output=True, timeout=timeout or None)
    except Exception:
        return False
    return out_png.exists()


def _run_stalled(cmd, progress, stall: int, poll: float = 2.0, **kw):
    """Run `cmd`, killing it ONLY if it stops making progress — never merely for taking
    a long time. `progress()` returns a number that grows as work is done (pages
    rendered, output bytes written); if it hasn't grown for `stall` seconds the process
    is considered hung and killed (raising subprocess.TimeoutExpired).

    A plain wall-clock budget cannot tell 'slow' from 'stuck': it kills healthy work on
    big files purely for being big (a 6,855-page manual was failed at 2h while working
    correctly). Progress-based detection is size-independent — a 3-page and a 7,000-page
    file are judged identically. stall<=0 disables the watchdog entirely."""
    if stall <= 0:
        return subprocess.run(cmd, **kw)
    kw.pop('timeout', None)
    # `capture_output` is a subprocess.run convenience that Popen does not accept; the
    # watchdog path pipes both streams anyway, so translate rather than reject it — a
    # caller should not have to know which path its timeout value will take.
    kw.pop('capture_output', None)
    p = subprocess.Popen(cmd, stdout=kw.pop('stdout', subprocess.PIPE),
                         stderr=kw.pop('stderr', subprocess.PIPE), **kw)
    last, last_t = progress(), time.time()
    while True:
        try:
            out, err = p.communicate(timeout=poll)
            return subprocess.CompletedProcess(cmd, p.returncode, out, err)
        except subprocess.TimeoutExpired:
            pass
        now = progress()
        if now > last:
            last, last_t = now, time.time()
        elif time.time() - last_t >= stall:
            p.kill()
            try:
                p.communicate(timeout=30)
            except Exception:
                pass
            raise subprocess.TimeoutExpired(cmd, stall)


def _run_retry(fn, attempts: int = 3, backoff: float = 2.0, final=()):
    """Call fn() and retry a CRASH (an exception or a non-zero return code) a few times —
    transient native-library crashes and file locks usually succeed on a retry. A STALL
    (TimeoutExpired) is never retried: a hung or genuinely slow step behaves the same way
    the second time, so retrying only burns the time again. Nor is a return code in `final`:
    a verdict on the finished output, such as ocrmypdf's 4 ("produced an invalid PDF"), comes
    out the same on every run (measured: three full OCR passes of a 413-page manual, same
    stream rejected each time). Returns (result, tries)."""
    last = None
    for i in range(1, attempts + 1):
        try:
            r = fn()
            if getattr(r, 'returncode', 0) == 0 or getattr(r, 'returncode', 0) in final:
                return r, i
            last = r
        except subprocess.TimeoutExpired:
            raise                          # stalled: retrying would just stall again
        except Exception:
            if i == attempts:
                raise
        if i < attempts:
            time.sleep(backoff * i)
    return last, attempts


_OBJ_HEADER = re.compile(rb'(?:^|[\r\n>\s])(\d+)\s+(\d+)\s+obj\b')


def _object_spans(data: bytes) -> dict:
    """{(num, gen): [(start, end), ...]} for every object definition in the raw bytes.

    A span runs from its `N G obj` header to the last `endobj` before the NEXT header, so
    it still covers an object whose middle has been overwritten by foreign bytes."""
    heads = [(m.start(1), int(m.group(1)), int(m.group(2)))
             for m in _OBJ_HEADER.finditer(data)]
    spans = {}
    for i, (start, num, gen) in enumerate(heads):
        limit = heads[i + 1][0] if i + 1 < len(heads) else len(data)
        e = data.rfind(b'endobj', start, limit)
        spans.setdefault((num, gen), []).append((start, (e + 6) if e >= 0 else limit))
    return spans


def _object_soundness(blob: bytes) -> int:
    """Score how intact one `N G obj … endobj` blob looks; higher is better, <= 0 is damaged.

    These are the checks that actually caught real damage in a stitched download:
    a dictionary that does not close, binary garbage spliced into the dictionary, a
    /Widths array whose length contradicts its own /FirstChar../LastChar range, and a
    stream that is truncated or cannot inflate."""
    head = blob.split(b'stream', 1)[0]
    if head.count(b'<<') != head.count(b'>>') or head.count(b'[') != head.count(b']'):
        return -1                                # dictionary does not close
    if any(b < 9 or 13 < b < 32 for b in head):
        return -1                                # binary spliced into the dictionary
    score = 1
    fc = re.search(rb'/FirstChar\s+(\d+)', head)
    lc = re.search(rb'/LastChar\s+(\d+)', head)
    wm = re.search(rb'/Widths\s*\[([^\]]*)\]', head, re.S)
    if fc and lc and wm:
        want = int(lc.group(1)) - int(fc.group(1)) + 1
        if len(re.findall(rb'-?\d+\.?\d*', wm.group(1))) != want:
            return -1                            # metrics contradict their own range
        score += 1
    if b'stream' in blob:
        if b'endstream' not in blob:
            return -1                            # truncated stream
        score += 1
        lm = re.search(rb'/Length\s+(\d+)\s*[^0-9R]', head)
        if lm and b'/FlateDecode' in head:
            body = blob.split(b'stream', 1)[1].lstrip(b'\r\n')[:int(lm.group(1))]
            try:
                import zlib
                zlib.decompress(body)
                score += 1
            except Exception:
                return -1
    return score


def _dedupe_objects(src_p: Path, work: Path):
    """Resolve DUPLICATE object definitions in a damaged PDF before qpdf ever sees it.

    A download that stitches a repeated chunk into a file leaves two definitions of every
    object in that range, damaged in DIFFERENT places. qpdf resolves duplicates by
    last-definition-wins, so it silently picks corrupt copies. Measured on a Nissan FSU
    manual: objects 626-665 are each defined twice (96032 bytes of duplication, exactly the
    gap between the linearization dict's /L and the real file size); qpdf chose a /Widths
    array with 221 entries for a 119-slot range — mis-advancing every heading glyph — and an
    unparseable footer Form XObject, dropping the footer from all 21 pages, while the intact
    copies sat in the same file. Blanking the damaged copy (with spaces, same byte length,
    so no offset anywhere in the file shifts) leaves qpdf a file it reconstructs correctly.

    Duplicate object numbers are LEGAL in a valid PDF (incremental update), where
    last-wins is right. This only ever runs from `_repair_pdf`, i.e. on a file that already
    failed to open, and only acts where the copies differ AND exactly one scores best — so
    a genuine incremental update is left alone. Returns (Path|None, stats)."""
    stats = {'dup': 0, 'resolved': 0, 'picked': []}
    try:
        data = src_p.read_bytes()
    except Exception:
        return None, stats
    edits = []
    for (num, _gen), places in _object_spans(data).items():
        if len(places) < 2:
            continue
        blobs = [data[a:b] for a, b in places]
        if len(set(blobs)) == 1:
            continue                             # identical copies -> nothing to choose
        stats['dup'] += 1
        scores = [_object_soundness(x) for x in blobs]
        best = max(scores)
        if best <= 0 or scores.count(best) != 1:
            continue                             # cannot tell them apart -> leave to qpdf
        keep = scores.index(best)
        edits += [places[i] for i in range(len(places)) if i != keep]
        stats['resolved'] += 1
        stats['picked'].append(f'{num}#{keep + 1}of{len(places)}')
    if not edits:
        return None, stats
    out = bytearray(data)
    for a, b in edits:
        out[a:b] = b' ' * (b - a)                # same length: nothing in the file shifts
    dst = work / 'deduped.pdf'
    try:
        dst.write_bytes(bytes(out))
    except Exception:
        return None, stats
    return dst, stats


def _repair_pdf(src_p: Path, work: Path, expect_pages: int = 0, timeout: int = 0,
                stats: dict = None):
    """Try to repair a malformed/corrupt PDF. qpdf FIRST, Ghostscript second.

    They fail differently and qpdf is far better at this: on a real corrupt manual
    (garbage bytes inside the content streams, page tree intact) Ghostscript's pdfwrite
    salvaged 1 of 21 pages while qpdf recovered all 21 perfectly. Preferring GS therefore
    turned a fully recoverable file into a lost one. A repair that returns FEWER pages
    than the source is rejected outright — a truncated 'repair' is worse than none.

    Duplicate object definitions are resolved FIRST (see `_dedupe_objects`), because qpdf's
    last-definition-wins silently prefers corrupt copies when a file contains a stitched-in
    duplicate of part of itself. `stats`, if given, is filled with what happened so the
    caller can report it instead of dropping content silently.
    Returns the repaired Path, else None."""
    src = src_p
    fixed, dstats = _dedupe_objects(src_p, work)
    if stats is not None:
        stats.update(dstats)
    if fixed is not None:
        src = fixed
    for _name, fn in (('qpdf', _qpdf_repair), ('gs', _gs_repair)):
        try:
            out = fn(src, work, timeout)
        except Exception:
            out = None
        if not out or not out.exists() or out.stat().st_size == 0:
            continue
        if expect_pages:
            try:
                if _page_count(out) < expect_pages:
                    continue                     # partial salvage -> keep looking
            except Exception:
                continue
        if stats is not None:
            stats['objects'] = _object_count(src_p)
            stats['objects_out'] = _object_count(out)
        return out
    return None


def _object_count(pdf: Path) -> int:
    """Number of objects pikepdf can see in a PDF, or -1. Used to report whether a repair
    dropped content rather than letting it vanish silently."""
    try:
        import pikepdf
        with pikepdf.open(str(pdf)) as p:
            return len(p.objects)
    except Exception:
        return -1


def _repair_note(stats: dict) -> str:
    """What the repair actually DID, for the per-file note and the report CSV.

    A repair used to report only that it happened, while quietly dropping objects — on the
    Nissan FSU manual it discarded a Form XObject drawn on all 21 pages and nobody could
    tell from the log. The object delta alone is a noisy signal (qpdf legitimately inlines
    indirect /Length objects, so a clean repair still shows a drop), which is why the real
    gate is the dangling-reference check in `_audit_output`; this is the audit trail."""
    bits = []
    if stats.get('dup'):
        bits.append(f"{stats['dup']} duplicate object(s), {stats.get('resolved', 0)} resolved")
    before, after = stats.get('objects', -1), stats.get('objects_out', -1)
    if before > 0 and after > 0 and after != before:
        bits.append(f'objects {before}->{after}')
    return ' (repaired malformed PDF' + (': ' + '; '.join(bits) if bits else '') + ')'


def _renders_ok(pdf: Path, timeout: int = 0) -> bool:
    """Can this PDF actually be rendered? Cheap one-page Ghostscript probe. Used on the
    paths that copy the source through byte-for-byte, so a corrupt file is caught and
    repaired instead of being faithfully reproduced as an unreadable copy.

    The probe image goes to a short temp folder, never beside the PDF: Ghostscript cannot
    write a path past Windows' 260-character limit, so a probe named after a deeply nested
    file failed to WRITE and read as "PDF does not render". Measured: all 143 files of one
    manual flagged "corrupt (repairable)" were the ones whose probe path was 260-270
    characters long; none of the 3,745 shorter ones were, and every one renders."""
    tmp = Path(tempfile.mkdtemp(prefix='probe_'))
    out = tmp / 'p.png'
    try:
        ok = _render_page_gray(pdf, 1, out, 36, timeout) and out.stat().st_size > 0
    except Exception:
        ok = False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return ok


def _qpdf_repair(src_p: Path, work: Path, timeout: int = 0):
    """Rewrite a damaged PDF through qpdf (via pikepdf), which reconstructs broken
    xref/trailer structure while keeping every page it can parse."""
    out = work / 'repaired_qpdf.pdf'
    try:
        import pikepdf
        with pikepdf.open(str(src_p)) as p:
            p.save(str(out))
    except Exception:
        return None
    return out if out.exists() and out.stat().st_size > 0 else None


def _gs_repair(src_p: Path, work: Path, timeout: int = 0):
    """Try to repair a malformed/corrupt PDF by rewriting it through Ghostscript's
    pdfwrite device (which tolerates and reconstructs a lot of broken structure).
    Returns the repaired Path on success, else None. Used as a fallback before a
    file is given up on — one bad download shouldn't just be lost in a big batch."""
    out = work / 'repaired.pdf'
    try:
        # progress = the rewritten PDF growing; killed only if it stalls, not if it's slow.
        # capture_output so Ghostscript's complaints ('Catalog dictionary not located in
        # file', 'No pages will be processed') never reach a shared console UNATTRIBUTED.
        # _run_stalled pipes them only when a stall watchdog is active; a caller passing
        # timeout=0 otherwise inherits stderr, and the messages carry no filename, so in a
        # batch there is no way to tell which PDF produced them.
        r = _run_stalled(
            [GS, '-o', str(out), '-sDEVICE=pdfwrite', '-dQUIET', '-dNOPAUSE', '-dBATCH',
             win_long(src_p)],
            lambda: out.stat().st_size if out.exists() else 0, timeout, text=True,
            capture_output=True)
    except Exception:
        return None
    return out if (r.returncode == 0 and out.exists() and out.stat().st_size > 0) else None


def _words(t: str) -> list:
    return re.findall(r'[^\W\d_]{3,}', (t or '').lower())


def _source_layer_unread(src_p: Path, idxs, src_words: Counter, out_words: Counter):
    """(source_match, output_match) when the SOURCE's own text layer never read its pages and
    ours does, else None. Asked only after a low text recall, before failing the file on it.

    The recall check scores our layer against the source's, which is only a fair test if the
    source's layer is the text the pages show. Measured on a 44-page 1985 body shop manual
    scanned upside down and stored with /Rotate 180: the scanner's OCR read the stored image,
    so its layer is "JeduInq aql lo acepns" for "surface of the bumper" -- and a correct
    Tesseract layer scored recall 0.00 against it and the file was FAILED, original kept,
    unsearchable. Losing text a page never showed is not damage this run did.

    So the sampled source pages are rendered as a viewer shows them (Ghostscript honours
    /Rotate) and read afresh, and the verdict needs BOTH: the source layer matches under 0.2 of
    what the pages show, AND our layer matches at least 0.5. A real loss fails the second test;
    so does a non-Latin book read with the wrong language (the fresh read is Tesseract's default
    model), so neither can slip through here. Unsure -- no render, too few words -- is None."""
    import tempfile
    if not TESS or not idxs:
        return None
    seen = Counter()
    with tempfile.TemporaryDirectory(prefix='owm_layer_') as td:
        for i in idxs:
            png = Path(td) / f'p{i}.png'
            if not _render_page_gray(src_p, i + 1, png, 200, timeout=120):
                return None
            try:
                r = subprocess.run([TESS, str(png), 'stdout'], capture_output=True,
                                   text=True, encoding='utf-8', errors='replace', timeout=300)
            except Exception:
                return None
            seen.update(_words(r.stdout))
    if sum(seen.values()) < 50:
        return None

    def match(words: Counter) -> float:
        tot = sum(words.values())
        return sum(min(n, seen[w]) for w, n in words.items()) / tot if tot else 0.0
    src_m, out_m = match(src_words), match(out_words)
    return (src_m, out_m) if src_m < 0.2 and out_m >= 0.5 else None


def _sampled_text(pdf: Path, idxs) -> tuple:
    """({page_index: text}, {unreadable page indexes}) for the sampled pages.

    Per-page, deliberately: a single page whose content stream cannot be decoded used to
    abort the whole sample and return ''. That silently disabled the text-survival check
    when it happened on the source side (too few words to compare), and produced a FALSE
    'searchable text lost' when it happened on the output side, throwing away a good file.
    Real case: page index 2 of a Nissan FSU manual raises PdfReadError while the other 20
    pages extract fine."""
    out, bad = {}, set()
    try:
        r = PdfReader(str(pdf))
        n = len(r.pages)
    except Exception:
        return {}, set(idxs)
    for i in idxs:
        if not (0 <= i < n):
            continue
        try:
            out[i] = r.pages[i].extract_text() or ''
        except Exception:
            bad.add(i)
    return out, bad


def _dangling_xobjects(page) -> set:
    """Names a page's content stream paints with `Do` that its resources do not define.

    A repair or rebuild that drops an XObject leaves the content stream still invoking it.
    Nothing else in the audit can see that: page count, links and text recall all pass while
    the page is missing whatever the object drew. Measured on a Nissan FSU manual whose
    repaired output kept `q /GS1 gs /Fm0 Do Q` on all 21 pages after /Fm0 was discarded,
    silently removing the footer."""
    try:
        data = page.get_contents().get_data()
    except Exception:
        return set()
    if not data:
        return set()
    try:
        res = page.get_inherited('/Resources')
    except Exception:
        res = None
    if res is None:
        res = page.get('/Resources')
    have = set(_xobjects(res))
    used = {m.group(1).decode('latin1', 'replace')
            for m in re.finditer(rb'(/[A-Za-z0-9_.\-]+)\s+Do\b', data)}
    return used - have


def _bad_font_widths(page) -> list:
    """Fonts on this page whose /Widths length contradicts /FirstChar../LastChar.

    Wrong glyph advances are invisible to every size- or count-based check but wreck the
    page: measured on a Nissan FSU manual where a repair picked a duplicate Helvetica-Bold
    dict carrying 221 widths for a 119-slot range, so headings rendered as `SECT I ON`."""
    out = []
    try:
        res = page.get_inherited('/Resources') or page.get('/Resources')
        fonts = res.get_object().get('/Font')
        fonts = fonts.get_object() if fonts else {}
    except Exception:
        return out
    for name in list(fonts.keys()):
        try:
            f = fonts[name].get_object()
            w, fc, lc = f.get('/Widths'), f.get('/FirstChar'), f.get('/LastChar')
            if w is None or fc is None or lc is None:
                continue
            want = int(lc) - int(fc) + 1
            if len(w.get_object()) != want:
                out.append(f'{name} {len(w.get_object())}!={want}')
        except Exception:
            continue
    return out


def _width_signatures(bad_widths) -> set:
    """The metric signatures ('256!=224') out of `_bad_font_widths` entries, dropping the
    font NAME. A rebuild may rename /dgp0, and a renamed pre-existing fault is still one."""
    return {s.split(' ', 1)[-1] for s in bad_widths}


def _page_image_bpcs(page) -> set:
    """BitsPerComponent of every image this page's own /Resources define. Empty when the
    page has no images or cannot be read. Used to tell OUR binarisation apart from a
    source raster that was already bilevel."""
    out = set()
    try:
        xo = page['/Resources']['/XObject'].get_object()
        for _n, o in xo.items():
            oo = o.get_object()
            if oo.get('/Subtype') == '/Image':
                out.add(int(oo.get('/BitsPerComponent', 8)))
    except Exception:
        pass
    return out


def _audit_output(out_p: Path, expect_pages, src_p: Path = None,
                  colour_pages=None, sample: int = 6) -> tuple:
    """Self-check the result against the SOURCE before anything is overwritten.
    Returns (fatal, warn): `fatal` means do not ship this file — keep the original.

    A compression run cannot be trusted on the size it reports: losing a page, a colour,
    a link or the text layer all make the file SMALLER, so damage and success look
    identical on the only number most runs print. Everything here is therefore compared
    against the source, and the checks are structural (no re-rendering), so they stay
    affordable on a 100k-file archive:

      * opens, and has exactly the source's page count       -> fatal
      * a page classified as COLOUR has not COLLAPSED to 1-bit -> fatal (the failure that
        silently destroyed colour wiring diagrams archive-wide). Collapse, not the presence
        of a 1-bit image: an already-bilevel source cannot have been binarised by us, and
        an MRC page legitimately carries a 1-bit mask beside its 8-bit tiles
      * nothing the content stream still paints has been dropped (`Do` on an XObject the
        resources no longer define)                           -> fatal
      * font /Widths arrays match their own /FirstChar../LastChar range — wrong advances
        wreck a page while every count-based check passes     -> fatal
      * searchable text survives, by WORD RECALL on sampled pages, not character count
        (a legitimate re-OCR differs in character count)      -> fatal below 50%
      * link annotations and bookmarks are not fewer          -> fatal (losing navigation is
        losing content; a file with none is unaffected, since the count cannot drop below 0)
    """
    try:
        r = PdfReader(str(out_p))
        got = len(r.pages)
    except Exception as ex:
        return f'output failed to open: {ex}', ''
    if not expect_pages:
        # FAIL CLOSED. An unknown expected count used to mean "skip the check", and the
        # callers helpfully supplied the RENDERED page count instead -- which is the one
        # number that cannot detect page loss, because it comes from the same step that
        # lost the pages. Unverifiable is not the same as fine.
        return 'source page count unknown — cannot verify the output', ''
    if got != expect_pages:
        return f'output has {got} pages, expected {expect_pages}', ''

    warn = []
    rsrc = None
    if src_p is not None and src_p.exists():
        try:
            rsrc = PdfReader(str(src_p))
        except Exception:
            rsrc = None

    def _src_page(i):
        try:
            return rsrc.pages[i] if rsrc is not None else None
        except Exception:
            return None

    # A colour page must not have been binarised BY THIS RUN. DIFFERENTIAL, like the
    # checks below: a page whose source raster was ALREADY 1-bit cannot have been
    # binarised by us, and failing the file over it keeps a bilevel original that no
    # amount of re-running will ever get past this guard. That combination is real, not
    # theoretical — a page can be classified colour on content the raster does not hold:
    # measured on Nissan R50/R51 `fwd.pdf`, whose page 1 is a 1-bit CCITTFax scan with a
    # blue "See supplement manual" note living in a /Widget appearance stream. The colour
    # is genuine, PT_COLOR_LINE passes the original page through losslessly to preserve
    # it — exactly the right outcome — and the old check then read the passed-through
    # source image as our own damage and FAILED the whole file, OCR included.
    # The test is COLLAPSE, not the mere presence of a 1-bit image: fatal only when the
    # output page is bilevel AND the source page was not. Asking "is there a 1-bit image
    # here" fails an MRC page, which is a mosaic of 8-bit DCT tiles PLUS a 1-bit JBIG2
    # mask — bpcs {8, 1} in the source AND in the output, so nothing was binarised and the
    # mask we passed through was read as our own damage. Measured on 2008 OpticBook scans
    # (`Z31 Z32 300ZX\1989 300ZX Z31\{BF,EM,EL,HA}.pdf`): page 1 has genuine colour, the
    # router sends it to PT_COLOR_LINE, that copies the ORIGINAL page through untouched —
    # and this check then failed the file, so it never got OCR'd either.
    #
    # Collapse still catches every real loss, including on an MRC page: binarising one
    # takes {8, 1} to {1}, which trips it. Do NOT relax this to `1 in bpcs(src)` — that
    # would let exactly that case through.
    for i in sorted(colour_pages or ())[:sample]:
        try:
            out_bpcs = _page_image_bpcs(r.pages[i])
        except Exception:
            continue
        if out_bpcs != {1}:
            continue        # still carries depth -> nothing collapsed
        sp = _src_page(i)
        if sp is not None and _page_image_bpcs(sp) == {1}:
            continue        # source was already bilevel -> nothing here was ours to lose
        return f'colour page {i + 1} was binarised to 1-bit', ''
    idxs = sorted({round(i * (got - 1) / max(1, sample - 1)) for i in range(min(sample, got))})
    # nothing still painted may have been dropped, and glyph metrics must be self-consistent.
    #
    # DIFFERENTIAL, like every other check here: a defect the SOURCE already carries is not
    # damage this run did, and refusing the result over it throws away a good output and
    # leaves the file unsearchable for a fault we faithfully preserved. Measured on a Nissan
    # Primera folder where every page-1 /dgp0 font ships 256 widths for a 224-slot range:
    # 18 of 20 files were reported FAILED with the originals kept — correct in that nothing
    # was damaged, useless in that nothing was OCR'd either. Unlike page count, text and
    # links, these conditions can pre-exist, which is why they are compared and not asserted
    # (the colour check above needs it for its own reason: an already-bilevel source page).
    def _inherited(bad, source_bad) -> bool:
        """Was this defect already in the source? Font names are compared on the METRIC
        signature only ('256!=224'), not the name — a rebuild may legitimately rename
        /dgp0, and a renamed pre-existing fault is still pre-existing."""
        return bool(bad) and not (set(bad) - set(source_bad))

    # An inherited defect is usually on EVERY page (it is the manual's own template font),
    # so it is tallied and reported once per file — one line per defect class, not one per
    # sampled page, which buried the rest of the note under six copies of itself.
    inh_x, inh_w, n_x, n_w = set(), set(), 0, 0
    for i in idxs:
        try:
            page = r.pages[i]
        except Exception:
            continue
        sp = _src_page(i)
        missing = _dangling_xobjects(page)
        if missing:
            if _inherited(missing, _dangling_xobjects(sp) if sp is not None else ()):
                inh_x |= missing
                n_x += 1
            else:
                return (f'page {i + 1} still draws {", ".join(sorted(missing))} but the output '
                        f'no longer defines it (content dropped)'), ''
        bad_w = _bad_font_widths(page)
        if bad_w:
            src_w = _bad_font_widths(sp) if sp is not None else []
            if _inherited(_width_signatures(bad_w), _width_signatures(src_w)):
                inh_w |= set(bad_w)
                n_w += 1
            else:
                return f'page {i + 1} has broken font metrics: {", ".join(bad_w)}', ''
    if n_x:
        warn.append(f'{n_x} of {len(idxs)} sampled pages draw undefined '
                    f'{", ".join(sorted(inh_x))} — already so in the source')
    if n_w:
        warn.append(f'{n_w} of {len(idxs)} sampled pages have broken font metrics '
                    f'{", ".join(sorted(inh_w))} — already so in the source')
    if src_p is None or not src_p.exists():
        return None, ''
    # text must survive. Pages neither side could read are excluded from BOTH word sets, so
    # one undecodable page can neither blind the check nor fake a loss.
    tb, bad_b = _sampled_text(src_p, idxs)
    ta, bad_a = _sampled_text(out_p, idxs)
    skip = bad_b | bad_a
    usable = [i for i in idxs if i not in skip]
    wb = Counter(_words('\n'.join(tb.get(i, '') for i in usable)))
    if not usable:
        warn.append(f'text check skipped: none of the {len(idxs)} sampled pages could be read')
    elif sum(wb.values()) >= 50:
        wa = Counter(_words('\n'.join(ta.get(i, '') for i in usable)))
        recall = sum(min(n, wa[w]) for w, n in wb.items()) / sum(wb.values())
        excl = f' ({len(skip)} of {len(idxs)} pages unreadable, excluded)' if skip else ''
        if recall < 0.5:
            unread = _source_layer_unread(src_p, usable, wb, wa)
            if unread is None:
                return f'searchable text lost (word recall {recall:.2f}){excl}', ''
            warn.append(f'source text layer did not read its own pages (it matches '
                        f'{unread[0]:.2f} of what they show, the new layer {unread[1]:.2f}); '
                        f'replaced')
        elif recall < 0.8:
            warn.append(f'text recall {recall:.2f}{excl}')
        elif skip:
            warn.append(f'text recall {recall:.2f}{excl}')
    # structure should not shrink
    try:
        s = PdfReader(str(src_p))

        def links(rd):
            n = 0
            for pg in rd.pages:
                a = pg.get('/Annots')
                if a:
                    try:
                        n += sum(1 for x in a.get_object()
                                 if x.get_object().get('/Subtype') == '/Link')
                    except Exception:
                        pass
            return n

        def bms(rd):
            def c(items):
                k = 0
                for it in items:
                    k += c(it) if isinstance(it, list) else 1
                return k
            try:
                return c(rd.outline)
            except Exception:
                return 0
        lb, la = links(s), links(r)
        bb, ba = bms(s), bms(r)
        # FATAL, not a warning. Losing navigation is losing content, and it is the exact
        # damage the graft exists to prevent: a plain rebuild from rendered pages kept 5 of
        # 249 links on one manual and lost all 248 bookmarks on another. Checking the OUTCOME
        # here (rather than only instrumenting `_graft_into_source`) catches every route to
        # the loss — a failed graft, a refactor, a library change.
        #
        # No "did it have any?" guard is needed and none should be added: `la < lb` cannot
        # fire when lb == 0, so a plain scan with no links still ships untouched, and only a
        # file that genuinely had something to lose is refused. It reads like an omission; it
        # is not.
        if la < lb:
            return f'link annotations lost ({lb}->{la})', ''
        if ba < bb:
            return f'bookmarks lost ({bb}->{ba})', ''
    except Exception:
        pass
    return None, (' (WARN: ' + ', '.join(warn) + ')' if warn else '')


def _verify_output(dest_p: Path, expect_pages) -> str:
    """Backwards-compatible thin wrapper: page-count/openability warning only."""
    fatal, warn = _audit_output(dest_p, expect_pages)
    return f' (WARN: {fatal})' if fatal else warn


def _detect_language(pdf: Path, work: Path, timeout: int = 0) -> str:
    """Guess the OCR language from page CONTENT (not filenames) via Tesseract OSD
    script detection — which reads a rendered image and reports its writing system
    without needing a text layer first, so it works on image-only scans. Renders a
    few evenly-spaced sample pages, tallies the dominant script (confidence-weighted)
    and maps it to a language. Falls back to 'eng' if detection is unavailable/unsure."""
    if not TESS or not GS:
        return 'eng'
    try:
        n = max(len(PdfReader(str(pdf)).pages), 1)
    except Exception:
        n = 1
    k = min(4, n)
    idxs = sorted({1 + round(i * (n - 1) / max(1, k - 1)) for i in range(k)})
    scores: dict = {}
    every: dict = {}      # EVERY vote, including sub-floor ones: counter-evidence
    for pageno in idxs:
        png = work / f'osd_{pageno}.png'
        try:
            # Clear any earlier render FIRST: `png.exists()` is the only check that the
            # render worked, and a stale file left by a previous call in the same work dir
            # would silently pass it — OSD would then vote on the wrong image. Measured: a
            # corrupt PDF that Ghostscript cannot open at all was labelled Cyrillic from a
            # leftover page of a different manual.
            png.unlink(missing_ok=True)
            subprocess.run([GS, '-sDEVICE=pnggray', '-r200', '-dNOPAUSE', '-dBATCH',
                            '-dQUIET', f'-dFirstPage={pageno}', f'-dLastPage={pageno}',
                            '-sOutputFile=' + str(png), win_long(pdf)],
                           capture_output=True, timeout=timeout or 120)
            if not png.exists() or png.stat().st_size == 0:
                continue
            r = subprocess.run([TESS, str(png), 'stdout', '--psm', '0'],
                               capture_output=True, text=True, timeout=timeout or 120)
        except Exception:
            continue
        script, conf = None, 0.0
        for line in (r.stdout or '').splitlines():
            s = line.strip()
            if s.startswith('Script:'):
                script = s.split(':', 1)[1].strip()
            elif s.startswith('Script confidence:'):
                try:
                    conf = float(s.split(':', 1)[1].strip())
                except ValueError:
                    conf = 0.0
        if not script:
            continue
        every[script] = every.get(script, 0.0) + conf
        # Only trust a CONFIDENT script vote — sparse pages emit low-confidence noise
        # (often a spurious 'Cyrillic') that otherwise accumulates into a wrong language.
        if conf >= MIN_OSD_SCRIPT_CONF:
            scores[script] = scores.get(script, 0.0) + conf
    if not scores:
        return 'eng'                       # no confident page -> safe default
    best = max(scores, key=scores.get)
    # A non-Latin verdict REPLACES the safe default with a different Tesseract model, so it
    # has to outweigh the Latin evidence — not merely scrape over the noise floor. The floor
    # alone DISCARDS the sub-floor votes, and agreement across several weak pages then loses
    # to a single marginal outlier. Measured on Nissan R50/R51 `fwd.pdf`, an English manual:
    # pages 1-2 voted Latin at 2.19 and 1.54, page 3 Katakana at 3.21, page 4 Cyrillic at
    # 0.70. Only Katakana cleared 3.0, so it won alone and the file OCR'd as jpn+eng —
    # 'MAINTENANCE' came out 'WAMMTENANEE' and the leader dots became katakana. Summed, the
    # Latin evidence (3.73) is the stronger claim, and 3.21 is noise anyway: the floor's own
    # measurements put genuine dense pages at ~15-20. Sub-floor votes still cannot WIN a
    # file (a spurious Cyrillic at 0.6 elects nothing); they only argue against a marginal
    # non-Latin winner, and losing that argument falls back to the documented safe default.
    if best != 'Latin' and every.get('Latin', 0.0) > scores[best]:
        return 'eng'
    return _available_ocr_lang(_SCRIPT_LANG.get(best, 'eng'))


# Script -> the Unicode ranges that prove it, for the text-layer guard below.
_SCRIPT_RANGES = {
    'Cyrillic': ((0x0400, 0x052F),),
    'Japanese': ((0x3040, 0x30FF), (0x4E00, 0x9FFF), (0xFF66, 0xFF9D)),
}


def _text_script(text: str, floor: float = 0.20) -> str:
    """Which non-Latin script dominates this text, or '' — by share of its LETTERS.

    Used to cross-check the OCR language against a text layer the source already has.
    Needs a real share (default 20%) so a stray Cyrillic glyph in an English manual, or a
    trademark sign, cannot swing the verdict."""
    letters = [c for c in (text or '') if c.isalpha()]
    if len(letters) < 50:
        return ''
    for script, ranges in _SCRIPT_RANGES.items():
        n = sum(1 for c in letters if any(lo <= ord(c) <= hi for lo, hi in ranges))
        if n / len(letters) >= floor:
            return script
    return ''


def _resolve_language(src_p: Path, work: Path, language: str, timeout: int = 0) -> tuple:
    """(language, note) — settle the OCR language for one file, and say so in the note.

    Two independent sources, because either alone gets it wrong:
      * 'auto' -> `_detect_language`, Tesseract OSD over rendered sample pages. It reads
        images, so it works on an image-only scan — but it returns 'eng' whenever no page
        clears MIN_OSD_SCRIPT_CONF, and it cannot see a text layer that already proves the
        script.
      * a GUARD on the source's existing text layer, applied however the language was
        chosen. OCR'ing a Cyrillic manual as English does not merely read it worse: it
        replaces real text with Latin noise. Measured on a 532-page Suzuki Vitara manual
        whose every sampled page is Cyrillic — re-OCR'd as 'eng' it scored word recall 0.00
        against its own source and the audit had to throw the whole file away.
    The guard only ever ADDS the script's pack (filtered to what is installed), so an
    explicit --language is honoured for everything it can actually cover."""
    note = ''
    if language == 'auto':
        language = _detect_language(src_p, work, timeout)
        note = f' (lang:{language} auto)'
    try:
        n = len(PdfReader(str(src_p)).pages)
    except Exception:
        n = 0
    if not n:
        return language, note
    idxs = sorted({round(i * (n - 1) / 3) for i in range(min(4, n))})
    text, _bad = _sampled_text(src_p, idxs)
    script = _text_script('\n'.join(text.values()))
    if not script:
        return language, note
    want = _available_ocr_lang(_SCRIPT_LANG.get(script, 'eng'))
    have = set(language.split('+'))
    missing = [p for p in want.split('+') if p not in have]
    if missing:
        language = '+'.join(list(dict.fromkeys(language.split('+') + missing)))
        note = (f' (lang:{language} — source text layer is {script}, '
                f'requested language lacked it)')
    return language, note


# ── Lossless rewrite (born-digital) ──────────────────────────────────────────
#
# A born-digital PDF must never be rasterised, so this tool's whole compression pipeline is
# off-limits to it and it was copied out byte-for-byte. That left real money on the table:
# these files are big because of how their bytes are STORED, not because of what they draw,
# and storage can be changed without touching a single drawing operator.
#
# Measured on 2020 WRX - WRX STI SERVICE MANUAL G1740BE.pdf (537,575,830 bytes, 7,376 pages,
# FrameMaker 7.2 -> Acrobat Distiller 9, PDF 1.4, 489,674 loose objects):
#
#     tier 1  Flate the unfiltered streams, bundle objects into /ObjStm   537.6 -> 329.8 MB
#     tier 2  drop the per-illustration XMP packets                       329.8 -> 233.5 MB
#     tier 3  re-Deflate every stream with zopfli                         233.5 -> 185.7 MB
#
# -65.4% with every page's decoded content byte-for-byte identical. Where it comes from:
#
# TIER 1. Half that file (254.6 MB of 537.6) was XMP metadata stored with NO FILTER AT ALL.
# That is deliberate on Adobe's part, not a bug: XMP is meant to be locatable by scanning raw
# bytes for `<?xpacket`, in any file format, and it is whitespace-padded so a tool can rewrite
# it in place without reflowing the file. Both properties die under compression. For a working
# file being round-tripped that trade is sound; for a distributed archive it is dead weight.
# PDF 1.4 also predates object streams, so 489,674 object headers sat uncompressed too.
#
# TIER 2. Those XMP packets are per-ILLUSTRATION, not per-document. Each drawing was authored
# in Illustrator and placed into a FrameMaker book, and Distiller hung the source artwork's own
# XMP off the marked-content property dictionary for that drawing:
#     Page /Resources /Properties /MC0..MC7 -> << /Title /Author /Creator /Metadata >>
# 44% of it is a base64-encoded JPEG *preview thumbnail* of the artwork. Two families exist and
# both must be handled — this was measured the hard way, after 9,898 streams vanished from an
# output whose page count, annotation count, outline count and page fingerprints all matched:
#     7,711 typed   /Type /Metadata /Subtype /XML   unfiltered   254.6 MB  placed .ai files
#     9,898 untyped  no /Type at all               already Flate  28.9 MB  placed .eps files
# The document-level packet in /Root /Metadata is KEPT. Only the `/Metadata` key is deleted
# from each carrier, never the carrier dict itself: the page content stream references those
# property dicts by name (`/MC0 BDC`), so removing one would break marked content.
#
# TIER 3. Distiller's Deflate is weak. Measured over a 300-stream sample: zlib level 6 gets
# 8.1%, level 9 gets 8.7%, and zopfli 15 iterations gets 19.9%. Zopfli emits an ORDINARY
# Deflate stream — same format, every reader reads it, decompression speed unchanged — it just
# spends far more encoder time choosing matches (shortest-path over the real bit cost rather
# than greedy) and block splits. It is ~700x slower than zlib-9, so it is opt-in.
#
# WHAT THESE TIERS CANNOT DO, BY CONSTRUCTION: no page is rendered and no drawing operator
# is touched. Tiers 1 and 3 change only compression, and each recompressed stream is accepted
# only if it decodes to the identical bytes. Tier 2 is the only tier that alters the object
# graph, which is why the document-level checks below exist. The image steps further down
# (dedupe, and the JPEG pass that runs by default) are the ones that touch images.

LOSSLESS_MIN_SAVINGS = 0.03   # under 3% smaller, keep the original bytes — not worth a rewrite

# --born-digital LEVEL -> what the lane does. One option instead of seven: each level is the
# previous one plus one more step, so there is no combination to get wrong.
#   copy      byte-for-byte, the lane is off
#   lossless  tiers 1+2 and duplicate-image merge: every page decodes to identical bytes
#   full      + JPEG the losslessly stored images (the default)
#   max       + zopfli (tier 3)
BORN_DIGITAL_LEVELS = ('copy', 'lossless', 'full', 'max')


def born_digital_options(level: str) -> dict:
    """compress_one / preview_one keyword arguments for a --born-digital level."""
    i = BORN_DIGITAL_LEVELS.index(level)
    return {'lossless': i >= 1,
            'recompress_images': RECOMPRESS_IMAGES_Q if i >= 2 else 0,
            'lossless_zopfli': i >= 3}
ZOPFLI_ITERATIONS = 15        # what the 19.9% was measured at; higher buys little for the time
_ZOPFLI_BATCH_BYTES = 40 * 1024 * 1024   # decoded bytes in flight per batch, to bound memory
# qpdf GENERATES these two itself on save, so recompressing them here is thrown away.
_LOSSLESS_SKIP_TYPES = ('/ObjStm', '/XRef')


# Passwords tried, in order, when a source PDF turns out to be encrypted.
#
# Measured across the archive's encrypted PDFs (Toyota/Lexus service manuals, RC4-128 R3/V2
# written by Acrobat Distiller 4.05): every single one opens with an EMPTY user password. The
# encryption is not there to keep anyone out — it carries only owner PERMISSION FLAGS
# (extract off, modify off, printing allowed). '' covers those; 'vector' is the one non-empty
# password known to be used in this archive.
#
# Whatever the source carried, the rewrite saves DECRYPTED: the permission flags are dropped
# on purpose, not preserved. That is a deliberate semantic change to the file and the only
# thing in this lane that is not byte-faithful to the original's container, so every such
# file says so in its note and in the report's `note` column. Page content is still untouched
# and still verified — dropping a permission flag cannot change what a page draws.
_LOSSLESS_PASSWORDS = ('', 'vector')


def _open_pdf(pdf_path: Path, **kw):
    """pikepdf.open, trying each known password in turn.

    Both the fingerprint and the rewrite must open a file the SAME way, or the guard compares
    a file it could read against one it could not and reports a spurious failure — hence one
    helper rather than a password argument threaded through two call sites.

    Raises the last PasswordError if none of them fit, so a genuinely locked file is skipped
    with a real reason instead of being silently treated as unreadable."""
    import pikepdf
    last = None
    for pw in _LOSSLESS_PASSWORDS:
        try:
            return pikepdf.open(str(pdf_path), password=pw, **kw)
        except pikepdf.PasswordError as ex:
            last = ex
    raise last


def _flattentree_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, report, error). Returns `src_p` untouched unless qpdf refuses the file's page
    tree as too deeply nested; then reads a copy whose pages all hang off the root /Pages node.

    It runs FIRST, before the decrypt: every pass after it opens the file with pikepdf, and on such a
    file each of them gives up -- the decrypt reads it as unreadable, the page count comes back 0,
    and the file was failed as "source page count unknown (no reader could open it)" although MuPDF
    and Ghostscript read it fine. Measured on a 391-page scanned bulletin collection: leaves at depth
    170 under 191 intermediate nodes. `pdfrepair.flatten_page_tree` has what changes and its audit."""
    if not pdfrepair.is_deep_page_tree(src_p):
        return src_p, None, None
    out = work / 'flattened' / src_p.name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        rep = pdfrepair.flatten_page_tree(src_p, out)
    except Exception as ex:
        return src_p, None, f'page tree too deeply nested and could not be flattened: {ex}'
    return out, rep, None


def _decrypt_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, did_decrypt, error). Returns `src_p` untouched when the file is not
    encrypted, so this is free on the normal path and safe to re-run over a done tree.

    Why every lane needs this, not just the lossless one — MEASURED, because the obvious
    guess is wrong. ocrmypdf does raise `EncryptedPdfError`, but only when it cannot
    decrypt; these files carry an EMPTY user password, so it opens them happily and its
    save drops the encryption anyway. Every lane that re-saves through qpdf or ocrmypdf is
    therefore already fine. The BYTE-COPY paths are the real gap: a born-digital PDF copied
    untouched, a lossless rewrite that missed its floor, an in-place file left as-is. On an
    encrypted born-digital fixture the output came out still encrypted, with extraction and
    accessibility still withheld — a locked file in a searchable archive.

    What the encryption on these files actually is (measured across the archive's
    encrypted publications — RC4-128 `/V 2 /R 3`, Acrobat Distiller): an EMPTY user
    password plus owner permission flags such as `/P -1340`, which withhold text
    extraction and accessibility while letting the file open. Nothing is protected; the
    flags only inconvenience a reader and anything that wants to index the text — which
    includes this tool.

    **This drops those permission flags deliberately**, and that is a real semantic change
    to the file, so it is never silent: every such file says so in its note and in the
    report. Page content is untouched and still audited — dropping a permission flag
    cannot change what a page draws.

    Two guards, because this feeds a bulk rewrite of the only copy of the document, and
    they are the same two the sister project's standalone decrypter uses:
      * the output is reopened and must have the SAME page count, and
      * it must no longer be encrypted,
    or the file is failed with a reason instead of being processed from a bad copy."""
    import pikepdf
    try:
        with pikepdf.open(str(src_p)) as p:
            if not p.is_encrypted:
                return src_p, False, None
            pages_in = len(p.pages)
    except pikepdf.PasswordError:
        pass                        # encrypted with a password we have to go looking for
    except Exception:
        return src_p, False, None   # unreadable: the repair path reports this far better
    # Same name in a scratch dir, so `src_p.name` still reads correctly in every report.
    out = work / 'decrypted' / src_p.name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _open_pdf(src_p) as p:         # tries the known passwords in turn
            pages_in = len(p.pages)
            p.save(str(out))                # no `encryption=`, so qpdf writes it in clear
        with pikepdf.open(str(out)) as chk:
            if chk.is_encrypted:
                return src_p, False, 'decrypt failed: output is still encrypted'
            if len(chk.pages) != pages_in:
                return (src_p, False, f'decrypt failed: page count {pages_in} -> '
                                      f'{len(chk.pages)}')
    except pikepdf.PasswordError:
        return src_p, False, 'encrypted: none of the known passwords fit'
    except Exception as ex:
        return src_p, False, f'decrypt failed: {ex}'
    return out, True, None


def _dewatermark_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, result, error). Returns `src_p` untouched when the file carries no
    re-distributor stamp, so this costs one page-sample on the normal path.

    WHY THIS RUNS ON THE SOURCE, before anything else reads it, and not on the output the
    way the link fix does. A stamp is drawn by a content-stream operator, and deleting the
    operator is exact. But the raster lane RENDERS each page to an image: after that the
    stamp is part of the pixels, and no operator-level removal is possible any more -- the
    only remaining option would be repainting a region of a scan, which this tool will not
    do. Cleaning the source first means every lane ships a clean file for free, including
    the two that copy bytes (born-digital, and an in-place file nothing else touched).

    It also has to run before OCR, or the text layer gets the stamp typed into it on every
    page -- a phrase repeated 15,504 times in one manual, which is exactly the kind of
    per-page boilerplate `_boilerplate_lines` exists to discount.

    A FAILURE HERE IS NOT A FILE FAILURE. If the audit inside `clean_file` rejects the
    rewrite, the source is used unchanged: the file is still compressed, still OCR'd, still
    shipped, and the row says the stamp was found and left. Failing the file instead would
    trade a good compression for a cosmetic one, against the rule that a missed improvement
    is fine and damage is not."""
    out = work / 'dewatermarked' / src_p.name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = pdfwatermark.clean_file(src_p, out)
    except Exception as ex:
        return src_p, None, f'{ex.__class__.__name__}: {ex}'
    if not res['found'] or res['err'] or not out.exists():
        return src_p, res, res['err']
    return out, res, None


def _fixspaces_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, result, error). Returns `src_p` untouched when no font shows the
    box-space fault (see pdfspaces.py), so this costs one font walk on the normal path.

    WHY ON THE SOURCE, for the same reason as `_dewatermark_source`: the fix is exact at the
    font level (three edits, one byte of font data), but once the raster lane has rendered a
    page the boxes are pixels. Fixed first, every lane ships spaces -- including the two that
    copy bytes (born-digital, and an in-place file nothing else touched), which is where
    these files mostly are: the fault lives in born-digital converter output.

    A FAILURE HERE IS NOT A FILE FAILURE: `clean_file` audits its rewrite (page count, every
    content stream byte-identical, font count, no font still faulty) and, if that fails, the
    source is used unchanged and the row says so."""
    out = work / 'spacesfixed' / src_p.name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = pdfspaces.clean_file(src_p, out)
    except Exception as ex:
        return src_p, None, f'{ex.__class__.__name__}: {ex}'
    if not res['found'] or res['err'] or not out.exists():
        return src_p, res, res['err']
    return out, res, None


def _mergefonts_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, result, error). Returns `src_p` untouched when no TrueType face is
    embedded more than once (see pdffonts.py), so this costs one font walk on the normal path.

    WHY ON THE SOURCE, like the stamp and box-space fixes before it: the saving is in font
    programs, which only exist while the pages are still vector -- the born-digital and
    in-place lanes, which copy bytes and are exactly where a producer that embeds a fresh
    subset per page leaves its files (measured: 755 programs, 18.3 MB of a 29.3 MB chapter,
    29.3 -> 11.1 MB merged). Merged first, every lane ships the smaller file; a raster lane
    renders identically, since the merged font draws every page pixel for pixel the same.

    A FAILURE HERE IS NOT A FILE FAILURE: `clean_file` keeps its rewrite only if the file
    shrank, every page's text is identical and a sample renders pixel-identical; otherwise
    the source is used unchanged and the row says so."""
    out = work / 'fontsmerged' / src_p.name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = pdffonts.clean_file(src_p, out, render_sample=12, text_sample=0)
    except Exception as ex:
        return src_p, None, f'{ex.__class__.__name__}: {ex}'
    if not res['faces'] or res['err'] or not out.exists():
        return src_p, res, res['err']
    return out, res, None


def _osd_read(src_p: Path, work: Path, index: int):
    """(rotate, confidence) Tesseract OSD gives page `index` (0-based) as a viewer shows it --
    Ghostscript honours /Rotate -- or None. 300 dpi: at 100 dpi most pages of a scanned
    manual were "too few characters", and page 6 of the measured sideways book read as Tamil."""
    png = work / 'orient' / f'p{index + 1}.png'
    png.parent.mkdir(parents=True, exist_ok=True)
    png.unlink(missing_ok=True)       # a stale render must never be read as this page
    if not _render_page_gray(src_p, index + 1, png, 300, timeout=120):
        return None
    try:
        r = subprocess.run([TESS, str(png), 'stdout', '--psm', '0'], capture_output=True,
                           text=True, encoding='utf-8', errors='replace', timeout=120)
    except Exception:
        return None
    finally:
        png.unlink(missing_ok=True)
    return pdforient.parse_osd(r.stdout)


def _orient_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, result, error). Returns `src_p` untouched when no group of scan pages
    reads as turned (see pdforient.py); on an upright scan that costs about three OSD reads
    per stored /Rotate, and nothing on a born-digital file. A failure here is not a file
    failure: the source is read unchanged and the row says so."""
    if not TESS:
        return src_p, None, 'tesseract not found'
    try:
        import pikepdf
        with pikepdf.open(str(src_p)) as pdf:
            res = pdforient.plan(pdf, lambda i: _osd_read(src_p, work, i))
            if not res['groups']:
                return src_p, res, None
            out = work / 'oriented' / src_p.name
            out.parent.mkdir(parents=True, exist_ok=True)
            res['pages'] = pdforient.apply(pdf, res['groups'])
            pdf.save(str(out))
    except Exception as ex:
        return src_p, None, f'{ex.__class__.__name__}: {ex}'
    return out, res, None


def _replacetext_source(src_p: Path, work: Path) -> tuple:
    """(path_to_read, result, error) for --replace-text. Returns `src_p` untouched when no
    page carries a separable invisible layer. See `_strip_text_layer`."""
    out = work / 'textstripped' / src_p.name
    res = _strip_text_layer(src_p, out)
    if res['err']:
        return src_p, res, res['err']
    return (out if res['pages'] else src_p), res, None


def _replacetext_note(res) -> str:
    if not res or not res['pages']:
        return ''
    note = f' (source text layer dropped on {res["pages"]} pg)'
    if res['left']:
        note += f' ({res["left"]} pg still carry text and keep it)'
    return note


def _lossless_sample_pages(n: int, want: int = 12) -> list:
    """Deterministic spread of page indices to fingerprint: both ends plus an even spread.
    Deterministic so the same file verifies identically on every run."""
    if n <= 0:
        return []
    if n <= want:
        return list(range(n))
    idx = {0, 1, n - 1, n - 2}
    idx.update(round(i * (n - 1) / (want - 1)) for i in range(want))
    return sorted(i for i in idx if 0 <= i < n)


def _lossless_fingerprint(pdf_path: Path, exact_images: bool = True) -> dict:
    """Everything the guard compares, or None if it cannot be read.

    None means SKIP THE REWRITE — never "passed". That distinction is the whole reason this
    returns None instead of an empty dict: the text-survival guard was silently a no-op on
    files whose source pypdf could not open, so unreadable files sailed through unguarded.

    `content_decoded` is the document-wide total, not a sample, and it is the check that
    earns its keep: when 9,898 XMP streams were being removed unnoticed, every count and
    every sampled page still matched, and this total was what exposed it."""
    import pikepdf
    try:
        with _open_pdf(pdf_path) as p:
            fp = {'pages': len(p.pages)}
            fp['annots'] = sum(len(pg.obj.get('/Annots') or []) for pg in p.pages)
            with p.open_outline() as ol:
                def _cnt(items):
                    return sum(1 + _cnt(i.children) for i in items)
                fp['outline'] = _cnt(ol.root)
            fp['dests'] = '/Names' in p.Root
            # A null entry IS an absent one (ISO 32000, 7.3.7) and qpdf drops it on save.
            fp['docinfo'] = ({str(k): str(v) for k, v in p.docinfo.items() if v is not None}
                             if p.trailer.get('/Info') is not None else {})
            # Parsed FIELDS, never bytes: pikepdf renormalises the packet on save (measured
            # 3,555 -> 1,461 bytes on the WRX manual, dropping only whitespace padding and
            # reordering attributes), so a byte comparison fails on every single file.
            # Is the source's packet even XMP? Measured on 2014_Forester.pdf: /Root /Metadata
            # holds 3,360 bytes of binary with no xpacket marker at all, so pikepdf discards it
            # and writes a valid empty packet. Nothing readable is lost — but comparing PARSED
            # fields cannot see it either (both sides yield zero fields), so the replacement
            # would go unmentioned. `xmp_ok` exists to put it in the file's note. It is
            # deliberately NOT one of the keys `_lossless_verify` compares: the output's packet
            # is valid by construction, so comparing it would fail every such file.
            #
            # This MUST run before open_metadata(): on an unparseable packet that call replaces
            # it IN MEMORY ("Error occurred parsing XMP, replacing with empty XMP"), so asking
            # afterwards always reports a valid packet and the check silently never fires.
            fp['xmp_ok'] = True
            m = p.Root.get('/Metadata')
            if isinstance(m, pikepdf.Stream):
                try:
                    head = m.read_bytes()[:2048]
                    fp['xmp_ok'] = (b'<?xpacket' in head or b'<x:xmpmeta' in head
                                    or b'<rdf:RDF' in head)
                except Exception:
                    fp['xmp_ok'] = False
            try:
                with p.open_metadata() as m:
                    fp['xmp'] = {k: str(v) for k, v in dict(m).items()}
            except Exception:
                fp['xmp'] = None
            per, total, parts = {}, 0, 0
            sample = set(_lossless_sample_pages(len(p.pages)))
            for i, pg in enumerate(p.pages):
                h = hashlib.sha1() if i in sample else None
                c = pg.obj.get('/Contents')
                for s in (c if isinstance(c, pikepdf.Array) else [c]):
                    if s is None:
                        continue
                    b = s.read_bytes()
                    total += len(b)
                    parts += 1
                    if h is not None:
                        h.update(b)
                if h is not None:
                    res = pg.obj.get('/Resources')
                    xo = res.get('/XObject') if res is not None else None
                    if xo is not None:
                        for k in sorted(xo.keys()):
                            try:
                                x = xo[k]
                                if not exact_images and x.get('/Subtype') == '/Image':
                                    # A JPEG'd image cannot match its pixels, by design, so
                                    # hold it to what the page relies on: it is still there,
                                    # same size, same colour space. Never the ICC stream's
                                    # objgen -- qpdf renumbers objects on save.
                                    cs = x.get('/ColorSpace')
                                    cs = cs[0] if isinstance(cs, pikepdf.Array) else cs
                                    h.update(f'{x.get("/Width")}x{x.get("/Height")} {cs} '
                                             f'{x.get("/BitsPerComponent")}'.encode())
                                else:
                                    h.update(x.read_bytes())
                            except Exception:
                                pass
                    per[i] = (h.hexdigest(), str(pg.obj.get('/MediaBox')),
                              str(pg.obj.get('/Rotate', '')))
            fp['sample'] = per
            fp['content_parts'] = parts
            fp['content_decoded'] = total
            return fp
    except Exception:
        return None


def _lossless_verify(base: dict, out_p: Path, exact_images: bool = True) -> str:
    """'' if the rewrite is sound, else a short description of WHAT differs (for the report).
    Cheapest discriminators first, so a broken output costs a page count, not a full re-read."""
    got = _lossless_fingerprint(out_p, exact_images)
    if got is None:
        return 'output could not be re-opened for verification'
    for key, what in (('pages', 'page count'), ('annots', 'annotation count'),
                      ('outline', 'bookmark count'), ('dests', 'named destinations'),
                      ('content_parts', 'content stream count'),
                      ('content_decoded', 'decoded content bytes'),
                      ('docinfo', 'document info'), ('xmp', 'document XMP fields'),
                      ('sample', 'page content fingerprints')):
        if got[key] != base[key]:
            a, b = base[key], got[key]
            if key in ('sample', 'docinfo', 'xmp'):
                return f'{what} differ'
            return f'{what} {a} -> {b}'
    return ''


def _strip_private_xmp(pdf) -> dict:
    """Delete the `/Metadata` key from every carrier EXCEPT the document catalog. Returns
    {'typed': n, 'untyped': n} — both families, counted separately because they arrived in
    the archive from different authoring eras and only one of them is ever large."""
    import pikepdf
    keep = pdf.Root.get('/Metadata')
    keep_id = keep.objgen if keep is not None else None
    n = {'typed': 0, 'untyped': 0}
    for o in pdf.objects:
        if not isinstance(o, (pikepdf.Dictionary, pikepdf.Stream)):
            continue
        try:
            m = o.get('/Metadata')
        except Exception:
            continue
        if m is None or (keep_id is not None and m.objgen == keep_id):
            continue
        typed = isinstance(m, pikepdf.Stream) and m.get('/Type') is not None
        n['typed' if typed else 'untyped'] += 1
        del o['/Metadata']
    return n


def _zopfli_available() -> bool:
    try:
        import zopfli.zlib          # noqa: F401
        return True
    except Exception:
        return False


def _zopfli_one(buf: bytes) -> bytes:
    """Worker body — imports inside so it survives Windows spawn without a global."""
    import zopfli.zlib
    return zopfli.zlib.compress(buf, numiterations=ZOPFLI_ITERATIONS)


def _zopfli_streams(pdf, workers: int, progress=None) -> dict:
    """Re-Deflate every single-filter Flate stream with zopfli, in parallel.

    A stream is replaced only when the new bytes are SMALLER and decode to bytes identical
    to the original's — so this cannot alter what any page draws, and a stream zopfli cannot
    improve simply keeps what it had. Streams are fed in size-bounded batches because a
    7,000-page manual holds ~1 GB of decoded content and materialising all of it at once
    would trade a compression win for an OOM."""
    import pikepdf
    import zlib
    todo = []
    for o in pdf.objects:
        if not isinstance(o, pikepdf.Stream):
            continue
        # Single /FlateDecode only. A filter CHAIN or an image codec (DCT, JBIG2, CCITT)
        # is either not ours to re-encode or would need the chain rebuilt.
        if str(o.get('/Filter')) != '/FlateDecode':
            continue
        if str(o.get('/Type') or '') in _LOSSLESS_SKIP_TYPES:
            continue
        todo.append(o)
    stat = {'streams': len(todo), 'shrunk': 0, 'kept': 0, 'before': 0, 'after': 0}
    if not todo:
        return stat
    i = 0
    with cf.ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        while i < len(todo):
            batch, dec, nbytes = [], [], 0
            while i < len(todo) and nbytes < _ZOPFLI_BATCH_BYTES:
                o = todo[i]
                i += 1
                try:
                    d = o.read_bytes()
                except Exception:
                    continue          # undecodable stream: leave it exactly as it is
                batch.append(o)
                dec.append(d)
                nbytes += len(d)
            for o, d, new in zip(batch, dec, pool.map(_zopfli_one, dec)):
                old = o.read_raw_bytes()
                stat['before'] += len(old)
                ok = False
                if len(new) < len(old):
                    try:
                        ok = zlib.decompress(new) == d
                    except Exception:
                        ok = False
                if ok:
                    o.write(new, filter=pikepdf.Name('/FlateDecode'))
                    stat['after'] += len(new)
                    stat['shrunk'] += 1
                else:
                    stat['after'] += len(old)
                    stat['kept'] += 1
            if progress:
                progress(min(i, len(todo)), len(todo))
    return stat


# ── Duplicate images and JPEG re-encoding (born-digital) ─────────────────────
#
# Measured on a 2019-2022 Acura RDX body chapter (252,384,487 bytes, 1,941 pages), split out
# of a 977 MB Firefox "Print to PDF" capture (cairo 1.17.4): 240 MB of the file is 2,528
# illustrations -- shaded renders, the website's JPEGs decoded by cairo and stored back as
# 8-bit Flate RGB. Fonts are 4.2 MB, page content 1.9 MB. Tiers 1-3 above cannot touch that:
# the source rewrite scored 2.7% and was discarded. Over all 2,265 unique images:
#
#     stored now (Flate, no predictor)                  217.4 MB
#     exact PNG predictors + zlib 9                     200.7 MB   (92%)
#     ... with near-neutral images forced to gray       ~78% on a 10% sample
#     JPEG 2000 reversible                              144% -- BIGGER
#     JPEG quality 85                                    62.8 MB   (29%)
#     plus 159 images stored 2-6 times over              22.2 MB   of exact duplicates
#
# Not one of the 2,036 RGB images was EXACTLY neutral (the old JPEG's chroma noise survives),
# so "store the grey ones as grey" is not lossless here either. Re-JPEGing an image that was
# a JPEG to begin with is one more generation, not a rasterisation: no page is rendered, no
# operator is touched, text and links stay vector. At q85 the in-image labels and blue link
# text were indistinguishable from the original at 3x zoom. Both run by default: these are
# diagrams, not photographs, and a second JPEG generation costs nothing a reader of a workshop
# manual can see. `--born-digital lossless` stops before the JPEG pass.

RECOMPRESS_IMAGES_Q = 85         # JPEG quality the `full` born-digital level uses
_IMG_JPEG_MIN_PIXELS = 64 * 64   # below this the JPEG header outweighs any saving
_IMG_JPEG_MAX_RATIO = 0.9        # keep the original unless the JPEG is 10% smaller
# Floor on PSNR(original, decoded JPEG). Not a quality knob -- a "did the encode go wrong"
# check (wrong channel count, mis-sized buffer, an image that is really a mask), which on
# real data also turns away small text-heavy charts -- see _recompress_images' docstring.
_IMG_JPEG_MIN_PSNR = 30.0
# Single filters whose decoded output is plain samples we can re-encode. A chain, or an
# image codec (DCT, JPX, JBIG2, CCITT), is left exactly as it is.
_IMG_REENCODE_FILTERS = ('None', '/FlateDecode', '/LZWDecode', '/RunLengthDecode')
# --reencode-jpeg: an image ALREADY stored as JPEG is re-encoded only when that saves at
# least a quarter (the raster path's own --min-savings default): a second JPEG generation is
# a real loss, so it has to buy a real saving, not a rounding error.
_IMG_DCT_MAX_RATIO = 0.75


def _image_key(o, canon: dict):
    """Identity of an image XObject for de-duplication: its raw stream bytes plus its
    dictionary, with indirect references named by the CANONICAL object they map to -- so two
    images whose /SMask objects were themselves duplicates compare equal on the next pass."""
    import pikepdf

    def norm(v):
        if isinstance(v, (pikepdf.Dictionary, pikepdf.Stream, pikepdf.Array)) and v.is_indirect:
            return ('ref', canon.get(v.objgen, v.objgen))
        if isinstance(v, pikepdf.Array):
            return tuple(norm(x) for x in v)
        if isinstance(v, pikepdf.Dictionary):
            return tuple(sorted((str(k), norm(v[k])) for k in v.keys()))
        return repr(v)
    d = tuple(sorted((str(k), norm(o.stream_dict[k])) for k in o.stream_dict.keys()
                     if k not in ('/Length', '/DL')))
    return hashlib.sha256(o.read_raw_bytes()).digest(), d


def _dedupe_images(pdf) -> dict:
    """Point every reference to a byte-identical image XObject at one copy. Exact: the kept
    object has the same raw bytes AND the same dictionary as every one it replaces, so no
    page can draw differently; qpdf then drops the unreferenced copies on save.

    Measured on the RDX body chapter: 421 image objects in 159 groups, 22.2 MB redundant --
    the same illustration placed on several pages, each placement embedded afresh by cairo.

    Runs to a fixpoint (at most 4 passes) because an image's identity includes its /SMask
    reference: duplicate masks must merge first before their images can compare equal."""
    import pikepdf
    images = [o for o in pdf.objects
              if isinstance(o, pikepdf.Stream) and o.get('/Subtype') == '/Image']
    canon, saved = {}, 0
    for _ in range(4):
        seen, merged = {}, 0
        for o in images:
            if o.objgen in canon:
                continue
            k = _image_key(o, canon)
            first = seen.get(k)
            if first is None:
                seen[k] = o.objgen
            else:
                canon[o.objgen] = first
                saved += len(o.read_raw_bytes())
                merged += 1
        if not merged:
            break
    if not canon:
        return {'groups': 0, 'objects': 0, 'bytes': 0, 'merged': set()}
    by_gen = {o.objgen: o for o in images}
    target = {g: by_gen[c] for g, c in canon.items()}

    def fix(container):
        # Direct children only: an indirect child is a top-level object of its own, and
        # `pdf.objects` visits it separately.
        if isinstance(container, pikepdf.Array):
            for i, v in enumerate(container):
                if isinstance(v, pikepdf.Object) and v.is_indirect:
                    if v.objgen in target:
                        container[i] = target[v.objgen]
                elif isinstance(v, (pikepdf.Array, pikepdf.Dictionary)):
                    fix(v)
            return
        d = container.stream_dict if isinstance(container, pikepdf.Stream) else container
        for k in list(d.keys()):
            v = d[k]
            if isinstance(v, pikepdf.Object) and v.is_indirect:
                if v.objgen in target:
                    d[k] = target[v.objgen]
            elif isinstance(v, (pikepdf.Array, pikepdf.Dictionary)):
                fix(v)

    for o in pdf.objects:
        if isinstance(o, (pikepdf.Dictionary, pikepdf.Stream, pikepdf.Array)):
            fix(o)
    for pg in pdf.pages:     # page dicts are in pdf.objects too; this is belt and braces
        fix(pg.obj)
    # `merged` is for the caller, not the report: those objects stay in `pdf.objects` until
    # save drops them, and the JPEG pass must not spend an encode on each dead copy.
    return {'groups': len(set(canon.values())), 'objects': len(canon), 'bytes': saved,
            'merged': set(canon)}


def _image_components(o) -> int:
    """Samples per pixel for the colour spaces we will JPEG, else 0 (leave it alone)."""
    import pikepdf
    cs = o.get('/ColorSpace')
    if cs == '/DeviceRGB':
        return 3
    if cs == '/DeviceGray':
        return 1
    if (isinstance(cs, pikepdf.Array) and len(cs) == 2 and cs[0] == '/ICCBased'
            and isinstance(cs[1], pikepdf.Stream) and int(cs[1].get('/N', 0)) in (1, 3)):
        return int(cs[1]['/N'])
    return 0


def _recompress_images(pdf, quality: int, skip=frozenset(), dct_quality: int = 0) -> dict:
    """Re-encode losslessly-stored 8-bit gray/RGB image XObjects as baseline JPEG. LOSSY;
    on by default at q85 (the `full` level of --born-digital). `quality` 0 skips them.

    `dct_quality` > 0 (--reencode-jpeg, off by default) also re-encodes images already
    stored as a single /DCTDecode, at that quality, under the same exclusions and the same
    PSNR floor (against the decoded original JPEG), kept only when _IMG_DCT_MAX_RATIO of the
    old size or less. For a page scan the born-digital check correctly refuses to rasterise
    because it carries real visible text: measured on an 863-page scanned Honda service
    manual whose AI English translation is drawn as visible text in an optional-content
    layer over each JPEG page scan (2000-2400 px wide, ~860 KB a page, 710 MB): copied
    untouched as born-digital, while re-encoding six sample page images at q60 kept 30% of
    their bytes. Rasterising would flatten the switchable layer; re-encoding only the image
    keeps the layer, the text and every placement.

    Left alone, by construction:
      * anything used as an /SMask or /Mask -- alpha and stencils must stay exact;
      * images with a colour-key /Mask array (JPEG noise breaks exact-colour keying), a
        /Decode array, /ImageMask, or a bit depth other than 8;
      * colour spaces other than Device/ICC gray and RGB (indexed, CMYK, Lab, separations);
      * images already in an image codec or a filter chain;
      * images under _IMG_JPEG_MIN_PIXELS, or where the JPEG is not 10% smaller.
    Each JPEG is decoded again and must match the original at PSNR >= _IMG_JPEG_MIN_PSNR,
    or the original is kept. The image's dictionary keeps its size and colour space, so the
    page draws the same picture at the same place; only /Filter changes.

    Measured on the RDX body chapter at q85 (2,266 unique images after dedupe): 2,086
    re-encoded, 205.4 -> 58.2 MB; whole file 240.7 -> 67.0 MB in 46 s. PSNR over every
    candidate: p1 26.2, p5 31.1, median 40.5 dB. The 30 rejected by the floor (0.94 MB) were
    all small text-heavy line-art charts -- exactly where JPEG rings around lettering -- so
    the floor keeps those Flate. 89 more were not 10% smaller as JPEG, 60 were tiny. An
    independent pypdf comparison found all 1,941 pages' text, all 7,760 link annotations,
    all 100 bookmarks and every image placement identical to the source."""
    import io
    import pikepdf
    masks = set()
    for o in pdf.objects:
        if isinstance(o, pikepdf.Stream):
            for k in ('/SMask', '/Mask'):
                m = o.get(k)
                if isinstance(m, pikepdf.Stream):
                    masks.add(m.objgen)
    st = {'images': 0, 'jpeg': 0, 'before': 0, 'after': 0, 'kept': 0, 'min_psnr': None,
          'dct': 0}
    for o in pdf.objects:
        if (not isinstance(o, pikepdf.Stream) or o.get('/Subtype') != '/Image'
                or o.objgen in skip):
            continue
        st['images'] += 1
        if (o.objgen in masks or o.get('/ImageMask') or isinstance(o.get('/Mask'), pikepdf.Array)
                or o.get('/Decode') is not None or int(o.get('/BitsPerComponent', 0)) != 8):
            continue
        nc = _image_components(o)
        flt = str(o.get('/Filter'))
        dct = flt == '/DCTDecode'
        if not nc or not ((quality and flt in _IMG_REENCODE_FILTERS) or (dct_quality and dct)):
            continue
        w, h = int(o.get('/Width', 0)), int(o.get('/Height', 0))
        if w * h < _IMG_JPEG_MIN_PIXELS:
            continue
        raw = o.read_raw_bytes()
        old = len(raw)
        try:
            if dct:
                # PIL decodes the JPEG itself; anything that is not plainly the gray/RGB
                # picture the dictionary declares (CMYK/YCCK, another size) stays as it is.
                src = Image.open(io.BytesIO(raw))
                src.load()
                if src.size != (w, h) or src.mode != ('L' if nc == 1 else 'RGB'):
                    continue
                a = np.asarray(src, dtype=np.uint8).reshape(h, w, nc)
            else:
                data = o.read_bytes()
                if len(data) < w * h * nc:
                    continue
                a = np.frombuffer(data, np.uint8)[: w * h * nc].reshape(h, w, nc)
        except Exception:
            continue                      # undecodable: leave it exactly as it is
        im = Image.fromarray(a[..., 0] if nc == 1 else a, 'L' if nc == 1 else 'RGB')
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=dct_quality if dct else quality, optimize=True)
        new = buf.getvalue()
        if len(new) >= old * (_IMG_DCT_MAX_RATIO if dct else _IMG_JPEG_MAX_RATIO):
            st['kept'] += 1
            continue
        back = np.asarray(Image.open(io.BytesIO(new)), dtype=np.float32).reshape(h, w, nc)
        mse = float(np.mean((back - a.astype(np.float32)) ** 2))
        psnr = 99.0 if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)
        if psnr < _IMG_JPEG_MIN_PSNR:
            st['kept'] += 1
            continue
        o.write(new, filter=pikepdf.Name('/DCTDecode'))
        for k in ('/DecodeParms', '/DL'):
            if k in o.stream_dict:
                del o.stream_dict[k]
        st['jpeg'] += 1
        st['dct'] += dct
        st['before'] += old
        st['after'] += len(new)
        st['min_psnr'] = psnr if st['min_psnr'] is None else min(st['min_psnr'], psnr)
    if st['min_psnr'] is not None:
        st['min_psnr'] = round(st['min_psnr'], 1)
    return st


def lossless_signature(src_p: Path) -> dict:
    """What a lossless rewrite has to work with, WITHOUT rewriting anything: bytes sitting in
    unfiltered streams, and bytes of non-catalog XMP. Used by --dry-run so a preview can say
    which born-digital files are worth a pass, instead of guessing from file size."""
    import pikepdf
    # `images` = raw bytes of the images the JPEG pass could take: 8-bit gray/RGB
    # stored in a lossless filter. An upper bound -- masks and tiny images are still skipped.
    sig = {'unfiltered': 0, 'xmp': 0, 'streams': 0, 'images': 0}
    try:
        with pikepdf.open(str(src_p)) as p:
            keep = p.Root.get('/Metadata')
            keep_id = keep.objgen if keep is not None else None
            xmp_ids = set()
            for o in p.objects:
                if not isinstance(o, (pikepdf.Dictionary, pikepdf.Stream)):
                    continue
                m = o.get('/Metadata')
                if (isinstance(m, pikepdf.Stream) and m.objgen != keep_id):
                    xmp_ids.add(m.objgen)
            for o in p.objects:
                if not isinstance(o, pikepdf.Stream):
                    continue
                sig['streams'] += 1
                try:
                    raw = len(o.read_raw_bytes())
                except Exception:
                    continue
                if o.get('/Filter') is None:
                    sig['unfiltered'] += raw
                if o.objgen in xmp_ids:
                    sig['xmp'] += raw
                if (o.get('/Subtype') == '/Image' and int(o.get('/BitsPerComponent', 0)) == 8
                        and _image_components(o)
                        and str(o.get('/Filter')) in _IMG_REENCODE_FILTERS):
                    sig['images'] += raw
    except Exception as ex:
        sig['error'] = repr(ex)[:120]
    return sig


def lossless_rewrite(src_p: Path, out_p: Path, strip_xmp: bool = True,
                     zopfli: bool = False, workers: int = 1,
                     min_savings: float = LOSSLESS_MIN_SAVINGS,
                     progress=None, decrypt: bool = True, dedupe_images: bool = True,
                     jpeg_quality: int = RECOMPRESS_IMAGES_Q, reencode_jpeg: int = 0) -> dict:
    """Rewrite a born-digital PDF smaller without changing what any page draws.

    Returns {'ok': bool, 'new': bytes_or_0, 'note': str, 'skip': str, 'stats': {...}}.
    `ok` False is a normal, expected outcome — the caller then copies the original bytes.
    Nothing is written to `out_p` unless the rewrite both verified and beat `min_savings`.

    An ENCRYPTED source is handled, not refused: it is opened with one of _LOSSLESS_PASSWORDS
    and saved DECRYPTED, dropping the owner permission flags. Never called for one whose
    baseline cannot be captured.

    `jpeg_quality` > 0 is the one LOSSY step this lane can take (see _recompress_images):
    image pixels then change, so the guard compares image geometry instead of image bytes,
    and the note says plainly that images were re-encoded."""
    import pikepdf
    orig = src_p.stat().st_size
    stats = {}
    exact = not (jpeg_quality or reencode_jpeg)
    base = _lossless_fingerprint(src_p, exact)
    if base is None:
        # Distinguish "locked" from "corrupt": both fail the fingerprint, but only one of them
        # is fixable by knowing a password, and a report that calls them the same thing sends
        # you looking for damage that is not there. The extra open costs nothing on the normal
        # path — it only runs on a file that has already failed.
        skip = 'baseline unreadable'
        try:
            _open_pdf(src_p).close()
        except pikepdf.PasswordError:
            skip = 'encrypted: none of the known passwords fit'
        except Exception:
            pass
        return {'ok': False, 'new': 0, 'skip': skip, 'stats': stats, 'note': ''}
    tmp = out_p.with_suffix(out_p.suffix + '.lossless')
    try:
        with _open_pdf(src_p) as p:
            # No `encryption=` on the save below, so qpdf writes the output in the clear. The
            # flag is recorded for the note: this is the one thing the lane changes about a
            # file besides how its bytes are stored, and it must never happen silently.
            if p.is_encrypted:
                if not decrypt:
                    # The save below writes in the clear unconditionally, so this lane
                    # CANNOT run without decrypting. --no-decrypt has to mean the file is
                    # left alone, not "left alone unless a lane happens to unlock it", so
                    # skip the rewrite and let the byte-for-byte copy keep it as it is.
                    p.close()
                    return {'ok': False, 'new': 0, 'stats': stats, 'note': '',
                            'skip': 'encrypted and --no-decrypt given'}
                stats['decrypted'] = True
            if strip_xmp:
                stats['xmp'] = _strip_private_xmp(p)
            # Dedupe BEFORE the JPEG pass, so each shared illustration is encoded once.
            merged = set()
            if dedupe_images:
                # A partial run is still exact (each swap points at an identical object),
                # so a failure here costs the saving, not the file.
                try:
                    stats['dedupe'] = _dedupe_images(p)
                    merged = stats['dedupe'].pop('merged')
                except Exception as ex:
                    stats['dedupe_error'] = repr(ex)[:120]
            if jpeg_quality or reencode_jpeg:
                stats['jpeg'] = _recompress_images(p, jpeg_quality, merged, reencode_jpeg)
                stats['jpeg']['quality'] = jpeg_quality
                stats['jpeg']['dct_quality'] = reencode_jpeg
            if zopfli:
                stats['zopfli'] = _zopfli_streams(p, workers, progress)
            # compress_streams=True is REQUIRED even after zopfli, and its interaction with
            # recompress_flate is the whole subtlety of this save:
            #  * qpdf compresses only streams that are currently UNCOMPRESSED, so our zopfli
            #    bytes survive it untouched (measured: 175.5 MB before and after).
            #  * qpdf also generates /ObjStm and /XRef itself. With compress_streams=False
            #    those are written RAW — 45.2 MB instead of 7.5 MB, which silently ate
            #    37.7 MB of the 47.7 MB zopfli had just won.
            #  * recompress_flate=True re-Deflates streams that are ALREADY compressed. That
            #    is worth ~8.7% at level 9 when zopfli is off, and would UNDO zopfli's work
            #    when it is on — hence the flag tracks `not zopfli`.
            if not zopfli:
                try:
                    pikepdf.settings.set_flate_compression_level(9)
                except Exception:
                    pass
            out_p.parent.mkdir(parents=True, exist_ok=True)
            p.save(str(tmp), compress_streams=True, recompress_flate=not zopfli,
                   object_stream_mode=pikepdf.ObjectStreamMode.generate)
        new = tmp.stat().st_size
        stats['new'] = new
        # Order matters: a rewrite that did not pay off is discarded WITHOUT paying for the
        # verification read (a 500 MB file costs ~40 s to re-fingerprint).
        #
        # A DECRYPTED file is judged on a different bar, because bytes are not what it bought.
        # Measured on 26 encrypted manuals: median 3.6% smaller, and 11 of them under the 3%
        # default — on the size bar alone half the archive would stay encrypted for the sake
        # of a rounding error. So the bar becomes "not bigger than the source": the file still
        # has to verify, and it still has to not cost anything, but shedding the encryption
        # counts as the win on its own.
        bar = orig if stats.get('decrypted') else int(orig * (1 - min_savings))
        if new >= bar:
            tmp.unlink(missing_ok=True)
            pct = f'only {100 * (1 - new / orig):.1f}% smaller'
            return {'ok': False, 'new': 0, 'stats': stats, 'note': '',
                    'skip': f'{pct} and no smaller once decrypted' if stats.get('decrypted')
                            else pct}
        bad = _lossless_verify(base, tmp, exact)
        if bad:
            tmp.unlink(missing_ok=True)
            return {'ok': False, 'new': 0, 'stats': stats, 'note': '',
                    'skip': f'verification failed: {bad}'}
        os.replace(str(tmp), str(out_p))
        if not base.get('xmp_ok', True):
            stats['xmp_unparseable'] = True
        return {'ok': True, 'new': new, 'stats': stats, 'skip': '',
                'note': _lossless_note(orig, new, stats)}
    except Exception as ex:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return {'ok': False, 'new': 0, 'stats': stats, 'note': '',
                'skip': f'rewrite failed: {repr(ex)[:120]}'}


def _lossless_note(orig: int, new: int, stats: dict) -> str:
    """The per-file note: what the rewrite did, in the terms a reviewer would audit it in."""
    j = stats.get('jpeg')
    lossy = bool(j and j['jpeg'])
    bits = [f'{"rewrite" if lossy else "lossless rewrite"}: {mb(orig):.2f} -> {mb(new):.2f} MB '
            f'({100 * (1 - new / orig):.0f}% smaller)']
    if lossy:
        dct = j.get('dct', 0)
        how = ' and '.join(x for x in (
            f'{j["jpeg"] - dct} lossless as JPEG q{j["quality"]}' if j['jpeg'] - dct else '',
            f'{dct} JPEG again at q{j.get("dct_quality")}' if dct else '') if x)
        bits.append(f'LOSSY: {j["jpeg"]}/{j["images"]} images re-encoded ({how}) '
                    f'{mb(j["before"]):.1f} -> {mb(j["after"]):.1f} MB '
                    f'(min PSNR {j["min_psnr"]} dB); text and vectors untouched')
    d = stats.get('dedupe')
    if d and d['objects']:
        bits.append(f'{d["objects"]} duplicate images merged into {d["groups"]} '
                    f'({mb(d["bytes"]):.1f} MB)')
    if stats.get('decrypted'):
        bits.append('source was encrypted; output is DECRYPTED and its owner permission '
                    'flags are dropped (page content unchanged and still verified)')
    x = stats.get('xmp')
    if x and (x['typed'] or x['untyped']):
        bits.append(f'{x["typed"] + x["untyped"]} private XMP packets dropped '
                    f'({x["typed"]} typed/{x["untyped"]} untyped)')
    z = stats.get('zopfli')
    if z and z['streams']:
        bits.append(f'zopfli {z["shrunk"]}/{z["streams"]} streams '
                    f'{mb(z["before"]):.1f} -> {mb(z["after"]):.1f} MB')
    if stats.get('xmp_unparseable'):
        bits.append("the source's document XMP packet was not valid XMP (no xpacket marker) "
                    'and was replaced with an empty one')
    return ' (' + '; '.join(bits) + ')'


# ── Report vocabulary ─────────────────────────────────────────────────────────
# Fixed, machine-groupable values for the report's `reason` and `ocr` columns. The note
# says the same things in prose, but prose cannot be filtered or tallied without
# regex-guessing — and "what was actually done to this file, and why" is the question a
# reviewer asks of every row. Kept as constants so a value can never be spelled two ways.

# WHY the file ended up compressed or kept (pairs with the `action` column).
REASON_BORN = 'born digital'          # vector/text PDF — never rasterised; nothing to gain, copied
REASON_LOSSLESS = 'lossless rewrite'  # born-digital, stored smaller; no image re-encoded either
REASON_IMAGES = 'images recompressed' # born-digital, stored smaller AND images JPEG'd (lossy)
REASON_SMALL = 'small size'           # under the compression floor — not worth the work
REASON_ALREADY = 'already compressed' # re-encoding it would not (or did not) pay off
REASON_COMPRESSIBLE = 'compressible'  # it did beat the min-savings bar, so we shipped it
REASON_ERROR = 'error'                # the file failed; see the `error` column

# What happened to the SEARCHABLE TEXT LAYER.
OCR_NONE = 'not requested'   # --no-ocr
OCR_KEPT = 'kept existing'   # already searchable on every page -> ocrmypdf not run
OCR_NEW = 'new ocr'          # no text layer at all -> a fresh one was created
OCR_REDO = 're-ocr'          # a partial/stale layer was replaced with a fresh one
OCR_FAILED = 'failed'        # ocrmypdf ran and produced no usable layer
OCR_NA = ''                  # never reached (born-digital copy, or the file failed)

# The two states in which a text layer was actually (re)written.
_OCR_ADDED = (OCR_NEW, OCR_REDO)
# ...and the states in which a language was actually resolved and used.
_OCR_RAN = (OCR_NEW, OCR_REDO, OCR_FAILED)


def _ocr_layer_added(ocr_state: str) -> bool:
    """Did this file get a (re)written text layer? Drives `already_ocred`, which decides
    whether an in-place file must be written out at all."""
    return ocr_state in _OCR_ADDED


def _lang_for(ocr_state: str, language: str) -> str:
    """The language to REPORT. Only meaningful once OCR has actually run: until then the
    value is still the unresolved request ('auto'), and printing that as a detected
    language is worse than printing nothing."""
    return language if ocr_state in _OCR_RAN else ''


def _ocr_and_place(base: Path, dest_p: Path, src_p: Path, orig: int, work: Path,
                   ocr: bool, language: str, pages: int, kept: bool, note: str,
                   timeout: int = 0, in_place: bool = False, colour_pages=None,
                   already_ocred: bool = False, was_repaired: bool = False,
                   was_dewatermarked: bool = False,
                   ocr_state: str = OCR_NA) -> dict:
    """Add an OCR text layer to `base` (only if it has none), then atomically place
    it at dest. Shared by the compress path and the keep-original path. `timeout` (secs,
    0=off) bounds the OCR step. The OUTPUT is always re-opened and its page count
    checked BEFORE placing it. With `in_place` (dest_p == src_p): if the result is
    identical to the source (kept original + no OCR added) the file is left untouched;
    and a failed verify keeps the original rather than overwriting it with a bad file.

    `ocr_state` is what the CALLER already did about the text layer (both callers OCR the
    source themselves, before compressing). It is carried into every returned row — and
    overridden if this function ends up running OCR itself — so that the reported OCR
    outcome is set on exactly one path and cannot disagree with the note."""
    final = base
    ocr_added = False
    if ocr:
        if has_text(base):
            note += ' (had text, OCR skipped)'
            ocr_state = OCR_KEPT
        else:
            had_text = has_any_text(base)
            language, lnote = _resolve_language(base, work, language, timeout)
            # filter to installed packs so a missing pack degrades to eng/available
            # rather than erroring OCR out and leaving the file with no text at all.
            language = _available_ocr_lang(language)
            note += lnote or f' (lang:{language})'
            eargs, enote = _engine_args(language)
            note += enote
            ocr_pdf = work / 'ocr.pdf'
            # NO timeout on OCR: ocrmypdf emits no usable progress signal (measured: it is
            # silent for ~90% of a run), so any wall-clock bound would just kill healthy
            # work on big files — which is exactly how a 6,855-page manual "failed" while
            # OCR'ing correctly. A crash is retried; slowness is simply waited out.
            with _gpu_turn(), _threads(_ocr_jobs_budget(base, pages)) as ocr_jobs:
                r, tries = _run_retry(lambda: subprocess.run(
                    OCRMYPDF + eargs + ['--language', language, '--optimize', '0',
                                        '--output-type', 'pdf', '--skip-text', '--quiet',
                                        '--jobs', str(ocr_jobs),
                                        str(base), str(ocr_pdf)],
                    capture_output=True, text=True))
            # Only worth saying when it is not the saturated-pool default: with it, the report
            # alone proves a big file actually got the threads. This path used to record
            # nothing, so its budget was invisible.
            if ocr_jobs > 1:
                note += f' (jobs {ocr_jobs})'
            if r is not None and r.returncode == 0 and ocr_pdf.exists() and ocr_pdf.stat().st_size > 0:
                final = ocr_pdf
                ocr_added = True
                ocr_state = OCR_REDO if had_text else OCR_NEW
                if tries > 1:
                    note += f' (OCR retried x{tries - 1})'
            else:
                why = ('(ocrmypdf did not run: crashed or stalled past the timeout)'
                       if r is None else f'({_exit_meaning(r.returncode)})')
                return {'src': src_p.name, 'orig': orig, 'new': 0, 'pages': pages,
                        'note': note, 'kept': True, 'err': _ocr_failed_err(why)}
    # in-place: nothing changed (kept original, no OCR added) -> leave the file untouched.
    # `already_ocred` matters: OCR now runs on the SOURCE before this point, so `base` can
    # already carry a fresh text layer even though this function did not add one. Without
    # it that layer was silently thrown away and the file shipped unsearchable (measured:
    # 13 of 64 files in a sample run OCR'd and then left untouched).
    # `was_repaired` likewise: a corrupt source that we could repair must be WRITTEN even
    # when compression was not worthwhile — leaving the broken original in place discards
    # a readable version of a file that currently opens nowhere.
    # `was_dewatermarked` is the same trap once more: `base` descends from a source whose
    # stamp was already deleted, so "nothing changed" is false and leaving the original in
    # place would throw the removal away on exactly the files that needed no compression.
    rep = {'ocr_state': ocr_state, 'lang': _lang_for(ocr_state, language)}
    if (in_place and kept and not ocr_added and not already_ocred and not was_repaired
            and not was_dewatermarked):
        return {'src': src_p.name, 'orig': orig, 'new': orig, 'pages': pages,
                'note': note + ' (unchanged; left in place)', 'kept': True, 'err': None,
                **rep}
    # SELF-AUDIT the result against the source BEFORE anything is overwritten. Damage and
    # success look identical on file size, so this compares content: page count, colour
    # pages not binarised, searchable text surviving, links/bookmarks not shrinking.
    fatal, warn = _audit_output(final, pages, src_p=src_p, colour_pages=colour_pages)
    if fatal:               # never ship a degraded file — keep the original, report why
        return {'src': src_p.name, 'orig': orig, 'new': orig, 'pages': pages,
                'note': note, 'kept': True, **rep,
                'err': f'self-check failed: {fatal} — original kept'}
    note += warn
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dest_p.with_suffix(dest_p.suffix + '.part')
    try:
        shutil.copyfile(str(final), str(tmp_out))
        os.replace(str(tmp_out), str(dest_p))
    except Exception:
        tmp_out.unlink(missing_ok=True)   # don't leave a stray .part on a failed swap
        raise
    return {'src': src_p.name, 'orig': orig, 'new': dest_p.stat().st_size,
            'pages': pages, 'note': note, 'kept': kept, 'err': None, **rep}


def _reader_page(pdf: Path, page_no: int):
    """One page object (1-based), or None — for metadata-only checks."""
    try:
        return PdfReader(str(pdf)).pages[page_no - 1]
    except Exception:
        return None


def sample_projection(src_p: Path, work: Path, dpi: int, despeckle: bool,
                      min_size: int, photo_thresh: float, photo_dpi: int, jpeg_quality: int,
                      sauvola_k: float = 0.30,
                      photo_descreen: float = 0.6, k: int = 10,
                      boiler=frozenset()) -> float:
    """Estimate the whole-file compressed/original ratio by running the per-page
    pipeline on k evenly-spaced SAMPLE pages only (cheap 'will this compress?'
    pre-check). Returns projected ratio; ~0 if unreadable (-> just try compressing).
    Validated: good compressors project <=~0.7, non-benefiters >=~0.9."""
    try:
        n = len(PdfReader(str(src_p)).pages)
    except Exception:
        return 0.0
    orig = src_p.stat().st_size
    if n == 0 or orig == 0:
        return 1.0
    sub = work / 'sample'
    sub.mkdir(exist_ok=True)
    kk = min(k, n)
    idxs = sorted(set(round(i * (n - 1) / max(1, kk - 1)) + 1 for i in range(kk)))
    comp = got = 0
    for p in idxs:
        png = sub / f'p{p}.png'
        # colour, at the page's own resolution — the same render the real run uses, so the
        # projection is measured on the same input and cannot disagree about colour
        pd = _page_render_dpi(_reader_page(src_p, p), dpi)
        subprocess.run([GS, '-sDEVICE=png16m', f'-r{pd}', f'-dFirstPage={p}', f'-dLastPage={p}',
                        '-dNOPAUSE', '-dBATCH', '-dQUIET', _GS_INTERPOLATE,
                        '-sOutputFile=' + str(png), win_long(src_p)],
                       capture_output=True)
        if not png.exists():
            continue
        got += 1
        # `boiler` for the same reason the real run gets it: a stamp long enough to read as
        # visible text makes every page PT_VECTOR here, so the projection charges each page
        # its ORIGINAL size, lands near 100%, and skips a file that would have compressed.
        pc = classify_page(png, p, src_p, sub, dpi, True, photo_thresh, photo_dpi,
                           boiler=boiler)
        if pc.type in _PT_BITONAL:
            binarize_png(png, min_size, despeckle, pd, sauvola_k)
            r = subprocess.run([JBIG, '-p', '-a', '-D', str(pd), png.name], cwd=sub, capture_output=True)
            comp += len(r.stdout)
        elif pc.type in _PT_PASSTHROUGH:
            # colour line art / vector page is passed through losslessly -> charge ~its
            # original page size, so the precheck doesn't expect JBIG2-tiny output.
            clseg = sub / f'cl{p}.pdf'
            _color_line_seg(src_p, p, clseg)
            comp += clseg.stat().st_size if clseg.exists() else 0
        else:
            d = photo_dpi or dpi
            photo_seg_pdf(pc, sub / f'seg{p}.pdf', sub, p, d, jpeg_quality, photo_descreen,
                          src_dpi=pd)
            # photo_seg_pdf writes photo{p}.jpg then a tiny PDF wrapper; size ~ the JPEG
            comp += (sub / f'photo{p}.jpg').stat().st_size
    shutil.rmtree(sub, ignore_errors=True)
    return ((comp / got) * n / orig) if got else 0.0


# ── One file (runs in a worker process) ──────────────────────────────────────

# If a cheap sample projects the compressed size at >= this fraction of the original,
# full compression is skipped and the original is kept (just OCR'd) — not worth the work.
PRECHECK_SKIP_RATIO = 0.75

# The pre-check only pays off on BIG files, where sampling ~10 pages can save compressing
# hundreds. Below this page count it is a net loss: the sample covers much of the document,
# so when the file does compress the work is simply done twice (measured: 2.1x on a 4-page
# scan, 2.2x on 8 pages, 2.0x on a single line-art page, for byte-identical output). Small
# files are compressed directly and judged on the REAL result by the min-savings guard,
# which is more accurate than an extrapolation anyway.
PRECHECK_MIN_PAGES = 100

# Files below this are not compressed at all — only checked for OCR (see the floor check
# in `_compress_one`). Compression here is opportunistic and lossy: on a small file the
# absolute win is a few hundred KB, against a full render + binarize + encode of every
# page and a generation of image loss. The OCR half is NOT skipped, because a small scan
# with no text layer is just as unsearchable as a big one — and that is the half that
# cannot be redone later without the original.
# `--min-compress-mb` overrides it; the module constant is the default so it can be
# lowered for tests that need the compression path itself exercised on small fixtures.
MIN_COMPRESS_MB = 5.0


def _ship_original(images_from: Path, work: Path, ocr: bool, language: str,
                   src_pages: int, timeout: int = 0) -> tuple:
    """Prepare the ORIGINAL images for shipping: repair if unreadable, add a text layer if
    the file has none. Returns (base, language, note, ocr_state, err).

    Two situations end here and they must behave identically — a big file the pre-check
    predicted would not compress, and any file whose compressed result failed the
    min-savings bar. They used to be written out twice, and every bug in this area had to
    be fixed twice: the discarded OCR layer, --force-ocr rasterising the very images we
    were preserving, and the repaired copy being thrown away. One implementation now.

    OCR here must PRESERVE the images (--redo-ocr / --skip-text, never --force-ocr):
    unlike the compress path, these images are the output."""
    base = work / 'orig.pdf'
    shutil.copyfile(str(images_from), str(base))
    note = ''
    # never pass a BROKEN file through: this path copies bytes, so a corrupt PDF would be
    # faithfully reproduced as a file that opens nowhere.
    if not _renders_ok(base, timeout):
        rstats = {}
        fixed = _repair_pdf(base, work, src_pages, timeout, rstats)
        if fixed and _renders_ok(fixed, timeout):
            base, note = fixed, note + _repair_note(rstats)
        else:
            return None, language, note, OCR_NA, ('unreadable PDF: renders no pages and '
                                                  'repair failed — original kept')
    if not ocr:
        return base, language, note, OCR_NONE, None
    if has_text(base):
        return base, language, note + ' (had text, OCR skipped)', OCR_KEPT, None
    # A file with vector pages is OCR'd with --skip-text (see `_ocr_source`), which skips
    # every page that carries ANY text. If no page lacks text, that run adds nothing -- yet
    # it re-saved the file, which shipped as a rewrite reported 're-ocr', and did so again
    # on every later pass. Measured: an 18-page relay-location diagram set whose pages carry
    # only a heading and page number (4-77 chars each) came back with new bytes and not one
    # character more. `has_text` cannot see this case: it asks for 40 chars on 80% of pages.
    has_vector = _has_vector_pages(base)
    if has_vector and _every_page_has_text(base):
        return (base, language, note + ' (every page has text; --skip-text OCR would add nothing)',
                OCR_KEPT, None)
    # A partly-searchable file still lands here (has_text wants text on nearly every
    # page), and --redo-ocr then REPLACES that stale layer instead of creating the first
    # one. The report has to say which of the two happened.
    had_text = has_any_text(base)
    ocred, language, onote = _ocr_source(base, work, language,
                                         has_vector=has_vector,
                                         timeout=timeout, preserve_images=True,
                                         pages=src_pages)
    note += onote
    if not ocred:
        return None, language, note, OCR_FAILED, _ocr_failed_err(onote)
    return ocred, language, note, (OCR_REDO if had_text else OCR_NEW), None


def _fix_links_stage(src_p: Path, out_p: Path, res: dict) -> None:
    """Rewrite the OUTPUT's browser-dead cross-file links, and record what happened.

    Runs LAST, on the file that was actually shipped, which is why it is here and not in one
    of `_compress_one`'s lanes: there are eight ways out of that function and the files that
    carry these links overwhelmingly take the born-digital ones — copied untouched or
    losslessly rewritten, never near the raster pipeline. Wiring this into the compress path
    alone would have made it a no-op on almost every file that needs it.

    Targets resolve against the SOURCE folder (`src_p.parent`), not the output's: the tree
    is mirrored, so the relative URL is the same either way, but only the source folder is
    guaranteed to hold the siblings at the moment we look.

    A failure here is NOT a file failure. The output is already audited, placed and correct;
    it simply still has the links it arrived with, which work in every desktop reader. So it
    is reported on the row and the run carries on — never converted into a FAILED file, which
    would throw away a good compression and OCR over a link rewrite."""
    if not out_p.exists():
        return
    stats, err = pdflinks.fix_links_file(out_p, folder=src_p.parent)
    if err:
        res['note'] = (res.get('note') or '') + f' (link fix skipped: {err})'
        return
    res['links'] = stats
    if not stats.converted:
        # nothing was written; only say something when there was something to say
        res['note'] = (res.get('note') or '') + pdflinks.note_for(stats)
        return
    note = (res.get('note') or '')
    # the in-place no-op row can no longer claim the file is untouched — it just changed
    note = note.replace(' (unchanged; left in place)', ' (links fixed in place)')
    res['note'] = note + pdflinks.note_for(stats)
    try:
        res['new'] = out_p.stat().st_size
    except OSError:
        pass


def _clear_metadata_stage(out_p: Path, res: dict) -> None:
    """Clear the OUTPUT's metadata (`--clear-metadata`). After the audits, which compare the
    document information with the source's and would rightly call its absence a loss, and after
    the link stage, whose save could write some back. Like that stage, a failure is reported on
    the row and is not a file failure: the output stands, with the metadata it had."""
    if not out_p.exists():
        return
    st, err = pdfmeta.clear_file(out_p)
    note = res.get('note') or ''
    if err:
        res['note'] = note + f' (metadata NOT cleared: {err})'
        return
    if any(st.values()):
        note = note.replace(' (unchanged; left in place)', ' (left in place)')
        res['note'] = note + pdfmeta.note_for(st)
        try:
            res['new'] = out_p.stat().st_size
        except OSError:
            pass


def compress_one(src: str, dest: str, *a, verbose: bool = False,
                 fix_links: bool = True, clear_metadata: bool = False, **kw) -> dict:
    """Run `_compress_one` with library logging captured and attached to THIS file's result,
    then rewrite the output's cross-file links for browsers (`fix_links`, default on).

    A thin wrapper rather than in-body plumbing because the work has many return paths and
    every one of them must carry the warnings. Without this the warnings reach stderr
    unprefixed from six concurrent processes and cannot afterwards be tied to a file."""
    with _lib_logs(Path(src).name, verbose) as warns:
        res = _compress_one(src, dest, *a, **kw)
        if fix_links and isinstance(res, dict) and not res.get('err'):
            _fix_links_stage(Path(src), Path(dest), res)
        if clear_metadata and isinstance(res, dict) and not res.get('err'):
            _clear_metadata_stage(Path(dest), res)
    if isinstance(res, dict) and warns:
        res['warns'] = warns
    return res


def _compress_one(src: str, dest: str, dpi: int,
                  despeckle: bool = True, min_size: int = 10,
                  ocr: bool = True, language: str = 'auto',
                  photo_thresh: float = 0.02,
                  photo_dpi: int = 150, jpeg_quality: int = 60,
                  min_savings: float = 0.25,
                  sauvola_k: float = 0.30, photo_descreen: float = 0.6,
                  timeout: int = 0, in_place: bool = False,
                  min_compress_mb: float = None,
                  lossless: bool = True, lossless_strip_xmp: bool = True,
                  lossless_zopfli: bool = False,
                  lossless_min_savings: float = LOSSLESS_MIN_SAVINGS,
                  lossless_min_mb: float = None,
                  dedupe_images: bool = True, recompress_images: int = RECOMPRESS_IMAGES_Q,
                  reencode_jpeg: int = 0,
                  decrypt: bool = True, dewatermark: bool = True,
                  fix_spaces: bool = True, merge_fonts: bool = True,
                  replace_text: bool = False, fix_orientation: bool = True) -> dict:
    """Render -> classify each page into a PageType -> per-type strategy -> merge -> OCR.

    PAGE-TYPE ROUTER: classify_page() sorts each page into LINE/BLANK (bitonal),
    PHOTO_GRAY or PHOTO_COLOR; consecutive bitonal pages are grouped into tiny generic
    JBIG2 (self-contained, so it renders in Chrome/Edge), photo pages become one JPEG
    each, all merged back in order. Binarization is background-flatten + Sauvola
    adaptive threshold, so faint strokes/leaders on low-contrast yellowed scans survive
    and gray washes resolve cleanly instead of speckling. Grayscale photo/mixed pages
    always get their paper whitened and dark scan edges trimmed (skipped automatically
    on a full-bleed photo with little visible paper). Colour detection is
    cast-robust, so a sepia B&W page is kept as (whitened) grayscale rather than a
    yellow colour JPEG. Add a page kind by extending classify_page() + the router
    branch (see the PageType constants).
    -D <dpi> embeds resolution so pages are sized correctly. With ocr=True,
    ocrmypdf adds an invisible text layer at the end (--optimize 0, images intact).
    """
    src_p, dest_p = Path(src), Path(dest)
    orig = src_p.stat().st_size
    work = Path(tempfile.mkdtemp(prefix='jb_'))
    decrypted = False
    try:
        # DECRYPT FIRST, before anything else looks at the file. `dest_p` is a separate
        # path (it equals the ORIGINAL src for --in-place), so rebinding src_p to the
        # decrypted copy changes only what we READ, never where we write.
        #
        # Doing it HERE rather than per-lane is the whole point, and the reason is measured,
        # not assumed. Every lane that re-saves through qpdf or ocrmypdf already drops the
        # encryption as a side effect, so those files were fine. The BYTE-COPY paths are not:
        # a born-digital PDF copied untouched, a lossless rewrite that did not beat its
        # floor, and an in-place file left as-is all ship the source bytes verbatim —
        # measured on an encrypted born-digital fixture, the output came out still encrypted
        # with text extraction and accessibility still withheld. A restricted file in a
        # searchable archive defeats the point of the archive, and which lane a file happens
        # to take is no reason for it to stay locked.
        # A page tree qpdf refuses is flattened before ANY pass opens the file (`_flattentree_source`).
        # Like the passes below it only rebinds what we read, and the flat copy forces the write.
        src_p, ft_res, fterr = _flattentree_source(src_p, work)
        if fterr:
            return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': fterr + ' — original kept'}
        if decrypt:
            src_p, decrypted, derr = _decrypt_source(src_p, work)
            if derr:
                return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': derr}
        # Dropping the permission flags is the one semantic change this tool makes to a
        # file beyond its images, so it is stated on every path that ships one. A run must
        # never silently hand back a file whose restrictions it removed.
        dnote = ' (decrypted: owner permission flags dropped)' if decrypted else ''
        if ft_res:
            dnote += (f" (page tree flattened: {ft_res['nodes']} nested /Pages nodes, "
                      f"depth {ft_res['depth']})")
        # THEN de-watermark, for the reasons in `_dewatermark_source` — chiefly that the
        # raster lane is about to turn these pages into images, after which the stamp is
        # pixels. Like the decrypt above it only rebinds what we READ.
        wm_res = None
        if dewatermark:
            src_p, wm_res, werr = _dewatermark_source(src_p, work)
            if werr and wm_res is None:
                dnote += f' (watermark scan skipped: {werr})'
        # `dewatermarked` means "the source we hold is not the bytes on disk", and it is what
        # forces an in-place write on the lanes that otherwise leave the file alone. A
        # decrypted source is exactly that, so it counts from the start. Without it, every
        # in-place file that took a "left untouched" lane went back encrypted while its row
        # said "decrypted" (measured: 929 of 3,888 GSIC PDFs in one manual, 2026-11-17).
        dewatermarked = decrypted or bool(ft_res) or bool(wm_res and wm_res.get('pages'))
        dnote += pdfwatermark.note_for(wm_res)
        # THEN the box spaces, for the reasons in `_fixspaces_source`. Same contract: it only
        # rebinds what we READ, and a rewrite it made forces the write below exactly as a
        # removed stamp does -- so `dewatermarked` from here on means "the source we hold is
        # not the bytes on disk", whichever of the two made it so.
        sp_res = None
        if fix_spaces:
            src_p, sp_res, serr = _fixspaces_source(src_p, work)
            if serr and sp_res is None:
                dnote += f' (space-fix scan skipped: {serr})'
        dnote += pdfspaces.note_for(sp_res)
        dewatermarked = dewatermarked or bool(sp_res and sp_res.get('found') and not sp_res.get('err'))
        # THEN merge per-page font subsets, for the reasons in `_mergefonts_source`, under the
        # same contract: only what we READ is rebound, and a rewrite forces the write.
        ff_res = None
        if merge_fonts:
            src_p, ff_res, ferr = _mergefonts_source(src_p, work)
            if ferr and ff_res is None:
                dnote += f' (font-merge scan skipped: {ferr})'
        dnote += pdffonts.note_for(ff_res)
        dewatermarked = dewatermarked or bool(ff_res and ff_res.get('fonts') and not ff_res.get('err'))
        # THEN turn scan pages whose /Rotate shows them sideways (see pdforient.py). Before any
        # OCR or render, because both read a page as a viewer shows it: a sideways page is OCR'd
        # to nothing and the audit then refuses the whole file. Same contract as the passes
        # above: only what we READ is rebound, and a rewrite forces the write.
        if fix_orientation and ocr:
            src_p, or_res, oerr = _orient_source(src_p, work)
            if oerr and or_res is None:
                dnote += f' (orientation scan skipped: {oerr})'
            dnote += pdforient.note_for(or_res)
            dewatermarked = dewatermarked or bool(or_res and or_res.get('pages'))
        # THEN, with --replace-text, drop the source's own invisible text layer, so every
        # path below sees an image-only scan and OCRs every page (see `_strip_text_layer`).
        # Unlike the passes above, a failure here IS a file failure: the run was asked for a
        # new layer, and shipping the old one instead would hand back what it was told to
        # replace while reporting success.
        if replace_text and ocr:
            src_p, rt_res, rterr = _replacetext_source(src_p, work)
            if rterr:
                return {'src': src_p.name, 'orig': orig, 'new': 0,
                        'err': f'--replace-text: {rterr} — original kept'}
            dnote += _replacetext_note(rt_res)
            dewatermarked = dewatermarked or bool(rt_res['pages'])
        # How many pages the SOURCE has. Everything downstream is verified against this,
        # never against the rendered count: on a corrupt PDF, rendering (or the repair
        # fallback) can silently yield fewer pages, and verifying the output against that
        # same reduced count happily passes — which is how a 21-page manual was replaced
        # by a 1-page file. 0 = unknown (unreadable source); then we can't cross-check.
        src_pages = _page_count(src_p)
        floor = int((MIN_COMPRESS_MB if min_compress_mb is None else min_compress_mb) * 1048576)
        # SAFETY: never rasterise a born-digital (vector/text) PDF. If the file does
        # not look like a scan, copy it through to dest byte-for-byte, untouched
        # (no render, no binarize, no OCR) — this tool is for scanned/image PDFs only.
        # Always on: a real archive is either scans or born-digital, and the default
        # scan-fraction cleanly separates the two (see looks_born_digital), so this is
        # not something a run should ever need to disable.
        born, bsig = looks_born_digital(src_p)
        if born:
            # Born-digital does not mean readable. This path copies BYTES, so a corrupt
            # source would be reproduced as a file that opens nowhere — the same trap the
            # OCR-only and kept-original paths were fixed for, which this one was missed by.
            # Repair it instead of propagating it; if it cannot be repaired, fail the file
            # loudly rather than shipping a copy that renders nothing.
            copy_from, rnote = src_p, ''
            if not _renders_ok(src_p, timeout):
                rstats = {}
                fixed = _repair_pdf(src_p, work, src_pages, timeout, rstats)
                if not (fixed and _renders_ok(fixed, timeout)):
                    return {'src': src_p.name, 'orig': orig, 'new': 0,
                            'err': 'unreadable born-digital PDF: renders no pages and repair '
                                   'failed — original kept'}
                if in_place:
                    # Rewriting a user's original in place is out of scope for this path;
                    # report it so the corruption is visible instead of silently left.
                    return {'src': src_p.name, 'orig': orig, 'new': 0,
                            'err': 'born-digital PDF is corrupt (repairable): re-run with '
                                   '--dest to write the repaired copy'}
                copy_from, rnote = fixed, _repair_note(rstats)
            lnote, lstats, lskip = '', {}, ''
            # LOSSLESS REWRITE: the only compression a born-digital file may ever get. It
            # changes how bytes are STORED, never what a page draws — no render, no image
            # re-encode, no operator touched — and it must both verify against the source and
            # beat the savings bar or its output is thrown away. Anything short of that falls
            # through to the byte-for-byte copy below, which is what this path did
            # unconditionally before.
            #
            # This runs under --in-place TOO. That is deliberate and it is the one place this
            # path can overwrite an original, so the ordering matters: the source is
            # fingerprinted, a temp file is written NEXT TO IT (same volume, so the promotion
            # is an atomic os.replace), the temp is verified against that fingerprint, and only
            # then does it take the original's name. A failure at any step leaves the original
            # untouched and byte-identical, because nothing has been written over it yet.
            # `--born-digital copy` opts out; a corrupt-but-repairable source still refuses in place
            # (above), because THAT rewrite would change page content rather than storage.
            if not in_place:
                dest_p.parent.mkdir(parents=True, exist_ok=True)
            # SIZE FLOOR, defaulting to the raster path's --min-compress-mb. A rewrite saves a
            # percentage, so on a small file the absolute win is tens of KB — not worth
            # rewriting every one of an archive's born-digital files, and under --in-place not
            # worth the churn of replacing them.
            #
            # --born-digital-min-mb overrides it, and the two floors have to be separable because
            # they price different risks. The raster floor prices a LOSSY re-encode of every
            # page; this one prices churn on a file that is merely small. Measured on 200
            # sampled sub-5 MB manuals (mean 51 KB): -17% in 24 s across 6 workers, which
            # scales to ~3.3 GB over the 282,676 such files in this archive — worth having as
            # an option, but only reachable before by lowering --min-compress-mb, which would
            # ALSO have let the raster path re-image any small file that read as a scan.
            lfloor = floor if lossless_min_mb is None else int(lossless_min_mb * 1048576)
            if lossless and orig < lfloor:
                lossless = False
                # Trailing zeros trimmed rather than a fixed precision: '.0f' printed a 0.1 MB
                # floor as "under the 0 MB lossless floor", which reads as a bug in the gate
                # instead of a rounded label. Integer floors still render as "5 MB".
                fl = f'{mb(lfloor):.2f}'.rstrip('0').rstrip('.') or '0'
                lskip = f'{mb(orig):.2f} MB is under the {fl} MB lossless floor'
            if lossless:
                lres = lossless_rewrite(
                    copy_from, dest_p, strip_xmp=lossless_strip_xmp,
                    zopfli=lossless_zopfli,
                    workers=_ocr_jobs_budget(copy_from, src_pages) if lossless_zopfli else 1,
                    min_savings=lossless_min_savings, decrypt=decrypt,
                    dedupe_images=dedupe_images, jpeg_quality=recompress_images,
                    reencode_jpeg=reencode_jpeg)
                lnote, lstats, lskip = lres['note'], lres['stats'], lres['skip']
                lossy = bool((lstats.get('jpeg') or {}).get('jpeg'))
                if lres['ok']:
                    return {'src': src_p.name, 'orig': orig, 'new': lres['new'],
                            'pages': bsig.get('sampled'), 'kept': False, 'err': None,
                            # A lossless rewrite IS a compression — it just did not go
                            # near the raster pipeline. `reason` is what says which.
                            'action': 'compressed', 'signals': bsig,
                            'reason': REASON_IMAGES if lossy else REASON_LOSSLESS, 'lang': '',
                            'ocr_state': OCR_KEPT if bsig.get('text_pages') else OCR_NA,
                            'note': (f' (born-digital: rewritten'
                                     f'{", images re-encoded as JPEG" if lossy else " losslessly"}'
                                     f'{" in place" if in_place else ""}; '
                                     f'scan_frac={bsig.get("scan_frac")})'
                                     + rnote + lnote + dnote),
                            'lossless': lstats}
            # `dewatermarked` forces the write: the bytes on disk still carry a stamp
            # that this run removed from the copy we are holding, so "the original stays
            # exactly as-is" would silently discard the removal.
            if not in_place or dewatermarked:
                tmp_out = dest_p.with_suffix(dest_p.suffix + '.part')
                try:
                    shutil.copyfile(str(copy_from), str(tmp_out))
                    os.replace(str(tmp_out), str(dest_p))
                except Exception:
                    tmp_out.unlink(missing_ok=True)
                    raise
            where = ('rewritten in place' if dewatermarked else 'left untouched') \
                if in_place else ('repaired and copied' if rnote else 'copied untouched')
            # WHY a rewrite was not kept belongs in the row: without it, a reviewer cannot
            # tell "this file had nothing to gain" from "the guard rejected the output".
            if lskip:
                lnote = f' (lossless rewrite not kept: {lskip})'
            return {'src': src_p.name, 'orig': orig,
                    'new': (orig if (in_place and not dewatermarked)
                            else dest_p.stat().st_size),
                    'pages': bsig.get('sampled'), 'kept': True, 'err': None,
                    'action': 'born_digital', 'signals': bsig,
                    'reason': REASON_BORN, 'lang': '',
                    # Copied byte-for-byte, so whatever text layer it has is preserved
                    # exactly — and one it never had is not created (this path runs no OCR).
                    'ocr_state': OCR_KEPT if bsig.get('text_pages') else OCR_NA,
                    'note': f' (born-digital: {where}; scan_frac={bsig.get("scan_frac")})'
                            + rnote + lnote + dnote}
        # A stamp is worth saying out loud on the rows it changes: without this, a file whose
        # `ocr` column flipped from 'kept existing' to 'new ocr' gives a reviewer no reason
        # why. `signals` is attached ONLY when there is a stamp, so every other row in a
        # normal archive keeps the empty `scan signals` cell it has today.
        bnote, bsignals = '', {}
        if bsig.get('boiler'):
            nchars = sum(len(x) for x in bsig['boiler'])
            bnote = (f' ({nchars} chars of boilerplate repeated on every page discounted '
                     f'— a stamp, not a text layer)')
            bsignals = {'signals': bsig}
        note0 = ''
        skip_reason = ''
        # SIZE FLOOR: a small file is not worth re-imaging (see MIN_COMPRESS_MB). It still
        # goes down the same ship-the-original path, which repairs it if broken and OCRs it
        # if it has no text layer — so "too small to compress" never means "left
        # unsearchable". Checked before the sample pre-check, which would otherwise pay to
        # predict a compression we are not going to do.
        if orig < floor:
            skip_reason = REASON_SMALL
            note0 = (f' (compression skipped: {mb(orig):.2f} MB is under the '
                     f'{mb(floor):.0f} MB floor — OCR only)')
        # Cheap pre-check: sample-compress a few pages; if it won't beat the original,
        # skip full compression and just OCR the original (avoids wasted work + growth).
        # Only for big files (see PRECHECK_MIN_PAGES): on a small one it just compresses
        # the document twice.
        elif src_pages >= PRECHECK_MIN_PAGES:
            proj = sample_projection(src_p, work, dpi, despeckle, min_size,
                                     photo_thresh, photo_dpi, jpeg_quality,
                                     sauvola_k, photo_descreen,
                                     boiler=frozenset(bsig.get('boiler') or ()))
            if proj >= PRECHECK_SKIP_RATIO:
                skip_reason = REASON_ALREADY
                note0 = f' (compression skipped: sample projected {proj*100:.0f}% of original)'
        if skip_reason:
            base, language, snote, ocr_state, err = _ship_original(
                src_p, work, ocr, language, src_pages, timeout)
            if err:
                return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': err}
            res = _ocr_and_place(base, dest_p, src_p, orig, work, False, language,
                                 src_pages, True,
                                 note0 + bnote + snote + dnote, timeout, in_place,
                                 already_ocred=_ocr_layer_added(ocr_state),
                                 was_dewatermarked=dewatermarked, ocr_state=ocr_state)
            res['action'] = 'kept_original'
            res['reason'] = skip_reason
            res.update(bsignals)
            return res
        # 1) RENDER ONCE — in colour, at each page's own source resolution. Every check
        #    below reads this one render, so nothing is judged on a degraded image and no
        #    page is ever rendered twice. Downsampling, binarising and colour reduction
        #    happen only in the final encode, where they are the point.
        render_src = src_p
        did_repair = False
        repair_stats = {}      # what the repair resolved/dropped, for the per-file note
        n_retry = [0]          # transient external-tool crashes that a retry recovered

        render_stats = {}

        def _render():
            dpis = _page_render_dpis(render_src, dpi)
            return _render_all(render_src, work, dpis, dpi, timeout,
                               on_retry=lambda n: n_retry.__setitem__(0, n_retry[0] + n),
                               stats=render_stats)

        ok = _render()
        pngs = sorted(p.name for p in work.glob('p*.png'))
        if not ok or not pngs:
            # malformed PDF? repair (qpdf first, then Ghostscript) and render the copy
            fixed = _repair_pdf(src_p, work, src_pages, timeout, repair_stats)
            if fixed:
                render_src, did_repair = fixed, True
                for old in work.glob('p*.png'):
                    old.unlink(missing_ok=True)
                render_stats.pop('error', None)   # report the REPAIRED attempt's reason
                ok = _render()
                pngs = sorted(p.name for p in work.glob('p*.png'))
        if not ok or not pngs:
            # Carry WHY, not just THAT: a bare 'render failed' told us nothing about which
            # band died or what Ghostscript said, and cost a 37-minute replay to find out.
            why = render_stats.get('error')
            return {'src': src_p.name, 'orig': orig, 'new': 0,
                    'err': f'render failed ({why})' if why else 'render failed'}
        # A render that produced FEWER pages than the source is page loss, not success —
        # typically a corrupt PDF whose repair salvaged only part of it. Fail the file and
        # keep the original rather than silently shipping a truncated manual.
        if not src_pages:
            # Neither reader could count the source, so nothing downstream can prove this
            # render did not drop pages. Stop here rather than ship on trust.
            return {'src': src_p.name, 'orig': orig, 'new': 0,
                    'err': 'source page count unknown (no reader could open it) — '
                           'cannot verify the render, original kept'}
        if len(pngs) != src_pages:
            return {'src': src_p.name, 'orig': orig, 'new': 0,
                    'err': f'page loss: source has {src_pages} page(s) but only '
                           f'{len(pngs)} rendered' + (' (after repair)' if did_repair else '')
                           + ' — original kept'}
        page_dpi = {k: d for k, d in enumerate(_page_render_dpis(render_src, dpi))}
        comp = work / 'compressed.pdf'
        n_photo = 0
        n_color = 0

        def _gen_jbig2(name, k):
            """Binarize (adaptive Sauvola + optional despeckle) + generic self-contained
            JBIG2 for one page → .jb2 name. Uses the page's own DPI (native for high-res
            pages, base otherwise) so resolution and MediaBox sizing stay correct."""
            pd = page_dpi.get(k, dpi)
            binarize_png(work / name, min_size, despeckle, pd, sauvola_k)
            jb = f'g{k:05d}.jb2'
            with open(work / jb, 'wb') as jf:
                rr = subprocess.run([JBIG, '-p', '-a', '-D', str(pd), name],
                                    cwd=work, stdout=jf, stderr=subprocess.PIPE, text=True)
            if rr.returncode != 0 or (work / jb).stat().st_size == 0:
                raise RuntimeError(f'jbig2 page {k} rc={rr.returncode} {rr.stderr[:160]}')
            return jb

        # PAGE-TYPE ROUTER: classify every page, then dispatch each to its strategy.
        # Consecutive BITONAL pages (LINE/BLANK) are grouped into one multi-page
        # generic JBIG2 PDF (self-contained, so it renders in Chrome/Edge); PHOTO_*
        # pages each become one JPEG PDF.
        d = photo_dpi or dpi
        try:
            _rdr = PdfReader(str(render_src))   # kept alive for page.images extraction
            _rpages = _rdr.pages
        except Exception:
            _rpages = None

        def _page_at(k):
            try:
                return _rpages[k] if _rpages is not None else None
            except Exception:
                return None
        classes = [classify_page(work / n, k + 1, render_src, work, dpi,
                                 True, photo_thresh, photo_dpi, page=_page_at(k),
                                 boiler=frozenset(bsig.get('boiler') or ()))
                   for k, n in enumerate(pngs)]
        n_color_line = sum(c.type == PT_COLOR_LINE for c in classes)
        n_vector = sum(c.type == PT_VECTOR for c in classes)
        n_photo = sum(c.type not in _PT_BITONAL and c.type not in _PT_PASSTHROUGH for c in classes)
        n_color = sum(c.type == PT_PHOTO_COLOR for c in classes)

        # Pages already rendered at their own resolution by the single pass above.
        n_native = sum(1 for k in range(len(pngs)) if page_dpi.get(k, dpi) > dpi)
        # Build the OCR input from the renders NOW: the bitonal pages are binarised in
        # place below, and OCR wants the grayscale version, not the 1-bit one.
        ocr_input = None
        ocr_map = None
        # Pages whose own invisible text layer is carried onto the compressed page instead
        # of being re-OCR'd (see `_carried_text_pages`). Worked out with or without --no-ocr:
        # that flag means "run no OCR", and dropping a layer the source already has is not
        # what it asks for. Pass-through pages are left out — they ship the original page,
        # text and all, so carrying would draw the layer twice.
        keep_text = {k for k in _carried_text_pages(render_src, frozenset(bsig.get('boiler') or ()))
                     if k < len(classes) and classes[k].type not in _PT_PASSTHROUGH}
        need_ocr = set()                    # pages that get their text layer from OCR
        if ocr:
            vec_pages = {k for k, c in enumerate(classes) if c.type == PT_VECTOR}
            need_ocr = set(range(len(pngs))) - vec_pages - keep_text
            ocr_input, ocr_map = _ocr_render_pdf(work, pngs, page_dpi, dpi,
                                                 vec_pages | keep_text)

        seg_pdfs = []
        i = 0
        try:
            while i < len(pngs):
                if classes[i].type in _PT_BITONAL:
                    # a run of consecutive bitonal pages -> one generic multi-page JBIG2.
                    jbs, j = [], i
                    while j < len(pngs) and classes[j].type in _PT_BITONAL:
                        jbs.append(_gen_jbig2(pngs[j], j)); j += 1
                    # Hand the page list to the wrapper over STDIN (one path per line), not
                    # as argv — a multi-thousand-page manual would otherwise overflow the OS
                    # command-line limit (Windows ~32K chars -> WinError 206). One call, any
                    # length. (`-s -` = standalone mode, read page files from stdin.)
                    seg = work / f's{i:05d}.pdf'
                    with open(seg, 'wb') as fout:
                        r = subprocess.run([PY, WRAP, '-s', '-'], input='\n'.join(jbs),
                                           cwd=work, stdout=fout, stderr=subprocess.PIPE, text=True)
                    if r.returncode != 0 or seg.stat().st_size == 0:
                        return {'src': src_p.name, 'orig': orig, 'new': 0,
                                'err': f'wrap failed rc={r.returncode} {r.stderr[:200]}'}
                    seg_pdfs.append(seg)
                    i = j
                elif classes[i].type in _PT_PASSTHROUGH:
                    # colour line art / born-digital vector page -> lossless pass-through of
                    # the original page (no binarize): keeps colour, text, vector and links.
                    seg = work / f's{i:05d}.pdf'
                    _color_line_seg(render_src, i + 1, seg)
                    seg_pdfs.append(seg)
                    i += 1
                else:  # PHOTO_GRAY / PHOTO_COLOR
                    seg = work / f's{i:05d}.pdf'
                    photo_seg_pdf(classes[i], seg, work, i + 1, d, jpeg_quality,
                                  photo_descreen, src_dpi=page_dpi.get(i, dpi))
                    seg_pdfs.append(seg)
                    i += 1
        except RuntimeError as ex:
            return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': str(ex)}

        # merge segments in page order
        if len(seg_pdfs) == 1:
            os.replace(str(seg_pdfs[0]), str(comp))
        else:
            w = PdfWriter()
            for sp in seg_pdfs:
                w.append(str(sp))
            with open(comp, 'wb') as f:
                w.write(f)

        with open(comp, 'rb') as f:
            if f.read(4) != b'%PDF':
                return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': 'output not a PDF'}

        # 3.5) Only keep the compressed version if it is meaningfully smaller. If our
        #      re-render didn't help (already-efficient photo/colour scans), keeping it
        #      would only grow the file and risk generational quality loss -> instead
        #      keep the ORIGINAL and just add the OCR layer to it (images untouched).
        # OCR THE SOURCE, not our own output: every compression here is lossy, so OCR'ing
        # the compressed page reads a degraded image (measured: ~5x the word errors). The
        # text layer is produced from the original at full resolution and then carried
        # onto the compressed pages by the graft, decoupling text quality from image size.
        ocr_note = ''
        ocr_src = None
        ocr_state = OCR_NONE if not ocr else OCR_KEPT
        if ocr and need_ocr and ocr_input is None:
            return {'src': src_p.name, 'orig': orig, 'new': 0,
                    'err': _ocr_failed_err(f'(could not build the OCR input from '
                                           f'{len(need_ocr)} rendered page(s))')}
        if ocr and ocr_input is not None:
            # Whether this is the file's FIRST text layer or a replacement is a fact about
            # the SOURCE, not about our render (which never carries text), so it has to be
            # read before we OCR.
            src_had_text = has_any_text(src_p)
            # --skip-text is correct here precisely because the input is our render, which
            # carries no text: every page gets OCR'd, and ocrmypdf has nothing to
            # rasterise a second time.
            ocr_src, language, ocr_note = _ocr_source(
                ocr_input, work, language, has_vector=True, timeout=timeout,
                pages=src_pages, lang_src=render_src)
            if ocr_src is None:
                return {'src': src_p.name, 'orig': orig, 'new': 0,
                        'err': _ocr_failed_err(ocr_note)}
            ocr_state = OCR_REDO if src_had_text else OCR_NEW
        # else: no page needed OCR — every one is vector or carries its own layer, so the
        # state stays OCR_KEPT. It used to start at 'failed' and stay there on exactly that
        # file, which reported a layer that was never missing as a failed one.
        if keep_text:
            ocr_note += f' (source text layer kept on {len(keep_text)} of {len(pngs)} pg)'

        # Put the compressed pages back INTO the original document, so links, bookmarks,
        # named destinations, metadata AND the source-quality OCR layer are inherited
        # rather than rebuilt (and lost). Done BEFORE the size decision so min-savings
        # judges the artefact we will ship.
        #
        # A failure still falls back to the plain rebuild, but NOT silently any more: the
        # reason travels into the note, and `_audit_output` refuses the result outright if the
        # rebuild actually dropped links or bookmarks. So a file with nothing to lose still
        # ships, and one that lost navigation keeps its original instead.
        graft_err = None
        try:
            grafted = _graft_into_source(render_src, comp, ocr_src, ocr_map, keep_text)
        except GraftFailed as ex:
            grafted, graft_err = False, str(ex)
        kept_ocred = False
        kept_original = comp.stat().st_size >= orig * (1 - min_savings)
        if kept_original:
            # Keep the ORIGINAL images. If the source was malformed keep the REPAIRED
            # copy, never the broken bytes. (The OCR'd copy is not reused here: it holds
            # only the scan pages when the file also has vector pages.)
            # Same situation as a pre-check skip: we ship the ORIGINAL images, so the
            # OCR'd copy made for the graft is unusable here (it was force-OCR'd, which
            # rasterises). One shared implementation handles repair + image-preserving OCR.
            base, language, snote, ocr_state, err = _ship_original(
                render_src if did_repair else src_p, work, ocr, language, src_pages, timeout)
            if err:
                return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': err}
            kept_ocred = _ocr_layer_added(ocr_state)
            ocr_note = snote
            # Keep the page-type counts: on a KEPT file they are the only explanation of
            # WHY nothing was compressed (e.g. "every page is vector/real-text"), which is
            # exactly when a reviewer needs them. Only the photo split is dropped, since
            # no photo re-encode happened.
            n_photo = n_color = 0
        else:
            base = comp

        # 4) build the per-file note, then OCR (only if no text) + place into dest.
        if kept_original:
            note = ' (kept original — compression not worthwhile)'
            if n_vector or n_color_line:
                why = ([f'{n_vector} vector/real-text pg'] if n_vector else []) +                       ([f'{n_color_line} colour line-art pg'] if n_color_line else [])
                note += f' [{", ".join(why)} of {len(pngs)} passed through]'
        elif n_photo:
            gray = n_photo - n_color
            bits = ([f'{gray} gray'] if gray else []) + ([f'{n_color} color'] if n_color else [])
            note = f' [{n_photo} photo pg: {", ".join(bits)}]'
        else:
            note = ''
        if n_color_line:
            note += f' [{n_color_line} colour line-art pg (lossless)]'
        if n_vector:
            note += f' [{n_vector} vector/born-digital pg (lossless)]'
        if n_native:
            note += f' [{n_native} hi-res pg at native dpi]'
        if not kept_original and not grafted:
            note += (f' (rebuilt — graft failed: {graft_err} — links/bookmarks not carried over)'
                     if graft_err else ' (rebuilt — links/bookmarks not carried over)')
        # Only when it is not the single-call default, so the report proves a big manual really
        # did render on more than one core instead of leaving the box idle.
        if render_stats.get('shards', 0) > 1:
            note += (f' (rendered {render_stats["bands"]} bands x'
                     f'{render_stats["shards"]} concurrent)')
        if n_retry[0]:
            note += f' (render retried x{n_retry[0]})'
        if did_repair:
            note += _repair_note(repair_stats)
        note += bnote
        note += ocr_note
        # OCR already ran on the source above and its layer was grafted on, so the place
        # step must NOT re-run it against our compressed images.
        colour_pages = {k for k, c in enumerate(classes)
                        if c.type in (PT_COLOR_LINE, PT_PHOTO_COLOR)}
        res = _ocr_and_place(base, dest_p, src_p, orig, work, False, language,
                             src_pages, kept_original, note + dnote,
                             timeout, in_place,
                             colour_pages=None if kept_original else colour_pages,
                             already_ocred=(kept_ocred if kept_original else True),
                             was_repaired=did_repair,
                             was_dewatermarked=dewatermarked, ocr_state=ocr_state)
        res['action'] = 'kept_original' if kept_original else 'compressed'
        res['reason'] = REASON_ALREADY if kept_original else REASON_COMPRESSIBLE
        # Machine-readable page-type tally. The note says the same thing in English, but
        # prose is not something a downstream index can group on without regex-guessing.
        res['types'] = dict(Counter(c.type for c in classes))
        res.update(bsignals)
        return res
    except subprocess.TimeoutExpired as ex:
        return {'src': src_p.name, 'orig': orig, 'new': 0,
                'err': f'stalled: no progress for {timeout}s ({getattr(ex, "cmd", ["?"])[0]})'}
    except Exception as ex:
        return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': repr(ex)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def win_long(p) -> str:
    """Windows extended-length path (\\\\?\\...) so Ghostscript can open inputs
    whose full path exceeds MAX_PATH (260 chars); no-op elsewhere."""
    if os.name == 'nt':
        ap = os.path.abspath(str(p))
        return ap if ap.startswith('\\\\?\\') else '\\\\?\\' + ap
    return str(p)


def mb(n): return n / 1048576


def _default_workers() -> int:
    """Default worker count = PHYSICAL cores. The heavy per-page binarize is
    memory-bandwidth-bound, so hyperthread siblings (the extra logical cores) add
    little and oversubscribing them just thrashes cache/bandwidth and slows the run.
    Detected per-platform without extra deps; falls back to logical count, then 4."""
    try:
        if sys.platform == 'darwin':
            out = subprocess.run(['sysctl', '-n', 'hw.physicalcpu'],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if out.isdigit() and int(out) > 0:
                return int(out)
        elif sys.platform.startswith('linux'):
            pairs, phys, core = set(), None, None
            with open('/proc/cpuinfo') as f:
                for line in f:
                    if line.startswith('physical id'):
                        phys = line.split(':')[1].strip()
                    elif line.startswith('core id'):
                        core = line.split(':')[1].strip()
                    elif not line.strip() and phys is not None and core is not None:
                        pairs.add((phys, core)); phys = core = None
            if phys is not None and core is not None:
                pairs.add((phys, core))
            if pairs:
                return len(pairs)
        elif os.name == 'nt':
            out = subprocess.run(
                ['powershell', '-NoProfile', '-NonInteractive', '-Command',
                 '(Get-CIMInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum'],
                capture_output=True, text=True, timeout=15).stdout.strip()
            if out.isdigit() and int(out) > 0:
                return int(out)
    except Exception:
        pass
    return os.cpu_count() or 4


# ── Dry-run preview (runs in a worker process) ────────────────────────────────

def preview_one(src: str, *a, verbose: bool = False, fix_links: bool = True, **kw) -> dict:
    """`_preview_one` with library logging captured — see `compress_one`."""
    with _lib_logs(Path(src).name, verbose) as warns:
        res = _preview_one(src, *a, **kw)
        if fix_links and isinstance(res, dict) and not res.get('err'):
            # Predicted on the SOURCE and read-only, so a --dry-run over an archive answers
            # "how many of these links would become followable" before anything is written.
            stats, lerr = pdflinks.predict(src)
            if lerr:
                res['note'] = (res.get('note') or '') + f' (link fix would skip: {lerr})'
            else:
                res['links'] = stats
                res['note'] = (res.get('note') or '') + (
                    pdflinks.note_for(stats).replace(' -> /URI', ' would become /URI'))
    if isinstance(res, dict) and warns:
        res['warns'] = warns
    return res


def _predict_ocr(src_p: Path, work: Path, ocr: bool, language: str) -> tuple:
    """(ocr_state, language) the real run WOULD end up with. Same two questions the real
    run asks — is it already searchable everywhere, and does it carry any layer at all —
    plus the same language resolution, so a dry-run row can be compared against the row
    the real run later writes instead of merely hinting at it. Detection is per-file, not
    per-page, so this costs a handful of sample renders however long the manual is."""
    if not ocr:
        return OCR_NONE, ''
    if has_text(src_p):
        return OCR_KEPT, ''
    # the real run's `_ship_original` gate: vector pages + text on every page = nothing to OCR
    if _has_vector_pages(src_p) and _every_page_has_text(src_p):
        return OCR_KEPT, ''
    state = OCR_REDO if has_any_text(src_p) else OCR_NEW
    try:
        language, _note = _resolve_language(src_p, work, language)
        language = _available_ocr_lang(language)
    except Exception:
        pass
    return state, language


def _preview_one(src: str, dpi: int, despeckle: bool, min_size: int,
                 photo_thresh: float, photo_dpi: int,
                 jpeg_quality: int, min_savings: float,
                 sauvola_k: float, photo_descreen: float,
                 ocr: bool = True, language: str = 'auto',
                 min_compress_mb: float = None, lossless: bool = True,
                 recompress_images: int = RECOMPRESS_IMAGES_Q,
                 dewatermark: bool = True, fix_spaces: bool = True,
                 merge_fonts: bool = True, replace_text: bool = False) -> dict:
    """Predict what compress_one WOULD do to a file, WITHOUT writing anything. Used by
    --dry-run so a huge collection can be previewed (born-digital? scanned? projected
    size?) before committing to a full run. Uses the same born-digital check, the same
    size floor and the same sample pre-check the real run uses, so the prediction tracks
    reality."""
    src_p = Path(src)
    orig = src_p.stat().st_size
    work = Path(tempfile.mkdtemp(prefix='jbprev_'))
    wnote = ''
    try:
        if dewatermark:
            # Detection only — `detect` reads a page sample and writes nothing, which is
            # the whole contract of a preview. A dry run over an archive is how a reviewer
            # finds out which manuals carry a stamp before any of them is rewritten.
            try:
                import pikepdf as _pike
                with _pike.open(str(src_p)) as _p:
                    _hits, _ = pdfwatermark.detect(_p)
                if _hits:
                    wnote = (' (would remove watermark '
                             + ', '.join(repr(c.label()) for c in _hits) + ')')
            except Exception as ex:
                wnote = f' (watermark scan skipped: {ex.__class__.__name__})'
        if fix_spaces:
            try:
                import pikepdf as _pike
                with _pike.open(str(src_p)) as _p:
                    _bad = pdfspaces.detect(_p)
                if _bad:
                    wnote += f' (would fix box spaces in {len(_bad)} font(s))'
            except Exception as ex:
                wnote += f' (space-fix scan skipped: {ex.__class__.__name__})'
        if merge_fonts:
            try:
                import pikepdf as _pike
                with _pike.open(str(src_p)) as _p:
                    _faces = pdffonts.detect(_p)
                if _faces:
                    wnote += (f' (would merge {sum(len(f) for f in _faces)} font subsets into '
                              f'{len(_faces)} face(s))')
            except Exception as ex:
                wnote += f' (font-merge scan skipped: {ex.__class__.__name__})'
        if replace_text and ocr:
            # Stripped into the scratch dir and predicted from there, because the layer
            # decides everything that follows (`has_text`, born-digital, which OCR runs).
            src_p, rt_res, rterr = _replacetext_source(src_p, work)
            if rterr:
                return {'src': Path(src).name, 'orig': orig, 'new': 0,
                        'err': f'--replace-text: {rterr}'}
            wnote += _replacetext_note(rt_res).replace(' dropped', ' would be dropped')
        born, bsig = looks_born_digital(src_p)
        if born:
            # A born-digital row used to predict only "would copy untouched", which is no
            # longer what the run does. `lossless_signature` measures — without rewriting
            # anything — the two pools a rewrite actually feeds on, so a preview over a big
            # archive says WHICH of these files are worth a pass rather than leaving a
            # reviewer to guess from file size.
            lsig, lnote = {}, ' (would copy untouched'
            if lossless:
                lsig = lossless_signature(src_p)
                if lsig.get('unfiltered') or lsig.get('xmp'):
                    lnote = (f' (would attempt a lossless rewrite: '
                             f'{mb(lsig["unfiltered"]):.1f} MB in unfiltered streams, '
                             f'{mb(lsig["xmp"]):.1f} MB of private XMP')
                if recompress_images and lsig.get('images'):
                    lnote = (f' (would re-encode up to {mb(lsig["images"]):.1f} MB of '
                             f'losslessly stored images as JPEG q{recompress_images}'
                             + (lnote.replace(' (would attempt', '; and attempt')
                                if 'lossless rewrite' in lnote else ''))
            return {'src': src_p.name, 'orig': orig, 'new': orig, 'pages': bsig.get('sampled'),
                    'kept': True, 'err': None, 'action': 'born_digital', 'signals': bsig,
                    'reason': REASON_BORN, 'lang': '',
                    'ocr_state': OCR_KEPT if bsig.get('text_pages') else OCR_NA,
                    'lossless': lsig,
                    'note': lnote + f'; scan_frac={bsig.get("scan_frac")})' + wnote}
        ocr_state, language = _predict_ocr(src_p, work, ocr, language)
        rep = {'ocr_state': ocr_state, 'lang': _lang_for(ocr_state, language)}
        # Same note and same signals the real run reports, so the preview row explains the
        # `ocr` prediction rather than leaving a reviewer to wonder why it changed.
        bnote = ''
        if bsig.get('boiler'):
            bnote = (f' ({sum(len(x) for x in bsig["boiler"])} chars of boilerplate repeated '
                     f'on every page discounted — a stamp, not a text layer)')
            rep['signals'] = bsig
        # The size floor, before the sample projection — same order as the real run, and
        # the reason a dry run over a folder of small PDFs is now nearly free.
        floor = int((MIN_COMPRESS_MB if min_compress_mb is None else min_compress_mb) * 1048576)
        if orig < floor:
            return {'src': src_p.name, 'orig': orig, 'new': orig, 'pages': None,
                    'kept': True, 'err': None, 'action': 'kept_original',
                    'reason': REASON_SMALL, **rep,
                    'note': f' (would skip compression: {mb(orig):.2f} MB is under the '
                            f'{mb(floor):.0f} MB floor — OCR only)' + bnote + wnote}
        proj = sample_projection(src_p, work, dpi, despeckle, min_size,
                                 photo_thresh, photo_dpi, jpeg_quality,
                                 sauvola_k, photo_descreen,
                                 boiler=frozenset(bsig.get('boiler') or ()))
        est_new = int(proj * orig)
        if proj >= PRECHECK_SKIP_RATIO:
            action, reason = 'kept_original', REASON_ALREADY
            note = f' (would skip compression: projected {proj*100:.0f}% of original)'
            est_new = orig
        elif proj >= (1 - min_savings):
            action, reason = 'kept_original', REASON_ALREADY
            note = f' (projected {proj*100:.0f}% — likely keep original)'
            est_new = orig
        else:
            action, reason = 'compressed', REASON_COMPRESSIBLE
            note = f' (projected {proj*100:.0f}% of original)'
        psig = {'scan_frac': round(proj, 3)}
        if bsig.get('boiler'):
            psig['boiler'] = bsig['boiler']
        return {'src': src_p.name, 'orig': orig, 'new': est_new, 'pages': None,
                'kept': action != 'compressed', 'err': None, 'action': action,
                'note': note + bnote + wnote, 'reason': reason, **rep, 'signals': psig}
    except Exception as ex:
        return {'src': src_p.name, 'orig': orig, 'new': 0, 'err': repr(ex)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ── Run log ──────────────────────────────────────────────────────────────────

def _action_label(res: dict) -> str:
    """WHAT was done to one file — the outcome only, in three values you can group on.
    WHY it happened is `_reason_label`, and what happened to its text layer is
    `_ocr_label`; a single blended column (which this used to be) answered none of the
    three questions cleanly — 'born-digital (copied untouched)' is a reason wearing an
    action's clothes, and it hid whether the file had been re-OCR'd."""
    if res.get('err'):
        return 'FAILED'
    return {
        'born_digital': 'kept original',
        'kept_original': 'kept original',
        'compressed': 'compressed',
    }.get(res.get('action'), 'processed')


def _reason_label(res: dict) -> str:
    """WHY the file was compressed or kept — one of the REASON_* values."""
    if res.get('err'):
        return REASON_ERROR
    return res.get('reason', '')


def _ocr_label(res: dict) -> str:
    """What happened to the text layer — one of the OCR_* values. A file that failed
    reports nothing: it was left as it was, whatever OCR had got as far as."""
    return '' if res.get('err') else res.get('ocr_state', '')


def _reason_tally(results: list) -> dict:
    """{action: {reason: [files, source_bytes]}} — the WHY breakdown, carrying the bytes
    each reason accounts for, shared by the run log and the console so the two agree.

    The count alone hides what a decision COSTS: '67 small size' does not say whether the
    size floor left 12 MB uncompressed or 12 GB, and that is the number you need to decide
    whether the floor is set right for a given archive. FAILED is excluded — its reason is
    always 'error' and the per-file `error` column already says what went wrong."""
    from collections import defaultdict
    agg = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for r in results:
        reason = _reason_label(r)
        if not reason or r.get('err'):
            continue
        cell = agg[_action_label(r)][reason]
        cell[0] += 1
        cell[1] += r.get('orig') or 0
    return agg


def _flag_duplicates(results: list) -> int:
    """Annotate results that are byte-identical (share a content hash). Does NOT skip
    or merge anything — every file is still fully processed and gets its own output;
    twins (which may legitimately belong to different manuals) are only FLAGGED in the
    report so you're aware of them. Returns the number of duplicate sets found."""
    from collections import defaultdict
    groups = defaultdict(list)
    for r in results:
        if r.get('hash'):
            groups[r['hash']].append(r)
    sets = 0
    for members in groups.values():
        if len(members) > 1:
            sets += 1
            # full paths, to match the `file` column — a twin named only by its relative path
            # is not something you can go and look at
            def name(m):
                return m.get('path') or m.get('rel', '')
            names = sorted(name(m) for m in members)
            for m in members:
                others = [x for x in names if x != name(m)]
                m['duplicate_of'] = '; '.join(others)
                m['note'] = (m.get('note') or '') + \
                    f' [DUPLICATE — same content as: {", ".join(others)}]'
    return sets


def _report_path(log_target, t0: float, dry_run: bool) -> Path:
    """Where the report .csv goes, from the single `--log` value.

    A FOLDER (an existing directory, or a path with no suffix) gets a timestamped report
    written inside it; anything else is taken as the exact file path, with the suffix forced
    to .csv (so `--log run.log` writes run.csv). `--log` with no value arrives here as the
    current working directory.

    ONE file, not three. A run used to also write a prose `.log` and a `_by_folder.csv`
    rollup; the console already says everything the .log's header and summary said, the
    rollup is one pivot away from these rows, and only the .csv can feed --retry-failed —
    so the other two were just files to delete after every run.

    Reports used to be placed relative to the WORK — the dest root, or beside the source on
    a dry run — which scattered report files through the archive wherever the tool had been
    pointed, and made `--dry-run` write despite promising to write nothing. Where a report
    lands is the caller's business, not the archive's, so it is now only ever what --log
    says."""
    p = Path(log_target)
    if p.is_dir() or not p.suffix:
        ts = time.strftime('%Y%m%d_%H%M%S', time.localtime(t0))
        suffix = '_DRYRUN' if dry_run else ''
        return p / f'_ocrmyworkshopmanual_report_{ts}{suffix}.csv'
    return p.with_suffix('.csv')


def _csv_row(fields: list) -> str:
    """One correctly-quoted CSV line (used for the per-file live-flushed CSV)."""
    import io
    buf = io.StringIO()
    csv.writer(buf).writerow(fields)
    return buf.getvalue()


# Human-friendly report columns, shared by the live-flushed CSV and the final one
# so the two can never drift. Sizes are MB (2 dp), not raw bytes.
#
# `action`/`reason`/`ocr`/`language` are four separate columns on purpose. One `action`
# column could not answer "was this file re-OCR'd?" at all, and could not distinguish a
# file kept because it was born-digital from one kept because it was already compressed
# or too small — so a reviewer had to read the prose `note` of every row to find out.
# Each of the four takes values from a fixed vocabulary, so they sort, filter and pivot.
# `file` carries the FULL path, not a path relative to the source root. The prose report used
# to record `Source: <root>` in its header, so a relative path had an anchor; with the report
# being this table alone, a relative path cannot say which tree it came from — and reports get
# read days later, side by side, from a folder that is not the archive.
REPORT_COLUMNS = ['file', 'action', 'reason', 'ocr', 'language',
                  'orig size (MB)', 'new size (MB)', '%',
                  'duplicate of', 'page types', 'scan signals',
                  'links fixed', 'links left', 'note', 'warnings', 'error']


def _links_text(stats) -> list:
    """(links fixed, links left) for the report — blank, not 0, on a file that had none.

    A blank says "this file has no cross-file links"; a 0 would say "it has some and none
    were fixed", which is a different and much more interesting file."""
    if not stats or not (stats.converted or stats.unresolved):
        return ['', '']
    return [stats.converted or '', stats.unresolved or '']


def _types_text(types) -> str:
    """`line=12 vector=3` — the page-type tally in a form a downstream index can parse."""
    return ' '.join(f'{k}={v}' for k, v in sorted((types or {}).items()))


def _signals_text(sg) -> str:
    """`scan_frac=0.97 scan_pages=1/30 text_pages=29 chars=8412` — the born-digital scan's
    own evidence, blank for a file it never had to judge.

    This is a column and not prose because it is the answer to "why did you refuse to
    compress this?", and the prose .log that used to carry it is gone. Same fields the log
    printed, so an old report and a new one say the same thing."""
    if not sg:
        return ''
    out = []
    if sg.get('scan_frac') is not None:
        out.append(f'scan_frac={sg["scan_frac"]}')
    if sg.get('sampled') is not None:
        out.append(f'scan_pages={sg.get("scan_pages")}/{sg["sampled"]}')
    for k in ('text_pages', 'chars'):
        if sg.get(k) is not None:
            out.append(f'{k}={sg[k]}')
    if sg.get('boiler'):
        # The stamp that made this file's `ocr` column read 'kept existing' when it had no
        # text layer at all. Reported as its shape, not its wording: `chars` above is the
        # raw count, so 2ln/66c against chars=528 over 8 pages says the whole of it.
        b = sg['boiler']
        out.append(f'boiler={len(b)}ln/{sum(len(x) for x in b)}c')
    if sg.get('error'):
        out.append(f'[{sg["error"]}]')
    return ' '.join(out)


def _report_row(r: dict) -> list:
    """Format one result dict as a human-friendly report row (matching REPORT_COLUMNS)."""
    err = r.get('err')
    o, n = r.get('orig') or 0, r.get('new') or 0
    pct = (n * 100 // o) if (not err and o) else ''
    return [r.get('path') or r.get('rel', ''), _action_label(r), _reason_label(r), _ocr_label(r),
            r.get('lang', '') if not err else '',
            f'{o / 1048576:.2f}' if o else '0.00',
            f'{n / 1048576:.2f}' if (not err and n) else '',
            pct, r.get('duplicate_of', ''), _types_text(r.get('types')),
            _signals_text(r.get('signals')),
            # Two columns, not one number: "fixed" is what a browser can now follow and
            # "left" is what it still cannot, and the second is the one worth chasing — it
            # names a manual whose sections are filed away from the file that links them.
            *_links_text(r.get('links')),
            (r.get('note') or '').strip(), _warns_text(r.get('warns')), err or '']


def write_run_csv(csv_path: Path, results: list, prescan_warns: list = None) -> Path:
    """(Re)write the complete run report CSV: one row per file processed this run, sorted
    by path. Returns the path written.

    The live per-file flush has already written these rows as the run went — in completion
    order, and before duplicate detection had seen the whole run — so this final pass is
    what makes the file sorted and complete. Both go through `_report_row`, so the two can
    never drift.

    `csv_path` is the resolved path the live CSV was opened on (see `_report_path`);
    nothing here is derived from the work being done.

    This is the ONLY file a run writes besides its output. It used to be one of three: a
    prose `.log` whose header and summary the console already prints, and a `_by_folder.csv`
    rollup that is one pivot over these rows — neither could feed `--retry-failed`, and both
    had to be cleaned up after every run.

    Warnings raised while SCANNING the source belong to no single file, so they get one
    labelled `(pre-scan)` row instead of being dropped with the .log. Its decision columns
    are blank — including `error`, so `--retry-failed` never mistakes it for a file to redo.
    """
    import csv as _csv
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, 'w', newline='', encoding='utf-8') as f:
        w = _csv.writer(f)
        w.writerow(REPORT_COLUMNS)
        if prescan_warns:
            row = [''] * len(REPORT_COLUMNS)
            row[0] = '(pre-scan)'
            row[REPORT_COLUMNS.index('note')] = ('warnings raised while scanning the '
                                                 'source, not tied to one file')
            row[REPORT_COLUMNS.index('warnings')] = _warns_text(prescan_warns)
            w.writerow(row)
        for r in sorted(results, key=lambda x: (x.get('path') or x.get('rel', '')).lower()):
            w.writerow(_report_row(r))
    return csv_path


# ── Config file / dedup / retry helpers ──────────────────────────────────────

def _apply_config_defaults(ap: argparse.ArgumentParser) -> None:
    """Load a TOML config of default option values and fold them into the parser
    (so an explicit CLI flag still overrides). Uses --config if given, else
    ./ocrmyworkshopmanual.toml when present. Keys are long option names with dashes
    as underscores (e.g. `dpi = 300`, `no_ocr = true`, `dest = "OUT"`)."""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument('--config', type=Path)
    known, _ = pre.parse_known_args()
    path = known.config or (Path('ocrmyworkshopmanual.toml')
                            if Path('ocrmyworkshopmanual.toml').exists() else None)
    if not path:
        return
    if not path.exists():
        print(f'ERROR: config file not found: {path}', file=sys.stderr); sys.exit(1)
    try:
        with open(path, 'rb') as f:
            cfg = tomllib.load(f)
    except Exception as ex:
        print(f'ERROR: could not parse config {path}: {ex}', file=sys.stderr); sys.exit(1)
    types = {a.dest: a.type for a in ap._actions}
    valid = set(types) - {'help', 'config', 'src'}
    mapped, unknown = {}, []
    for k, v in cfg.items():
        dest = k.replace('-', '_')
        if dest in valid:
            if types.get(dest) is Path and isinstance(v, str):
                v = Path(v)
            mapped[dest] = v
        else:
            unknown.append(k)
    if unknown:
        print(f'WARNING: ignoring unknown config keys: {", ".join(unknown)}', file=sys.stderr)
    ap.set_defaults(**mapped)
    print(f'Config: loaded {len(mapped)} setting(s) from {path}')


def _file_hash(path: Path, chunk: int = 1 << 20) -> str:
    """SHA-1 of a file's bytes (for byte-identical duplicate detection)."""
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(chunk), b''):
            h.update(block)
    return h.hexdigest()


def _read_failed_files(csv_path: Path) -> list:
    """Return the `file` values marked FAILED (non-empty error column) in a report CSV,
    exactly as recorded. Current reports hold full paths; older ones hold paths relative to
    the source root, and `_retry_jobs` handles both."""
    out = []
    with open(csv_path, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            if (row.get('error') or '').strip():
                out.append(row['file'])
    return out


def _retry_jobs(entries, src_root: Path, dest_root: Path, in_place: bool) -> tuple:
    """(jobs, missing, foreign) for --retry-failed: map each recorded `file` back to a
    (src, dest) pair.

    The absolute case has to be handled explicitly, NOT left to pathlib: `dest_root / p` with
    an absolute `p` discards dest_root and yields `p` itself, so a non-in-place retry would
    have quietly written its output ON TOP of the source it was reading. The dest must always
    be derived from the path RELATIVE to the source root, whichever form the report used.

    `foreign` is the entries that lie outside `src_root` — a report from another tree, or the
    right report pointed at the wrong `src`. Those are returned rather than resolved, because
    guessing which tree was meant is how you compress the wrong archive."""
    jobs, missing, foreign = [], [], []
    for entry in entries:
        p = Path(entry)
        if p.is_absolute():
            try:
                rel = p.relative_to(src_root)
            except ValueError:
                foreign.append(entry)
                continue
            src = p
        else:
            rel, src = Path(entry), src_root / entry
        if not src.is_file():
            missing.append(entry)
            continue
        jobs.append((str(src), str(src if in_place else dest_root / rel)))
    return jobs, missing, foreign


# ── Batch driver ─────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description='Compress scanned PDFs to small generic-JBIG2 and add a searchable OCR text layer.')
    ap.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    ap.add_argument('src', type=Path, nargs='?', default=None,
                    help='source: a folder tree of scanned PDFs, OR a single .pdf file '
                         '(omit when using --from-list)')
    ap.add_argument('--dest', type=Path, default=None,
                    help='output root for a folder (default: sibling "<src> (COMPRESSED)"), '
                         'or the output path/folder for a single-file src (default: sibling '
                         '"<name> (COMPRESSED).pdf")')
    ap.add_argument('--in-place', action='store_true',
                    help='OVERWRITE each PDF with its compressed/OCR result IN PLACE (no output '
                         'tree). Non-PDF files, folder structure and already-optimal files are '
                         'left untouched; unchanged files are not rewritten. A born-digital PDF '
                         'is never rasterised, but IS replaced by its optimised copy (re-stored, '
                         'duplicate images merged, images JPEG\'d) when that verifies against it '
                         '(--born-digital copy to leave it alone). '
                         'DESTRUCTIVE — back up first. A report is written only where --log '
                         'says, never among the manuals. Cannot be combined with --dest.')
    ap.add_argument('--no-decrypt', action='store_true',
                    help='do not decrypt encrypted PDFs; process them as-is. Decryption is ON '
                         'by default so that a file is not left locked just because of which '
                         'lane it took: any lane that re-saves the PDF already drops the '
                         'encryption, but the byte-copy paths (born-digital copied untouched, a '
                         'lossless rewrite under its floor, in-place left as-is) preserved it, '
                         'so those shipped with text extraction and accessibility still '
                         'withheld. These publications carry an EMPTY user password and only '
                         'owner permission flags, so nothing protected is being unlocked — but '
                         'the flags ARE dropped, which is a real change to the file, so every '
                         'decrypted file says so in its note and in the report. Page content is '
                         'untouched and still audited')
    ap.add_argument('--no-fix-spaces', action='store_true',
                    help='leave box-shaped spaces as they are. Fixing them is ON by default '
                         'and costs a font walk on a file that has none. The fault: a '
                         'converter subset its TrueType fonts above code 32, so every literal '
                         'space draws .notdef -- a box at each word gap in a strict viewer. The '
                         'fix routes code 32 to the font\'s own empty glyph 32 (three edits per '
                         'font, one byte of font data, no layout change), on the SOURCE before '
                         'anything renders it. The rewrite is audited (page count, every content '
                         'stream byte-identical, font count) and dropped if any check fails. '
                         'See pdfspaces.py')
    ap.add_argument('--no-merge-fonts', action='store_true',
                    help='leave per-page font subsets as they are. Merging them is ON by '
                         'default and costs a font walk on a file that has none. Some producers '
                         'embed a fresh subset of the same TrueType face on every page (measured: '
                         '755 font programs, 18.3 MB of a 29.3 MB file); each face\'s subsets '
                         'become one font, by glyph ID, with no content stream touched. Kept only '
                         'if the file shrank, every page\'s text is identical and a sample renders '
                         'pixel-identical. See pdffonts.py')
    ap.add_argument('--no-fix-orientation', action='store_true',
                    help='leave scan pages as their /Rotate shows them. Fixing is ON by default (with '
                         'OCR): a spread of up to 8 scan pages per stored /Rotate is read by Tesseract '
                         'orientation detection, and a group is turned only when at least 3 confident '
                         'reads agree on the same turn (measured: a 140-page manual stored upright '
                         'under /Rotate 270 showed sideways and OCR read nothing). See pdforient.py')
    ap.add_argument('--no-dewatermark', action='store_true',
                    help='leave a re-distributor stamp in place. Removing it is ON by '
                         'default and costs a page sample on a file that has none. What '
                         'counts as one: text that looks like a link (a URL or a bare '
                         'host) that repeats character for character, from the same '
                         'operator, on consecutive pages — both, because either alone '
                         'matches something a manual legitimately contains. It is '
                         'removed by deleting the '
                         'operator that draws it, on the SOURCE, before any page is '
                         'rendered: after a render the stamp is pixels, and before OCR it '
                         'would otherwise be typed into the text layer on every page. The '
                         'rewrite is audited against the source (page, bookmark and '
                         'annotation counts, every token that vanished, and rendered ink '
                         'on a sample of pages) and dropped if any check fails, in which '
                         'case the file is still compressed and the row says the stamp was '
                         'found and left')
    ap.add_argument('--no-fix-links', action='store_true',
                    help='leave cross-file /GoToR and /Launch links as they are. Fixing them is '
                         'ON by default: no browser follows either action, so a contents page '
                         'built from them looks fine and does nothing, and they are rewritten to '
                         'the relative /URI a browser does follow (with #page=N, resolving the '
                         'symbolic destination most of them carry). Internal /GoTo links already '
                         'work in a browser and are never touched, nor is an existing /URI, so a '
                         're-run is a no-op. A target is only linked when it is beside the '
                         'linking file or at the relative path the link itself gives; anything '
                         'else stays /GoToR and is counted, because a same-named file found by '
                         'searching the tree is usually another vehicle (measured: 0 correct '
                         'and 5 wrong-car hits in a 370-link sample). The rewrite is verified '
                         'case-sensitively against the real directory listing before it is '
                         'kept — a URL that opens on Windows and 404s on a Linux server is '
                         'worse than the inert link it replaced')
    ap.add_argument('--clear-metadata', action='store_true',
                    help='clear the output\'s metadata: document information (title, author, '
                         'programs, dates), XMP packets and authoring programs\' private data. '
                         'OFF by default, because a title can be the only place a manual '
                         'carries its publication code. Pages, links, bookmarks and text are '
                         'checked to be the same before the result is kept')
    ap.add_argument('--born-digital', choices=BORN_DIGITAL_LEVELS, default='full',
                    metavar='LEVEL',
                    help='what to do with a born-digital (vector/text) PDF, which is never '
                         'rasterised. copy = byte-for-byte. lossless = re-store it smaller with '
                         'every page decoding to identical bytes: Flate unfiltered streams, '
                         'bundle objects, drop per-illustration authoring XMP, merge duplicate '
                         'images. full (default) = lossless + re-encode losslessly stored images '
                         f'as JPEG q{RECOMPRESS_IMAGES_Q} -- 252 -> 67 MB on a browser-printed '
                         'manual. max = full + re-Deflate with zopfli (~12%% more, ~700x the CPU, '
                         'needs `pip install zopfli`; for a one-time archive pass). The result is '
                         'kept only if it verifies against the source and is 3%% smaller')
    ap.add_argument('--born-digital-min-mb', type=float, default=None, metavar='N',
                    help='size floor for born-digital optimisation alone (default: whatever '
                         '--min-compress-mb is). Lower it to sweep small born-digital files '
                         'without letting the RASTER path re-image small scans -- the two floors '
                         'price different risks. Measured on 200 sampled sub-5 MB manuals: -17%%')
    ap.add_argument('--reencode-jpeg', type=int, default=0, metavar='Q',
                    help='born-digital files only: also re-encode images already stored as JPEG, '
                         'at quality Q, keeping each only when at least 25%% smaller and still '
                         'PSNR >= 30 dB (default 0 = off: a second JPEG generation is a real loss). '
                         'For a page scan carrying visible text the born-digital check will not '
                         'rasterise -- a translation layer drawn over each scan: 30%% of the image '
                         'bytes at Q=60, layer and text untouched. Needs --born-digital lossless or more')
    ap.add_argument('--dpi', type=int, default=200, help='render dpi (default 200; good speed/quality)')
    ap.add_argument('--workers', type=int, default=_default_workers(),
                    help='parallel worker processes (default: one per PHYSICAL core — the '
                         'CPU-bound binarize is memory-bandwidth-bound, so logical/hyperthread '
                         'cores add little and oversubscribing them thrashes; falls back to '
                         'logical count, then 4, if physical cores cannot be detected)')
    ap.add_argument('--limit', type=int, default=0, help='process only first N files (test)')
    ap.add_argument('--no-despeckle', action='store_true', help='disable background speckle removal')
    ap.add_argument('--sauvola-k', type=float, default=0.30,
                    help='adaptive threshold sensitivity (default 0.30; lower=bolder/thicker ink, '
                         'higher=thinner/cleaner)')
    ap.add_argument('--min-size', type=int, default=10,
                    help='remove black blobs smaller than N px, specified at 300 dpi and '
                         'scaled by dpi^2 (default 10 -> 4 px at the default 200 dpi). It is '
                         'an area, so it must track resolution: a flat 10 px floor at 200 dpi '
                         'deletes periods, colons and i-dots, not speckle')
    ap.add_argument('--photo-descreen', type=float, default=0.6,
                    help='descreen grayscale photo pages: gaussian sigma (scaled to dpi) that merges '
                         'halftone dot grain into smooth tone — less dithering + smaller (0 = off; default 0.6)')
    ap.add_argument('--no-ocr', action='store_true', help='skip the searchable OCR text layer')
    ap.add_argument('--replace-text', action='store_true',
                    help='drop the invisible text layer a scan already carries and OCR every '
                         'page afresh, for a set whose old OCR is worse than this run would '
                         'write. Only a layer that draws nothing is removed (sampled pages must '
                         'render the same without it, else the file FAILS); visible text is '
                         'never touched. Default: keep an existing layer, OCR what lacks one')
    ap.add_argument('--verbose', action='store_true',
                    help='also echo each PDF-library warning to the console, prefixed with the '
                         'file it came from. They always go to the report .csv `warnings` '
                         'column; this is for debugging one file without reading the report')
    ap.add_argument('--language', default='auto',
                    help="Tesseract OCR language(s); default 'auto' detects each file's script "
                         '(Latin->eng, Cyrillic->rus+eng, CJK->jpn+eng) via Tesseract OSD. Pass an '
                         'explicit spec to override, e.g. eng or eng+fra+spa+deu — a source whose '
                         'existing text layer proves another script still gets that pack added, '
                         'because OCR\'ing Cyrillic as English replaces real text with noise')
    ap.add_argument('--ocr-engine', choices=('tesseract', 'paddle', 'yomitoku'), default='tesseract',
                    help="engine that reads the page images (default tesseract). 'paddle' is "
                         'PaddleOCR PP-OCRv6 via the ocrmypdf_paddle plugin: measured on '
                         'Japanese wiring manuals it found 25 of 28 diagram labels where '
                         'Tesseract found 14, and 57 of 63 printed lines against 46. It reads '
                         'Japanese, Chinese and English; a file in any other language still '
                         'goes to Tesseract, and the report note says so. Needs '
                         '`pip install rapidocr onnxruntime` (or onnxruntime-directml / '
                         'onnxruntime-gpu to run on a GPU, ~6x faster). Language detection '
                         "still uses Tesseract, so it stays installed either way. 'yomitoku' "
                         'is YomiToku via the ocrmypdf_yomitoku plugin, Japanese and English '
                         'only: measured on 16 pages of Japanese service manuals it read 343 of '
                         '354 hand-checked strings where paddle read 307, at 1.3 s a page '
                         'against 3.6. Install it as requirements-yomitoku.txt describes (a CUDA '
                         'build of torch for an NVIDIA GPU); free for non-commercial use only '
                         '(CC BY-NC-SA 4.0)')
    ap.add_argument('--paddle-dpi', type=int, default=0, metavar='DPI',
                    help='with --ocr-engine paddle: read pages scanned finer than DPI at DPI, '
                         'which is faster; the text layer is still mapped onto the full page. '
                         '0 = native resolution (default, the most accurate). Measured on 600 '
                         'dpi Japanese scans on a GTX 1060: 300 took 12-18 s a page against '
                         '~22 s, Japanese recall 0.805 against 0.819, same 25 of 28 '
                         'hand-checked diagram labels')
    ap.add_argument('--photo-threshold', type=float, default=0.02,
                    help='page kept as image if this fraction of tiles are continuous-tone (default 0.02)')
    ap.add_argument('--photo-dpi', type=int, default=150,
                    help='downsample photo pages to this dpi (0 = keep full render dpi; default 150)')
    ap.add_argument('--jpeg-quality', type=int, default=60, help='JPEG quality for photo pages (default 60)')
    ap.add_argument('--min-savings', type=float, default=0.25,
                    help='keep the compressed file only if it is at least this fraction smaller than '
                         'the original; else keep the original and OCR only (default 0.25)')
    ap.add_argument('--min-compress-mb', type=float, default=MIN_COMPRESS_MB,
                    help=f'do not compress files smaller than this many MB — the win is not worth '
                         f'a lossy re-encode of every page (default {MIN_COMPRESS_MB:g}). They are '
                         f'still checked for OCR and made searchable if they have no text layer; '
                         f'0 = compress everything')
    ap.add_argument('--log', type=Path, nargs='?', const=Path.cwd(), default=None,
                    metavar='PATH',
                    help='write a run report .csv (one row per file, flushed as the run goes). '
                         'Omitted (the default) = NO report file, console only. Bare --log = a '
                         'timestamped report in the CURRENT folder. --log DIR = a timestamped '
                         'report in DIR. --log FILE = exactly that file, as .csv. This one '
                         'file is the whole report, and it is what --retry-failed reads')
    ap.add_argument('--dry-run', action='store_true',
                    help='preview only: classify each pdf (born-digital? scanned?) and project its '
                         'compressed size, report what WOULD happen + projected savings, write NOTHING')
    ap.add_argument('--timeout', type=int, default=600,
                    help='STALL timeout: max seconds a step may make NO progress (no new page '
                         'rendered, no bytes written) before it is treated as hung, killed, and the '
                         'file marked FAILED. This is not a time budget — a slow-but-working file is '
                         'never killed for being big, however long it takes (default 600 = 10 min of '
                         'no progress; 0 disables). Transient crashes are retried automatically.')
    ap.add_argument('--min-free-gb', type=float, default=1.0,
                    help='abort before starting if the destination drive has less than this many GB '
                         'free (default 1.0; 0 disables the check)')
    ap.add_argument('--retry-failed', type=Path, default=None, metavar='REPORT.csv',
                    help='reprocess ONLY the files marked FAILED in a previous run report .csv '
                         '(re-runs them even if a dest exists)')
    ap.add_argument('--from-list', type=Path, default=None, metavar='FILE',
                    help='process the exact list of PDF paths in FILE (one per line; # comments ok), '
                         'each compressed/OCR IN PLACE. For working a specific SUBSET of a huge tree '
                         'without walking the whole thing — plain folder mode already runs one global '
                         'worker pool across every PDF under the tree, so it is NOT folder-limited; '
                         'reach for --from-list only when you want to hand-pick which files to do. '
                         'Ignores the src argument.')
    ap.add_argument('--config', type=Path, default=None,
                    help='TOML config file of default option values (CLI flags override it); if omitted, '
                         './ocrmyworkshopmanual.toml is loaded when present. Keys match long option '
                         'names with dashes as underscores, e.g. dpi = 300, no_ocr = true')
    _apply_config_defaults(ap)
    args = ap.parse_args()

    # The parent opens PDFs too (page counts, hashes, the from-list scan). Install the
    # capture here as well or those warnings reach stderr via logging.lastResort, bare and
    # with nothing to tie them to.
    _install_lib_log_capture()

    err = _validate_numeric_args(args)
    if err:
        print(f'ERROR: {err}', file=sys.stderr); sys.exit(1)

    err = check_tools(want_ocr=not args.no_ocr, ocr_engine=args.ocr_engine)
    if err:
        print(f'ERROR: {err}', file=sys.stderr); sys.exit(1)
    global OCR_ENGINE, PADDLE_DPI
    OCR_ENGINE = args.ocr_engine          # the workers get both through `_init_worker`
    PADDLE_DPI = args.paddle_dpi

    if args.in_place and args.dest:
        print('ERROR: --in-place cannot be combined with --dest', file=sys.stderr); sys.exit(1)
    # Fail HERE, not per-file: a missing optional encoder must not turn into 4,000 rows that
    # quietly did tier 1+2 while the run was asked for tier 3.
    if args.born_digital == 'max' and not _zopfli_available():
        print('ERROR: --born-digital max needs the `zopfli` package (pip install zopfli)',
              file=sys.stderr); sys.exit(1)
    bd = born_digital_options(args.born_digital)
    bd['reencode_jpeg'] = args.reencode_jpeg if bd['lossless'] else 0
    if args.from_list and args.src:
        print('ERROR: pass EITHER a src OR --from-list, not both', file=sys.stderr); sys.exit(1)
    if not args.from_list and not args.src:
        print('ERROR: give a source folder/.pdf, or --from-list FILE', file=sys.stderr); sys.exit(1)

    single_dest = None
    if args.from_list:
        # GLOBAL-POOL mode: an explicit list of PDFs. The job list spans all folders at once,
        # so the single worker pool parallelises across the whole set (not per-folder).
        #
        # WITHOUT --dest each listed file is processed IN PLACE, which is what this mode has
        # always done. WITH --dest the results are written into a mirror tree under it, keyed
        # off the listed paths' common base. That combination used to be accepted and then
        # silently ignored — args.in_place was forced True below and --dest went nowhere.
        # Both are now real choices: in place reclaims the space immediately and leaves no
        # second copy to adopt, --dest keeps a big opportunistic pass non-destructive so you
        # can compare before replacing anything.
        if not args.from_list.exists():
            print(f'ERROR: --from-list file not found: {args.from_list}', file=sys.stderr); sys.exit(1)
        listed = [Path(x.strip()) for x in args.from_list.read_text(encoding='utf-8').splitlines()
                  if x.strip() and not x.strip().startswith('#')]
        pdfs = [p for p in listed if p.suffix.lower() == '.pdf' and p.is_file()]
        if not pdfs:
            print(f'ERROR: no existing .pdf paths in {args.from_list}', file=sys.stderr); sys.exit(1)
        try:
            rel_base = Path(os.path.commonpath([str(p) for p in pdfs]))
        except ValueError:      # paths on different drives -> no common base
            rel_base = pdfs[0].parent
        if args.dest:
            dest_root = args.dest
        else:
            args.in_place = True   # listed files are compressed/OCR'd where they sit
            dest_root = rel_base
        src_root = args.from_list
        miss = len(listed) - len(pdfs)
        print(f'From-list: {len(pdfs)} PDF(s) from {args.from_list.name}'
              + (f'  ({miss} skipped: missing or non-.pdf)' if miss else '')
              + (f'  -> {dest_root}' if args.dest else '  (in place)'))
    else:
        src_root = args.src
        # SINGLE-FILE mode: src is one .pdf. rel_base is its folder so the report shows just
        # the filename; default output is a sibling "<name> (COMPRESSED).pdf".
        if src_root.is_file():
            if src_root.suffix.lower() != '.pdf':
                print(f'ERROR: not a PDF: {src_root}', file=sys.stderr); sys.exit(1)
            rel_base = src_root.parent
            pdfs = [src_root]
            if args.in_place:
                dest_root = rel_base
            elif args.dest:
                single_dest = args.dest if args.dest.suffix.lower() == '.pdf' \
                    else args.dest / src_root.name
                dest_root = single_dest.parent
            else:
                single_dest = src_root.with_name(f'{src_root.stem} (COMPRESSED){src_root.suffix}')
                dest_root = single_dest.parent
        elif src_root.is_dir():
            rel_base = src_root
            pdfs = sorted(p for p in src_root.rglob('*.pdf'))
            dest_root = rel_base if args.in_place else (args.dest or src_root.parent / (src_root.name + ' (COMPRESSED)'))
        else:
            print(f'ERROR: source not found (need a folder or a .pdf file): {src_root}',
                  file=sys.stderr); sys.exit(1)

    # disk-space guard: abort before doing work if the dest drive is nearly full
    if args.min_free_gb and not args.dry_run:
        try:
            probe = dest_root if dest_root.exists() else dest_root.parent
            free_gb = shutil.disk_usage(str(probe)).free / 1e9
            if free_gb < args.min_free_gb:
                print(f'ERROR: only {free_gb:.1f} GB free on the destination drive '
                      f'(< --min-free-gb {args.min_free_gb}); aborting before writing.',
                      file=sys.stderr)
                sys.exit(1)
        except Exception:
            pass

    if args.in_place:
        # overwrite each PDF where it sits; no skip-if-exists (dest == src). Already-optimal
        # files are detected per-file and left untouched by the pipeline, so re-runs are safe.
        jobs = [(str(p), str(p)) for p in pdfs]
        skipped = 0
    elif single_dest is not None:
        jobs = [] if single_dest.exists() else [(str(src_root), str(single_dest))]
        skipped = len(pdfs) - len(jobs)
    elif args.retry_failed:
        if not args.retry_failed.exists():
            print(f'ERROR: --retry-failed report not found: {args.retry_failed}',
                  file=sys.stderr); sys.exit(1)
        want = sorted(set(_read_failed_files(args.retry_failed)))
        jobs, missing, foreign = _retry_jobs(want, src_root, dest_root, args.in_place)
        skipped = len(pdfs) - len(jobs)
        print(f'Retry-failed mode: {len(jobs)} of {len(want)} previously-FAILED file(s) '
              f'from {args.retry_failed.name}')
        if missing:
            print(f'  ({len(missing)} no longer on disk, skipped: {missing[0]}'
                  + (f' +{len(missing) - 1} more' if len(missing) > 1 else '') + ')')
        if foreign:
            # Loud, and never silently retried against this tree: the report names files that
            # are not under `src`, which means one of the two arguments is the wrong one.
            print(f'  WARNING: {len(foreign)} entry/entries are NOT under {src_root} and were '
                  f'skipped — is this report from a different source tree?\n'
                  f'           first: {foreign[0]}', file=sys.stderr)
    else:
        jobs = []
        for src in pdfs:
            dest = dest_root / src.relative_to(rel_base)
            if dest.exists():
                continue
            jobs.append((str(src), str(dest)))
        skipped = len(pdfs) - len(jobs)
    if args.limit:
        jobs = jobs[:args.limit]
    # BIGGEST FIRST. The long pole then starts at t=0 and the small files fill in around it,
    # instead of a single huge manual surfacing at the end and running alone: measured on the
    # 2026-07-31 Mazda run, one 2910-page file was 4h20m of a 4h53m batch, most of it after
    # everything else had finished. Sorted by size with the path as tie-break, so the order is
    # the same on every run over the same tree.
    try:
        jobs.sort(key=lambda sd: (-os.path.getsize(sd[0]), sd[0]))
    except OSError:
        pass       # a file vanishing mid-scan must not stop the run; order is only a heuristic

    print(f'Ghostscript : {GS}')
    print(f'jbig2enc    : {JBIG}')
    print(f'Source      : {src_root}')
    print(f'Dest        : {"IN-PLACE (overwrites source PDFs)" if args.in_place else dest_root}')
    ocr_desc = (f'OCR({args.language}, {args.ocr_engine})' if not args.no_ocr else 'no OCR')
    bd_desc = 'born-digital-safe'
    photo_desc = f'photo>{args.photo_threshold:g}@{args.photo_dpi}dpi'
    bin_desc = f'adaptive(sauvola k={args.sauvola_k:g})'
    print(f'{len(pdfs)} PDFs found, {skipped} already done, {len(jobs)} to process '
          f'@ {args.dpi} dpi, {args.workers} workers, generic mode, {bin_desc}, '
          f'{"despeckle" if not args.no_despeckle else "no despeckle"}, '
          f'{photo_desc}, {ocr_desc}, {bd_desc}, '
          f'{"fix-links" if not args.no_fix_links else "links as-is"}, '
          f'{"clear-metadata, " if args.clear_metadata else ""}'
          f'{"de-watermark" if not args.no_dewatermark else "watermarks as-is"}, '
          f'{"fix-spaces" if not args.no_fix_spaces else "spaces as-is"}, '
          f'{"merge-fonts" if not args.no_merge_fonts else "fonts as-is"}, '
          f'{"fix-orientation" if not (args.no_fix_orientation or args.no_ocr) else "orientation as-is"}'
          f'{", replace-text" if args.replace_text else ""}')
    # The thresholds that decide compress-vs-keep. They used to be recorded only in the
    # report .log header; with the report being a per-file table, the console is where the
    # run's settings live, so print all of them rather than most of them.
    print(f'Thresholds  : min-savings={args.min_savings:g}, '
          f'min-compress={args.min_compress_mb:g} MB, jpeg-q={args.jpeg_quality}, '
          f'descreen={args.photo_descreen:g}, min-size={args.min_size}px, '
          f'stall-timeout={args.timeout}s\n')
    if not jobs:
        print('Nothing to do.'); return
    if args.dry_run:
        print('*** DRY-RUN: previewing only — nothing will be written. ***\n')
    elif args.in_place:
        print('*** IN-PLACE: source PDFs will be OVERWRITTEN with their compressed/OCR '
              'result. Non-PDFs, structure & already-optimal files untouched. A born-digital '
              'PDF is never rasterised, but IS replaced by a verified, optimised copy of '
              f'itself (--born-digital {args.born_digital}; copy to leave it alone). ***\n')

    set_below_normal_priority()
    if not args.dry_run:
        _sweep_stale_scratch()   # reclaim scratch orphaned by earlier killed runs
    t0 = time.time()
    done = fail = kept = 0
    tot_orig = tot_new = 0
    # total input bytes, for the byte-weighted ETA below (0 if none could be read, which the
    # ETA treats as "fall back to counting files")
    bytes_done = 0
    try:
        tot_bytes = sum(os.path.getsize(s) for s, _d in jobs)
    except OSError:
        tot_bytes = 0
    results = []  # accumulated for the run log

    # open the report CSV up front and flush a row per file, so progress is visible
    # live (the same file is rewritten complete and sorted at the end).
    report_csv_path = _report_path(args.log, t0, args.dry_run) if args.log else None
    csv_live = None
    if report_csv_path:
        try:
            report_csv_path.parent.mkdir(parents=True, exist_ok=True)
            csv_live = open(report_csv_path, 'w', newline='', encoding='utf-8')
            csv_live.write(_csv_row(REPORT_COLUMNS))
            csv_live.flush()
        except Exception as ex:
            print(f'(could not open live CSV: {ex})', file=sys.stderr); csv_live = None

    N = len(jobs)
    # Anything the libraries said during the parent's own scanning belongs to no single
    # file; keep it, labelled, instead of discarding or leaking it.
    prescan_warns = _drain_lib_logs('(pre-scan)', args.verbose)
    if prescan_warns:
        n = sum(c for _l, _m, c in prescan_warns)
        _say(f'  ({n} pdf warning(s) while scanning — see the report\'s (pre-scan) row, '
             f'or --verbose)')
    # duplicate check is skipped in dry-run (a preview shouldn't hash every byte)
    dup_check = not args.dry_run
    seen_hash = {}   # content-hash -> first rel seen (for a live console marker)
    interrupted = False
    try:
        # Give each worker a share of the cores for OCR: with fewer files than workers the
        # pool cannot use them, so hand the slack to ocrmypdf instead of idling. `_ocr_jobs`
        # is only the static fallback — the live budget is `_ocr_jobs_now()`, which divides
        # the cores by the files actually IN FLIGHT. That number is the parent's to know, so
        # it is published here and updated as the batch drains; without it the tail of a big
        # run OCR'd on one core while the rest of the machine sat idle.
        _cores = _default_workers()
        _ocr_jobs = max(1, _cores // max(1, min(args.workers, N)))
        _remaining = multiprocessing.Value('i', N)
        # Threads already promised to running render/OCR steps. Per-file budgets are derived
        # independently in each worker, so without a shared tally six of them could each claim
        # the whole machine; `_claim_threads` clamps against this.
        _tokens = multiprocessing.Value('i', 0)
        with cf.ProcessPoolExecutor(max_workers=args.workers,
                                    initializer=_init_worker,
                                    initargs=(_ocr_jobs, _cores, args.workers,
                                              _remaining, _tokens, args.ocr_engine,
                                              args.paddle_dpi,
                                              multiprocessing.Lock())) as ex:
            if args.dry_run:
                futs = {ex.submit(preview_one, s, args.dpi,
                                  not args.no_despeckle, args.min_size,
                                  args.photo_threshold, args.photo_dpi, args.jpeg_quality,
                                  args.min_savings, args.sauvola_k, args.photo_descreen,
                                  ocr=not args.no_ocr, language=args.language,
                                  min_compress_mb=args.min_compress_mb,
                                  lossless=bd['lossless'],
                                  recompress_images=bd['recompress_images'],
                                  dewatermark=not args.no_dewatermark,
                                  fix_spaces=not args.no_fix_spaces,
                                  merge_fonts=not args.no_merge_fonts,
                                  replace_text=args.replace_text,
                                  fix_links=not args.no_fix_links,
                                  verbose=args.verbose): (s, d)
                        for s, d in jobs}
            else:
                futs = {ex.submit(compress_one, s, d, args.dpi,
                                  not args.no_despeckle, args.min_size,
                                  not args.no_ocr, args.language,
                                  args.photo_threshold, args.photo_dpi, args.jpeg_quality,
                                  args.min_savings, args.sauvola_k,
                                  args.photo_descreen,
                                  args.timeout, args.in_place,
                                  min_compress_mb=args.min_compress_mb,
                                  lossless_min_mb=args.born_digital_min_mb,
                                  **bd,
                                  decrypt=not args.no_decrypt,
                                  dewatermark=not args.no_dewatermark,
                                  fix_spaces=not args.no_fix_spaces,
                                  merge_fonts=not args.no_merge_fonts,
                                  fix_orientation=not args.no_fix_orientation,
                                  replace_text=args.replace_text,
                                  fix_links=not args.no_fix_links,
                                  clear_metadata=args.clear_metadata,
                                  verbose=args.verbose): (s, d)
                        for s, d in jobs}
            for i, fut in enumerate(cf.as_completed(futs), 1):
                s, d = futs[fut]
                try:
                    res = fut.result()
                except Exception as ex:
                    # a worker DIED (BrokenProcessPool from OOM / OS-kill / native
                    # segfault) or raised — don't let one dead worker abort the whole
                    # run; mark this file FAILED (original untouched, in-place never
                    # wrote) and carry on. Every still-pending file will land here too,
                    # so the run ends with a complete report you can --retry-failed.
                    try:
                        orig = Path(s).stat().st_size
                    except Exception:
                        orig = 0
                    res = {'src': Path(s).name, 'orig': orig, 'new': 0,
                           'err': f'worker died ({type(ex).__name__}): {str(ex)[:140]}'}
                # `path` is what the report shows and what --retry-failed reads back: a report
                # is read days later, next to other reports, and a bare relative path does not
                # say WHICH tree it came from. `rel` stays for the dest mapping and the console.
                # Publish how many are still outstanding BEFORE anything slow below (the
                # whole-file hash), so a worker picking up the next file — or reaching OCR on
                # one it already has — sees the batch draining as it actually drains.
                try:
                    _remaining.value = N - i
                except Exception:
                    pass
                res['path'] = os.path.abspath(s)
                res['rel'] = os.path.relpath(s, str(rel_base))
                results.append(res)
                dmark = ''
                if dup_check and not res.get('err'):
                    try:
                        res['hash'] = _file_hash(Path(s))
                    except Exception:
                        res['hash'] = None
                    if res.get('hash'):
                        if res['hash'] in seen_hash:
                            res['duplicate_of'] = seen_hash[res['hash']]
                            dmark = f'  [dup of {seen_hash[res["hash"]]}]'
                        else:
                            seen_hash[res['hash']] = res['rel']
                elapsed = time.time() - t0
                # BYTE-weighted, not file-count-weighted. Cost per file spans four orders of
                # magnitude here (0.06 MB to 405 MB), so averaging over files completed makes
                # the estimate collapse as the many small ones fly past: measured on the
                # 2026-07-31 run, "[ETA 1m]" was displayed for over two hours while a single
                # 2910-page manual finished. Falls back to the file count if sizes are
                # unusable, so an unreadable size can never remove the estimate entirely.
                bytes_done += res.get('orig') or 0
                if i < N and elapsed > 0 and bytes_done and tot_bytes > bytes_done:
                    eta = (tot_bytes - bytes_done) * (elapsed / bytes_done)
                elif i < N and elapsed > 0:
                    eta = (N - i) * (elapsed / i)
                else:
                    eta = 0
                eta_str = f'  [ETA {eta/60:.0f}m]' if eta >= 30 else ''
                # A compact marker only: the warnings themselves go to the report (and to
                # the console under --verbose). Printing them here is what made the old
                # output unreadable AND unattributable.
                nw = sum(n for _l, _m, n in res.get('warns') or [])
                wmark = f'  [{nw} pdf warning{"s" if nw != 1 else ""}]' if nw else ''
                if res['err']:
                    fail += 1
                    _say(f'  [{i}/{N}] FAIL {res["src"]}: {res["err"]}{wmark}{dmark}{eta_str}')
                else:
                    done += 1
                    if res.get('kept'):
                        kept += 1
                    tot_orig += res['orig']; tot_new += res['new']
                    pct = res['new'] * 100 // res['orig'] if res['orig'] else 0
                    arrow = f'~{mb(res["new"]):.0f}' if args.dry_run else f'{mb(res["new"]):.0f}'
                    _say(f'  [{i}/{N}] {res["src"][:60]}  '
                         f'{mb(res["orig"]):.0f}->{arrow} MB ({pct}%){res.get("note", "")}'
                         f'{wmark}{dmark}{eta_str}')
                if csv_live:   # flush a row per file so the report survives a hard stop
                    try:
                        csv_live.write(_csv_row(_report_row(res))); csv_live.flush()
                    except Exception:
                        pass
    except KeyboardInterrupt:
        interrupted = True
        _say('\n*** interrupted (Ctrl-C) — finishing up and writing the report for '
             'work done so far; in-place files are each intact (original or complete) ***')
    finally:
        if csv_live:
            try:
                csv_live.close()
            except Exception:
                pass

    dup_sets = _flag_duplicates(results) if dup_check else 0
    dt = time.time() - t0
    verb = 'Previewed' if args.dry_run else 'processed'
    head = 'Interrupted after' if interrupted else 'Done in'
    _say(f'\n{head} {dt/60:.1f} min. {verb} {done} ({done - kept} '
         f'{"would compress" if args.dry_run else "compressed"}, '
         f'{kept} kept original), failed {fail}')
    # WHY the kept ones were kept, and what happened to the text layers — the two
    # questions the old one-line tally left you to open the report to answer.
    # The MB matters as much as the count: on `small size` it is exactly what
    # --min-compress-mb left uncompressed, which is how you tell if the floor is set right.
    why = _reason_tally(results).get('kept original', {})
    if why:
        _say('  kept because: ' + ', '.join(
            f'{n} {reason} ({mb(nbytes):.1f} MB)'
            for reason, (n, nbytes) in sorted(why.items(), key=lambda kv: -kv[1][0])))
    ocrs = Counter(_ocr_label(r) for r in results if _ocr_label(r) and not r.get('err'))
    if ocrs:
        _say('  OCR: ' + ', '.join(f'{n} {state}' for state, n in ocrs.most_common()))
    # Cross-file links, tallied over the run. `left` is reported even when it is the only
    # number, because a folder whose sections link to files filed elsewhere produces nothing
    # but `left` — and that is a finding about the collection's layout, not a silent zero.
    lnk = [r['links'] for r in results if r.get('links')]
    if lnk:
        tot = functools.reduce(pdflinks.add, lnk)
        if tot.converted or tot.unresolved:
            done_word = 'would be rewritten' if args.dry_run else 'rewritten'
            _say(f'  cross-file links: {tot.converted} {done_word} to /URI in '
                 f'{sum(1 for s in lnk if s.converted)} file(s)'
                 + (f' ({tot.named} named destinations resolved to a page)' if tot.named else '')
                 + (f', {tot.clamped} page number(s) clamped into range' if tot.clamped else '')
                 + (f'; {tot.unresolved} left as /GoToR — target not beside the linking file'
                    if tot.unresolved else ''))
    if tot_orig:
        word = 'Projected' if args.dry_run else 'Total'
        saved = 'would save' if args.dry_run else 'saved'
        _say(f'{word}: {mb(tot_orig):.0f} MB -> {mb(tot_new):.0f} MB '
             f'({tot_new*100//tot_orig}% ; {saved} {mb(tot_orig-tot_new):.0f} MB)')
    if fail:
        _say(f'{fail} file(s) FAILED — see the report .csv (filter the `error` column); '
             f're-run them with --retry-failed <report>.csv once the cause is cleared.')
    if dup_sets:
        n_dup_files = sum(1 for r in results if r.get('duplicate_of'))
        _say(f'Duplicates: {n_dup_files} file(s) in {dup_sets} set(s) flagged '
             f'(byte-identical; all still processed — see report)')
    _say('Output: (dry-run — nothing written)' if args.dry_run else
         ('Output: IN-PLACE (source PDFs overwritten)' if args.in_place else f'Output: {dest_root}'))

    if report_csv_path:
        try:
            # the exact path the live CSV was flushed to (resolved before the run); this
            # rewrites it complete and sorted, with duplicates now known
            csv_path = write_run_csv(report_csv_path, results, prescan_warns=prescan_warns)
            _say(f'Report: {csv_path}')
        except Exception as ex:
            _say(f'(could not write run report: {ex})')
    elif fail:
        # A failed run is exactly when the report is wanted, and --retry-failed can only
        # consume a report .csv. Say so once, here, rather than leaving it to be discovered.
        _say('(no report file was written — re-run with --log to keep one, which is also '
             'what --retry-failed reads)')
    if interrupted:
        sys.exit(130)   # conventional exit code for Ctrl-C
    # A FAILED file is the tool keeping the original, which is right -- but a caller that
    # only sees the exit status must hear about it. It used to exit 0 whatever happened:
    # combine_manual.py announced "Done" over a 432-page combined manual that came back
    # byte-identical (no OCR added, 54 pages without text), and a build shipped it.
    if fail:
        sys.exit(1)


if __name__ == '__main__':
    main()
