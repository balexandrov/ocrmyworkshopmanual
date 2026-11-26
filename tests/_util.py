"""Shared helpers for the fixture extractor and the test suite.

Everything here imports the real pipeline module (`ocrmyworkshopmanual`) so the
tests exercise the SAME code paths as production, not a re-implementation.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

# Make the repo-root module importable no matter where pytest is invoked from.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ocrmyworkshopmanual as owm  # noqa: E402

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / 'fixtures'
REPORTS_DIR = TESTS_DIR / 'reports'
MANIFEST = FIXTURES_DIR / 'manifest.json'

# Folder name  ->  the PageType constant classify_page() is expected to return.
TYPE_DIRS = {
    'line': owm.PT_LINE,
    'blank': owm.PT_BLANK,
    'photo_gray': owm.PT_PHOTO_GRAY,
    'photo_color': owm.PT_PHOTO_COLOR,
    'color_line': owm.PT_COLOR_LINE,
}


def tools_missing() -> str | None:
    """Return a human message if a binary the tests need is absent, else None."""
    if not owm.GS:
        return 'Ghostscript not found (owm.GS is None)'
    if not owm.JBIG:
        return 'jbig2enc not found (owm.JBIG is None)'
    return None


def ocr_missing() -> str | None:
    """Return a message if the OCR toolchain is unavailable, else None. Kept separate
    from tools_missing() so tests that actually RUN OCR skip cleanly on a machine
    without Tesseract, instead of failing as if the code were broken."""
    if not owm.TESS:
        return 'Tesseract not found (owm.TESS is None)'
    if not owm.OCRMYPDF:
        return 'ocrmypdf not found'
    return None


def render_page(pdf: Path, page_no: int, dpi: int, out_png: Path) -> bool:
    """Render one page in COLOUR at `dpi`, exactly as the pipeline does: one render at
    source resolution feeds every check, so the tests must classify the same input."""
    subprocess.run(
        [owm.GS, '-sDEVICE=png16m', f'-r{dpi}',
         f'-dFirstPage={page_no}', f'-dLastPage={page_no}',
         '-dNOPAUSE', '-dBATCH', '-dQUIET',
         '-sOutputFile=' + str(out_png), owm.win_long(pdf)],
        capture_output=True)
    return out_png.exists()


def render_gray(pdf: Path, page_no: int, dpi: int, out_png: Path) -> bool:
    """Render one page of `pdf` to a grayscale PNG (used by the binarisation tests)."""
    subprocess.run(
        [owm.GS, '-sDEVICE=pnggray', f'-r{dpi}',
         f'-dFirstPage={page_no}', f'-dLastPage={page_no}',
         '-dNOPAUSE', '-dBATCH', '-dQUIET',
         '-sOutputFile=' + str(out_png), owm.win_long(pdf)],
        capture_output=True)
    return out_png.exists()


def classify(pdf: Path, page_no: int, dpi: int, work: Path,
             photo_thresh: float = 0.02, photo_dpi: int = 150):
    """Render page `page_no` the way the pipeline does — colour, at the page's own source
    resolution — then run the production classify_page() on it. Returns (PageType,
    signals_dict); signals are the cheap measurements the router keys off, recorded so a
    human can sanity-check a fixture's label."""
    pd = owm._page_render_dpi(owm._reader_page(pdf, page_no), dpi)
    png = work / f'g{page_no}.png'
    if not render_page(pdf, page_no, pd, png):
        return None, {}
    g = np.asarray(Image.open(png).convert('L'))
    signals = {
        'ink_frac': round(float((g < 100).mean()), 6),
        'photo_cov': round(owm.photo_coverage(g, pd), 4),
        'render_dpi': pd,
    }
    pc = owm.classify_page(png, page_no, pdf, work, pd, True, photo_thresh, photo_dpi)
    signals['type'] = pc.type
    return pc.type, signals


def load_manifest() -> list[dict]:
    if MANIFEST.exists():
        return json.loads(MANIFEST.read_text(encoding='utf-8'))
    return []


def save_manifest(entries: list[dict]) -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(entries, indent=2), encoding='utf-8')


def fixture_pdfs(page_type: str) -> list[Path]:
    """All extracted single-page fixture PDFs for one type, sorted."""
    d = FIXTURES_DIR / page_type
    return sorted(d.glob('*.pdf')) if d.exists() else []


def workdir(prefix: str = 'owmtest_') -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def make_page_image(path: Path, px=(2550, 3508), label: str = '', dpi: int = 300) -> Path:
    """Write a standalone page IMAGE — not wrapped in a PDF — sized `px`, format from the
    suffix. Returns the path.

    Every other make_* here builds an image only to wrap it and unlink it, but a folder of
    loose scans IS what combine_manual.py takes as input (measured: 1216 .jpg + 30 .tif in one
    real Daihatsu folder), so these tests need the image itself. `px` is the point of the
    helper: a low-resolution rescan of a page (637x877) has to be writable beside its
    high-resolution copy (2550x3508) to exercise the duplicate gate at the ratio really
    observed there. `label` is drawn on the page so a merged result can be identified per
    page rather than merely counted."""
    from PIL import Image, ImageDraw
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new('L', px, 255)
    d = ImageDraw.Draw(im)
    d.rectangle([px[0] // 20, px[1] // 20, px[0] - px[0] // 20, px[1] - px[1] // 20],
                outline=0, width=max(1, px[0] // 200))
    d.text((px[0] // 8, px[1] // 8), label or path.stem, fill=0)
    im.save(path, dpi=(dpi, dpi))
    return path


def make_color_pdf(path: Path, size=(1000, 1400)) -> Path:
    """Make a 1-page BRIGHT-colour PDF (orange bars on white) with NO dark pixels —
    its grayscale luminance is all >= 100. Reproduces the regression where such a
    page was mis-classified BLANK by the dark-pixel-only ink test and destroyed as
    bitonal. Should classify as PT_PHOTO_COLOR."""
    import numpy as np
    import img2pdf
    from PIL import Image
    w, h = size
    a = np.full((h, w, 3), 255, np.uint8)
    a[80:280, 80:920] = (230, 110, 60)      # luminance ~140, saturated orange
    a[360:660, 80:520] = (240, 150, 90)
    a[360:520, 560:900] = (235, 130, 80)
    jpg = path.with_suffix('.jpg')
    Image.fromarray(a).save(jpg, 'JPEG', quality=90, dpi=(200, 200))
    with open(path, 'wb') as f:
        f.write(img2pdf.convert(str(jpg), dpi=200))
    jpg.unlink(missing_ok=True)
    return path


def make_color_line_pdf(path: Path, size=(1000, 1400)) -> Path:
    """Make a flat-colour LINE-ART page (mimics a colour wiring diagram): thin RED /
    GREEN / BLUE 'wires' + black text-like marks on white. Sharp edges, NO continuous
    tone -> photo_coverage stays ~0 (the bitonal gate), yet ~half the ink is genuine
    colour. This is exactly the case that must route to PT_COLOR_LINE (lossless pass-
    through) instead of being binarized to b&w. Saved lossless (PNG -> DeviceRGB)."""
    import numpy as np
    import img2pdf
    from PIL import Image
    w, h = size
    a = np.full((h, w, 3), 255, np.uint8)
    cols = [(220, 20, 20), (20, 150, 20), (30, 30, 220)]
    y, ci = 60, 0
    while y < h - 60:
        a[y:y + 3, 60:w - 60] = cols[ci % 3]          # a coloured horizontal 'wire'
        for x in range(80, w - 80, 40):               # black text-like dashes beneath it
            a[y + 12:y + 20, x:x + 24] = (0, 0, 0)
        y += 48; ci += 1
    for i, x in enumerate(range(120, w - 120, 160)):  # a few vertical coloured wires
        a[80:h - 80, x:x + 3] = cols[i % 3]
    png = path.with_suffix('.png')                     # PNG = lossless, exact colours + sharp
    Image.fromarray(a).save(png, dpi=(200, 200))
    with open(path, 'wb') as f:
        f.write(img2pdf.convert(str(png), dpi=200))
    png.unlink(missing_ok=True)
    return path


def make_scan_pdf(path: Path, npages: int = 3, dpi: int = 300, readable: bool = False) -> Path:
    """Make a multi-page 'scanned' PDF: each page is a grayscale raster of black text on
    white at `dpi` (DeviceGray image, no vector text) — i.e. a high-resolution bitonal
    scan that JBIG2 compresses hugely and whose native DPI can exceed the render floor.

    `readable`: the text must be OCR-able on every platform. Arial is absent on a Linux CI
    runner, and PIL's fallback bitmap font is ~11 px tall whatever the dpi -- Tesseract reads
    nothing of it, so a test that compares OCR text passed on Windows and failed in CI. Pillow's
    built-in scalable font is used then instead."""
    import img2pdf
    from PIL import Image, ImageDraw, ImageFont
    from pypdf import PdfReader, PdfWriter
    wpx, hpx = round(8.5 * dpi), round(11 * dpi)
    try:
        font = ImageFont.truetype('arial.ttf', round(dpi * 0.13))
    except Exception:
        font = ImageFont.load_default(round(dpi * 0.13)) if readable else ImageFont.load_default()
    wr = PdfWriter()
    for i in range(npages):
        im = Image.new('L', (wpx, hpx), 255)
        d = ImageDraw.Draw(im)
        for ln in range(40):
            d.text((round(dpi * 0.5), round(dpi * 0.5) + ln * round(dpi * 0.21)),
                   f'Scan page {i + 1} line {ln}: high-resolution service manual text.',
                   fill=0, font=font)
        pg_png = path.with_name(f'{path.stem}_s{i}.png')
        im.save(pg_png, dpi=(dpi, dpi))
        pg_pdf = path.with_name(f'{path.stem}_s{i}.pdf')
        with open(pg_pdf, 'wb') as f:
            f.write(img2pdf.convert(str(pg_png), dpi=dpi))
        wr.append(str(pg_pdf))
        pg_png.unlink(missing_ok=True)
        pg_pdf.unlink(missing_ok=True)
    with open(path, 'wb') as f:
        wr.write(f)
    return path


STAMP_66 = 'www.WorkshopManuals.co.uk\nPurchased from www.WorkshopManuals.co.uk'
"""The real paywall stamp from Supplement_A.pdf (Mitsubishi Carisma 1996-2000 supplement,
21,273,852 bytes, 256 pages) — exactly 66 chars, the ONLY text on any of its pages, and
enough to make `has_text` call the file searchable when it had no text layer at all."""


def _stamp_ops(lines, size_pts=(25, 12), pos=((103.1, 818.8), (149.3, 81.2))) -> bytes:
    """The content-stream operators a stamping tool really emits for a watermark: one
    self-contained `q … Q` per line, drawn AFTER the page image, orange fill, its own
    ExtGState and font, and the full Tm/Td/Tz/Tw/Tc/TL/Ts operator soup.

    Transcribed from Supplement_A.pdf page 2's 615-byte stream rather than simplified to
    `BT /F1 12 Tf (x) Tj ET`, because the point of the fixture is to exercise the block
    scanner on what real tools produce — nested q/Q, an operand pile between BT and Tj, and
    two separate blocks for what reads as one stamp."""
    out = b''
    for i, ln in enumerate(lines):
        s, (x, y) = size_pts[min(i, len(size_pts) - 1)], pos[min(i, len(pos) - 1)]
        esc = ln.replace('\\', r'\\').replace('(', r'\(').replace(')', r'\)')
        out += (f' q 1.00 0.40 0.00 rg 1 i /RelativeColorimetric ri /NxGS{i} gs BT '
                f'/NxF{i} 1 Tf {s:.6f} 0.000000 0.000000 {s:.6f} {x:.6f} {y:.6f} Tm '
                f'0 Tw 0 Tc 100 Tz 0 TL 0 Ts 0.000000 0.227997 Td '
                f'({esc}) Tj ET Q \n').encode('latin1')
    return out


def _sub_dict(parent, key):
    """`parent[key]`, creating an empty dictionary there first if it is missing. pikepdf's
    Dictionary has no setdefault, and a page built by img2pdf has no /Font at all."""
    import pikepdf
    if key not in parent:
        parent[key] = pikepdf.Dictionary()
    return parent[key]


def _add_font(pdf, res, name: str, base: str = '/Helvetica'):
    """Register a simple Type1 font under `name` in a page's /Resources."""
    import pikepdf
    _sub_dict(res, '/Font')[name] = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name('/Font'), Subtype=pikepdf.Name('/Type1'),
        BaseFont=pikepdf.Name(base)))


def _append_page_ops(path: Path, ops: bytes, nfonts: int = 2) -> Path:
    """Append `ops` to every page's content stream, adding the `/NxF*` Helvetica-Bold fonts
    and `/NxGS*` ExtGStates they reference. Rewrites `path` in place."""
    import pikepdf
    with pikepdf.open(str(path), allow_overwriting_input=True) as pdf:
        for page in pdf.pages:
            res = _sub_dict(page.obj, '/Resources')
            gs = _sub_dict(res, '/ExtGState')
            for i in range(nfonts):
                _add_font(pdf, res, f'/NxF{i}', '/Helvetica-Bold')
                gs[f'/NxGS{i}'] = pdf.make_indirect(pikepdf.Dictionary(
                    Type=pikepdf.Name('/ExtGState'), ca=1, CA=1))
            page.contents_add(pikepdf.Stream(pdf, ops), prepend=False)
        pdf.save()
    return path


def make_stamped_scan_pdf(path: Path, npages: int = 6, dpi: int = 200,
                          stamp: str = STAMP_66) -> Path:
    """A scan with a paywall stamp on every page and NO other text — the measured file's
    shape, and the regression this whole feature exists for.

    Deliberately built from `make_scan_pdf`'s raster (so `_largest_image_dpi` reads a real
    scan) with the stamp appended AFTER the image draw, which is where a stamping tool puts
    it and therefore the one position `_stream_visible_text` counts as visible."""
    from pypdf import PdfReader
    lines = stamp.split('\n')
    # `make_scan_pdf`'s raster carries readable WORDS as pixels, so OCR has something real to
    # find — without that, a test asserting "a text layer was added" cannot tell a broken
    # gate from an empty page. None of it is extractable, so the stamp is still provably the
    # only TEXT in the file, which is what the assertion below pins.
    make_scan_pdf(path, npages=npages, dpi=dpi)
    _append_page_ops(path, _stamp_ops(lines), nfonts=len(lines))
    got = (PdfReader(str(path)).pages[0].extract_text() or '').strip()
    assert len(got) == len(stamp), f'fixture must reproduce the stamp exactly: {got!r}'
    return path


def make_stamped_body_over_scan_pdf(path: Path, npages: int = 6, dpi: int = 200,
                                    stamp: str = 'CONFIDENTIAL - DO NOT COPY') -> Path:
    """A full-page scan carrying BOTH a repeated stamp AND real per-page vector type.

    The nasty case: the stamp line IS boilerplate, but the page still has publisher text
    that rasterising would destroy, so the page must keep counting as real text. This is
    what stops the discount from weakening the born-digital protection."""
    lines = [stamp]
    make_scan_pdf(path, npages=npages, dpi=dpi)
    from pypdf import PdfReader
    import pikepdf
    ops = _stamp_ops(lines)
    with pikepdf.open(str(path), allow_overwriting_input=True) as pdf:
        for k, page in enumerate(pdf.pages):
            body = (' q BT /NxF9 11 Tf 1 0 0 1 60 600 Tm ' +
                    ' '.join(f'(Page {k + 1} paragraph {j}: torque the bolt to '
                             f'{40 + j} Nm and inspect the seal for wear.) Tj 0 -14 Td'
                             for j in range(9)) + ' ET Q \n').encode('latin1')
            _add_font(pdf, _sub_dict(page.obj, '/Resources'), '/NxF9')
            page.contents_add(pikepdf.Stream(pdf, body), prepend=False)
        pdf.save()
    _append_page_ops(path, ops, nfonts=len(lines))
    t = (PdfReader(str(path)).pages[0].extract_text() or '')
    assert 'torque' in t and stamp in t, f'fixture broken: {t[:200]!r}'
    return path


def make_ocr_layer_pdf(path: Path, npages: int = 4, dpi: int = 200) -> Path:
    """A scan plus a genuine per-page-DIFFERENT invisible (mode 3) OCR layer — the file
    that must keep reporting `kept existing`, because its layer really is a text layer."""
    import pikepdf
    from pypdf import PdfReader
    make_scan_pdf(path, npages=npages, dpi=dpi)
    with pikepdf.open(str(path), allow_overwriting_input=True) as pdf:
        for k, page in enumerate(pdf.pages):
            ops = (' q BT 3 Tr /NxF8 11 Tf 1 0 0 1 60 700 Tm ' +
                   ' '.join(f'(Section {k + 1}.{j} removal and installation of the '
                            f'number {k * 10 + j} component) Tj 0 -13 Td'
                            for j in range(8)) + ' ET Q \n').encode('latin1')
            _add_font(pdf, _sub_dict(page.obj, '/Resources'), '/NxF8')
            page.contents_add(pikepdf.Stream(pdf, ops), prepend=False)
        pdf.save()
    t = (PdfReader(str(path)).pages[0].extract_text() or '')
    assert 'removal' in t, f'fixture broken: {t[:200]!r}'
    return path


def make_engine_layer_pdf(path: Path, npages: int = 4, dpi: int = 200,
                          line=lambda k, j: f'Circuit {k + 1}.{j} harness connector '
                                            f'pin {k * 10 + j} to ground') -> Path:
    """A scan made searchable by a desktop OCR engine, in the shape ABBYY FineReader writes:
    the page stream is `q /Fg Do Q` — the scan wrapped in an image-only Form XObject — then
    ONE BT..ET that sets `3 Tr` once and places each line with its own Tf/Tm.

    Measured on a 138-page ABBYY-made Japanese manual: 137 pages have exactly this stream,
    and the Form holds nothing but `q 558 0 0 756 0 0 cm /Im0 Do Q`. The wrapper is the part
    `make_ocr_layer_pdf` lacks, and it matters: a Form on the page is also where publisher
    TEXT hides (see `make_form_wrapped_pdf`), so an image-only one must not be mistaken for it.
    `line(k, j)` is the text of line j on page k."""
    import pikepdf
    make_scan_pdf(path, npages=npages, dpi=dpi)
    with pikepdf.open(str(path), allow_overwriting_input=True) as pdf:
        for k, page in enumerate(pdf.pages):
            mb = [float(v) for v in page.mediabox]
            res = page.obj.Resources
            (iname, img), = list(res.XObject.items())
            form = pikepdf.Stream(pdf, f'q {mb[2]:g} 0 0 {mb[3]:g} 0 0 cm {iname} Do Q '
                                  .encode())
            form.Type, form.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
            form.BBox = pikepdf.Array(mb)
            form.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary({iname: img}))
            res.XObject = pikepdf.Dictionary(Fg=pdf.make_indirect(form))
            _add_font(pdf, res, '/F1')
            txt = ''.join(f'/F1 11 Tf 1 0 0 1 60 {700 - 13 * j} Tm ({line(k, j)}) Tj '
                          for j in range(8))
            page.Contents = pikepdf.Stream(pdf, f'q /Fg Do Q BT 3 Tr {txt}ET '.encode())
        pdf.save()
    from pypdf import PdfReader
    t = PdfReader(str(path)).pages[0].extract_text() or ''
    assert line(0, 0) in t, f'fixture broken: {t[:200]!r}'
    return path


def make_born_digital_pdf(path: Path, npages: int = 3, lines_per_page: int = 25,
                          header: str = None) -> Path:
    """Hand-build a valid born-digital PDF: vector Helvetica text, NO raster images.
    Used to test the born-digital safety check (looks_born_digital / copy-through).
    Kept dependency-free (no reportlab) by writing objects + a correct xref by hand.

    `header` prepends its lines to page 1's text, which is how a browser print-to-PDF
    capture records the source URL it came from — the signal `docid_key` reads to recover a
    printed-from-the-web manual's real page order."""
    objs, font_id, nid = {}, 3, 4
    content_ids, page_ids = [], []
    for _ in range(npages):
        content_ids.append(nid); nid += 1
        page_ids.append(nid); nid += 1

    objs[1] = b'<< /Type /Catalog /Pages 2 0 R >>'
    kids = ' '.join(f'{p} 0 R' for p in page_ids)
    objs[2] = f'<< /Type /Pages /Kids [{kids}] /Count {npages} >>'.encode()
    objs[font_id] = b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>'
    for i in range(npages):
        parts = [f'BT /F1 18 Tf 72 740 Td (Born-digital vector page {i + 1}) Tj ET']
        y = 700
        if header and i == 0:
            for line in header.splitlines():
                # escape the PDF string delimiters so a URL with () or \\ stays valid
                esc = line.replace('\\', r'\\').replace('(', r'\(').replace(')', r'\)')
                parts.append(f'BT /F1 8 Tf 72 {y} Td ({esc}) Tj ET')
                y -= 12
        for j in range(lines_per_page):
            parts.append(f'BT /F1 11 Tf 72 {y} Td (Line {j + 1}: selectable vector text, '
                         f'no raster images at all.) Tj ET')
            y -= 20
        c = '\n'.join(parts).encode('latin-1')
        objs[content_ids[i]] = b'<< /Length %d >>\nstream\n' % len(c) + c + b'\nendstream'
        objs[page_ids[i]] = (
            f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
            f'/Resources << /Font << /F1 {font_id} 0 R >> >> '
            f'/Contents {content_ids[i]} 0 R >>').encode()

    buf = b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'
    offsets = {}
    for oid in sorted(objs):
        offsets[oid] = len(buf)
        buf += f'{oid} 0 obj\n'.encode() + objs[oid] + b'\nendobj\n'
    xref_pos = len(buf)
    maxid = max(objs)
    buf += f'xref\n0 {maxid + 1}\n'.encode() + b'0000000000 65535 f \n'
    for oid in range(1, maxid + 1):
        buf += f'{offsets[oid]:010d} 00000 n \n'.encode()
    buf += f'trailer\n<< /Size {maxid + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf)
    return path


def make_form_wrapped_pdf(path: Path, with_text: bool = True, img_px: int = 1200) -> Path:
    """A page whose content stream ONLY invokes a Form XObject — everything real (a big
    raster, and optionally VISIBLE vector text) lives inside the form.

    Real producers do this: measured on iText-produced Subaru manuals whose page stream is
    27 bytes, `q /Xf1 Do Q`, with all 42 text ops and every image nested one level down.
    Inspecting only the page stream saw no text and let publisher type be rasterised.
    `with_text=False` gives the opposite case — a genuine image-only wrapped scan, which
    must still be recognised as compressible."""
    import zlib

    import pikepdf
    from PIL import Image
    pdf = pikepdf.Pdf.new()
    im = Image.new('L', (img_px, round(img_px * 11 / 8.5)), 255)
    img = pikepdf.Stream(pdf, zlib.compress(im.tobytes()))
    img.Type, img.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    img.Width, img.Height = im.width, im.height
    img.ColorSpace, img.BitsPerComponent = pikepdf.Name.DeviceGray, 8
    img.Filter = pikepdf.Name.FlateDecode
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica, Encoding=pikepdf.Name.WinAnsiEncoding))
    body = b'q 612 0 0 792 0 0 cm /Im0 Do Q\n'
    if with_text:
        for k, y in enumerate((700, 680, 660)):
            body += (b'BT /F1 12 Tf 40 ' + str(y).encode() + b' Td ('
                     + f'Publisher vector text line {k}, real visible type not an OCR layer. '
                       .encode() + b')Tj ET\n')
    form = pikepdf.Stream(pdf, body)
    form.Type, form.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
    form.BBox = pikepdf.Array([0, 0, 612, 792])
    form.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=img),
                                        Font=pikepdf.Dictionary(F1=font))
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Contents = pikepdf.Stream(pdf, b'q /Xf1 Do Q\n')
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Xf1=form))
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.save(str(path))
    return path


def make_acroform_array_contents_pdf(path: Path, npages: int = 2, widget: bool = True,
                                     nbookmarks: int = 3, img_px: int = 900) -> Path:
    """A 1-bit scan shaped like the Nissan R50/R51 `fwd.pdf` that broke three guards at once:

      * every page's /Contents is an ARRAY of two streams, not a single stream (legal, and
        the graft's `read_bytes()` raised 'operation for stream attempted on object of
        type array' on it, aborting the graft and with it every link and bookmark);
      * the page raster is ALREADY 1-bit, while the only colour on the page lives in an
        AcroForm /Widget appearance stream — so a colour-classified page is legitimately
        1-bit in the output and the binarisation guard cried damage;
      * a fillable form makes ocrmypdf refuse --redo-ocr outright.

    Bookmarks point at OTHER FILES (/URI to a sibling PDF), like a real manual's
    inter-file TOC, so nothing can 'preserve' them by renumbering pages."""
    import zlib

    import pikepdf
    pdf = pikepdf.Pdf.new()
    h = round(img_px * 11 / 8.5)
    # a 1-bit image: mostly white with a few black rows, packed 8 pixels per byte
    row = bytes([0xFF] * ((img_px + 7) // 8))
    dark = bytes([0x00] * len(row))
    raw = b''.join(dark if 100 < y < 140 else row for y in range(h))
    img = pikepdf.Stream(pdf, zlib.compress(raw))
    img.Type, img.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    img.Width, img.Height = img_px, h
    img.ColorSpace, img.BitsPerComponent = pikepdf.Name.DeviceGray, 1
    img.Filter = pikepdf.Name.FlateDecode
    img = pdf.make_indirect(img)
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica, Encoding=pikepdf.Name.WinAnsiEncoding))
    for _i in range(npages):
        page = pdf.add_blank_page(page_size=(612, 792))
        # the defining detail: /Contents as an ARRAY of two streams
        page.Contents = pikepdf.Array([
            pdf.make_indirect(pikepdf.Stream(pdf, b'q 612 0 0 792 0 0 cm /Im0 Do Q\n')),
            pdf.make_indirect(pikepdf.Stream(pdf, b'BT /F1 9 Tf 300 12 Td (7)Tj ET\n')),
        ])
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=img),
                                            Font=pikepdf.Dictionary(F1=font))
    if widget:
        # BLUE text in a widget appearance stream: real colour the 1-bit raster cannot hold
        ap = pikepdf.Stream(pdf, b'0 0 1 rg BT /F1 24 Tf 4 40 Td '
                                 b'(NOTE: see supplement manual)Tj ET\n')
        ap.Type, ap.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        ap.BBox = pikepdf.Array([0, 0, 340, 90])
        ap.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        w = pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget, FT=pikepdf.Name.Btn,
            T='note', Rect=pikepdf.Array([60, 400, 400, 490]),
            F=4, AP=pikepdf.Dictionary(N=ap)))
        pdf.pages[0].Annots = pikepdf.Array([w])
        pdf.Root.AcroForm = pikepdf.Dictionary(
            Fields=pikepdf.Array([w]), DA=pikepdf.String('/Helv 0 Tf 0 g'),
            DR=pikepdf.Dictionary(Font=pikepdf.Dictionary(Helv=font)))
    if nbookmarks:
        items = [pdf.make_indirect(pikepdf.Dictionary(
            Title=f'Section {k}',
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, Type=pikepdf.Name.Action,
                                 URI=pikepdf.String(f'sec{k}.pdf#page=1'))))
            for k in range(nbookmarks)]
        for k, it in enumerate(items):
            if k:
                it.Prev = items[k - 1]
            if k + 1 < len(items):
                it.Next = items[k + 1]
        pdf.Root.Outlines = pikepdf.Dictionary(
            Type=pikepdf.Name.Outlines, Count=len(items),
            First=items[0], Last=items[-1])
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.save(str(path))
    return path


def encrypt_pdf_in_place(path: Path, owner: str = 'owner', user: str = '',
                         allow_extract: bool = False, R: int = 3) -> Path:
    """Re-save `path` encrypted the way the real publications are: RC4 with an EMPTY user
    password and owner permission flags. `user=''` is what makes it openable-but-restricted
    — nothing is actually protected, the flags only withhold extraction/accessibility.

    `R` picks the revision, and BOTH real ones matter. Measured by probing one file per
    folder across two brands (2,393 folders, 15 encrypted): 14 were **R2/V1 (RC4-40)** and
    only 1 was R3/V2, so R2 is the common case in this archive, not the exotic one. Both
    are covered by the tests because they are different code paths in qpdf."""
    import pikepdf
    tmp = path.with_suffix('.enc.pdf')
    with pikepdf.open(str(path)) as pdf:
        # metadata=False is REQUIRED at R=3: qpdf refuses to encrypt metadata below R4
        # ("Cannot encrypt metadata when R < 4"), and the real files are R3 too.
        pdf.save(str(tmp), encryption=pikepdf.Encryption(
            owner=owner, user=user, R=R, aes=False, metadata=False,
            allow=pikepdf.Permissions(extract=allow_extract, accessibility=False)))
    tmp.replace(path)
    return path


def make_mrc_pdf(path: Path, npages: int = 2, img_px: int = 600) -> Path:
    """A page shaped like a real MRC scan: 8-bit DCT tiles PLUS a 1-bit mask on the SAME
    page, so its bit depths are {8, 1}.

    That mix is the whole point. A guard asking "is there a 1-bit image on this page"
    cannot tell an MRC page apart from a colour page someone binarised, and these are the
    files scanners like the 2008 OpticBook produce -- measured on Nissan 300ZX manuals,
    where a passed-through MRC mask was reported as the tool's own damage."""
    import zlib

    import pikepdf
    from PIL import Image
    pdf = pikepdf.Pdf.new()
    h = round(img_px * 11 / 8.5)

    # the 1-bit mask, packed 8 pixels per byte
    row = bytes([0xFF] * ((img_px + 7) // 8))
    dark = bytes([0x00] * len(row))
    mask = pikepdf.Stream(pdf, zlib.compress(
        b''.join(dark if 40 < y < 80 else row for y in range(h))))
    mask.Type, mask.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    mask.Width, mask.Height = img_px, h
    mask.ColorSpace, mask.BitsPerComponent = pikepdf.Name.DeviceGray, 1
    mask.Filter = pikepdf.Name.FlateDecode
    mask = pdf.make_indirect(mask)

    # an 8-bit colour tile, JPEG-compressed like a real MRC background
    import io as _io
    buf = _io.BytesIO()
    Image.new('RGB', (img_px // 2, h // 4), (200, 60, 40)).save(buf, 'JPEG', quality=60)
    tile = pikepdf.Stream(pdf, buf.getvalue())
    tile.Type, tile.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    tile.Width, tile.Height = img_px // 2, h // 4
    tile.ColorSpace, tile.BitsPerComponent = pikepdf.Name.DeviceRGB, 8
    tile.Filter = pikepdf.Name.DCTDecode
    tile = pdf.make_indirect(tile)

    for _i in range(npages):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Contents = pikepdf.Stream(pdf, (
            b'q 612 0 0 792 0 0 cm /Msk Do Q\n'          # the bilevel mask, full page
            b'q 300 0 0 190 20 300 cm /Tile Do Q\n'))    # an 8-bit tile over it
        page.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Msk=mask, Tile=tile))
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.save(str(path))
    return path


def make_striped_scan_pdf(path: Path, dpi: int = 300, strips: int = 10,
                          page_in=(8.5, 11.0)) -> Path:
    """A scan stored as N FULL-WIDTH horizontal strips instead of one page-sized image.

    Real producers do this (measured: a Nissan manual page held 68 strips of 4961x105 px at
    600 dpi). It matters because the 'effective dpi' of the largest single image, taken over
    the whole page area, under-reads such a page by sqrt(N) — 73 dpi against a true 604 —
    which then suppresses the native-resolution render and reduces the page, breaking
    hairlines."""
    import zlib

    import pikepdf
    w_px = round(page_in[0] * dpi)
    h_px = round(page_in[1] * dpi)
    strip_h = h_px // strips
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(page_in[0] * 72, page_in[1] * 72))
    xobj, content = pikepdf.Dictionary(), []
    row = bytes([0xFF]) * ((w_px + 7) // 8)            # all-white 1-bit row
    for i in range(strips):
        img = pikepdf.Stream(pdf, zlib.compress(row * strip_h))
        img.Type, img.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        img.Width, img.Height = w_px, strip_h
        img.ColorSpace, img.BitsPerComponent = pikepdf.Name.DeviceGray, 1
        img.Filter = pikepdf.Name.FlateDecode
        xobj[f'/Im{i}'] = img
        y = page_in[1] * 72 * (strips - 1 - i) / strips
        content.append(f'q {page_in[0]*72:.2f} 0 0 {page_in[1]*72/strips:.2f} 0 {y:.2f} cm '
                       f'/Im{i} Do Q')
    page.Resources = pikepdf.Dictionary(XObject=xobj)
    page.Contents = pikepdf.Stream(pdf, ('\n'.join(content) + '\n').encode())
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.save(str(path))
    return path


def make_linked_toc_pdf(path: Path, npages: int = 4, dpi: int = 200) -> Path:
    """A scanned PDF with a vector Table of Contents page whose entries are INTERNAL links.

    This is the case no real corpus file can cover: every archive file that carries links is
    born-digital, so it is copied untouched and the compress path never sees one. Here the TOC
    page is vector (passed through) while the scanned pages are recompressed, so the links live
    on a page that survives untouched and point at pages whose content IS replaced — which is
    exactly what a rebuild-from-rendered-pages destroys (measured: 5 of 249 links kept on one
    manual, all 248 bookmarks lost on another).

    Internal `/GoTo` destinations only, deliberately: a `/URI` is a self-contained string that
    survives anything, so it proves nothing about the graft. A `/GoTo` points at a page OBJECT.
    Two bookmarks are added as well. Returns the path; the TOC is page 1 and links target
    pages 2..npages+1 in order."""
    import pikepdf
    scan = make_scan_pdf(path.with_name(path.stem + '_scan.pdf'), npages=npages, dpi=dpi)
    pdf = pikepdf.open(str(scan))
    n = len(pdf.pages)
    mb = [float(x) for x in pdf.pages[0].obj['/MediaBox']]
    W, H = mb[2] - mb[0], mb[3] - mb[1]
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica, Encoding=pikepdf.Name.WinAnsiEncoding))
    ops, rects = [f'BT /F1 16 Tf 70 {H-55:.1f} Td (TABLE OF CONTENTS) Tj ET'], []
    for i in range(n):
        y = H - 90 - i * 20.0
        ops.append(f'BT /F1 11 Tf 70 {y:.1f} Td (Page {i + 1}) Tj ET')
        rects.append((68, y - 3, W - 70, y + 12))
    toc = pdf.add_blank_page(page_size=(W, H))
    toc.obj['/Contents'] = pdf.make_stream(('\n'.join(ops) + '\n').encode())
    toc.obj['/Resources'] = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    annots = pikepdf.Array()
    for i, (x0, y0, x1, y1) in enumerate(rects):
        annots.append(pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link,
            Rect=pikepdf.Array([x0, y0, x1, y1]), Border=pikepdf.Array([0, 0, 0]),
            A=pikepdf.Dictionary(S=pikepdf.Name.GoTo,
                                 D=pikepdf.Array([pdf.pages[i].obj, pikepdf.Name.Fit])))))
    toc.obj['/Annots'] = annots
    with pdf.open_outline() as ol:
        ol.root.append(pikepdf.OutlineItem('Front', 0))
        ol.root.append(pikepdf.OutlineItem('Body', 1))
    pdf.pages.remove(p=len(pdf.pages))          # unhook from the end...
    pdf.pages.insert(0, toc)                    # ...and make it page 1
    pdf.save(str(path))
    pdf.close()
    scan.unlink(missing_ok=True)
    return path


def link_report(pdf: Path) -> dict:
    """Counts AND destination resolution for a PDF's links, plus bookmarks and image filters.

    Resolution is the point: a link object can survive with a dangling target, and any
    count-only check would call that success — the same blindness that let a dropped Form
    XObject through elsewhere in this codebase. `goto_targets` is the 0-based page index each
    TOC link actually resolves to, so a test can assert the ORDER, not just the number."""
    from pypdf import PdfReader
    r = PdfReader(str(pdf))
    pages = r.pages
    idx = {id(p.indirect_reference.get_object()): i for i, p in enumerate(pages)}
    goto = uri = unresolved = 0
    targets = []
    for pg in pages:
        for a in (pg.get('/Annots') or []):
            o = a.get_object()
            if o.get('/Subtype') != '/Link':
                continue
            act = o.get('/A')
            kind = str(act.get_object().get('/S')) if act else ''
            if kind == '/URI':
                uri += 1
                continue
            if kind != '/GoTo':
                continue
            goto += 1
            try:
                targets.append(idx.get(id(act.get_object()['/D'][0].get_object()), -1))
            except Exception:
                unresolved += 1

    def cnt(items):
        n = 0
        for it in items:
            n += cnt(it) if isinstance(it, list) else 1
        return n
    try:
        bookmarks = cnt(r.outline)
    except Exception:
        bookmarks = 0

    def filters(i):
        xo = pages[i].get('/Resources', {}).get('/XObject')
        if not xo:
            return []
        xo = xo.get_object()
        return [str(xo[k].get_object().get('/Filter')) for k in xo
                if str(xo[k].get_object().get('/Subtype')) == '/Image']
    return dict(pages=len(pages), goto=goto, uri=uri, unresolved=unresolved,
                goto_targets=targets, bookmarks=bookmarks,
                toc_filters=filters(0), last_filters=filters(len(pages) - 1))


def make_gotor_manual(folder: Path) -> Path:
    """A miniature multi-file manual carrying every cross-file link shape that matters.

    Reproduces the SHAPE of the real thing rather than shipping a private file. Written to
    `folder`; returns the contents file. What each link is for:

      1. `/GoToR SEC.pdf` with `/D [1 ...]`  — wrong CASE (the file is `sec.pdf`) and a
         0-based remote page index, so the URL must say `sec.pdf#page=2`
      2. `/Launch Fwd.PDF`                   — no destination at all, and again miscased
      3. `/GoToR sec.pdf` with `/D (ANCHOR)` — a symbolic destination that only the TARGET's
         name tree can resolve (to page 3)
      4. `/GoToR sec.pdf` with `/D [99 ...]` — past the end of a 4-page file; must clamp
      5. `/GoToR GI.pdf`                     — the file is `gi-general_information.pdf`
      6. `/GoToR nowhere.pdf`                — resolves to nothing; must stay /GoToR
      7. `/GoTo` (internal) and 8. `/URI`    — already work in a browser; must be untouched
      9. a `null` in the `/Annots` array     — one of these once cost a whole file its links

    Plus a bookmark whose action is `/GoToR SEC.pdf`: links live in the outline tree as well
    as on the page, and a fix that misses the menu leaves it dead beside a working page.
    """
    import pikepdf
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)

    def blank(path: Path, pages: int, anchor_page: int = 0) -> Path:
        pdf = pikepdf.Pdf.new()
        for _ in range(pages):
            pdf.add_blank_page(page_size=(300, 400))
        if anchor_page:
            # /Names /Dests, the modern name tree: one leaf holding ANCHOR -> that page
            pdf.Root.Names = pdf.make_indirect(pikepdf.Dictionary(
                Dests=pikepdf.Dictionary(Names=pikepdf.Array([
                    pikepdf.String('ANCHOR'),
                    pikepdf.Array([pdf.pages[anchor_page - 1].obj, pikepdf.Name.Fit])]))))
        pdf.save(str(path))
        pdf.close()
        return path

    blank(folder / 'sec.pdf', 4, anchor_page=3)
    blank(folder / 'fwd.pdf', 1)
    blank(folder / 'gi-general_information.pdf', 2)

    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(300, 400))
    pdf.add_blank_page(page_size=(300, 400))        # an internal /GoTo needs somewhere to go

    def remote(name, dest=None, kind='/GoToR'):
        d = pikepdf.Dictionary(Type=pikepdf.Name.Action, S=pikepdf.Name(kind),
                               F=pikepdf.Dictionary(Type=pikepdf.Name.Filespec,
                                                    F=pikepdf.String(name)))
        if dest is not None:
            d['/D'] = dest
        return d

    def link(action, y=10.0):
        return pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link,
            Rect=pikepdf.Array([10, y, 200, y + 12]), A=action))

    actions = [
        remote('SEC.pdf', pikepdf.Array([1, pikepdf.Name.FitH, 700])),
        remote('Fwd.PDF', kind='/Launch'),
        remote('sec.pdf', pikepdf.String('ANCHOR')),
        remote('sec.pdf', pikepdf.Array([99, pikepdf.Name.FitH, 700])),
        remote('GI.pdf'),
        remote('nowhere.pdf'),
        pikepdf.Dictionary(Type=pikepdf.Name.Action, S=pikepdf.Name.GoTo,
                           D=pikepdf.Array([pdf.pages[1].obj, pikepdf.Name.Fit])),
        pikepdf.Dictionary(Type=pikepdf.Name.Action, S=pikepdf.Name.URI,
                           URI=pikepdf.String('https://example.invalid/already')),
    ]
    annots = pikepdf.Array([link(a, 10.0 + 20 * i) for i, a in enumerate(actions)])
    annots.append(None)                              # the null that used to abandon the file
    page.obj['/Annots'] = annots

    item = pdf.make_indirect(pikepdf.Dictionary(
        Title=pikepdf.String('Section'), A=remote('SEC.pdf')))
    outlines = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Outlines, First=item, Last=item, Count=1))
    item['/Parent'] = outlines
    pdf.Root.Outlines = outlines

    out = folder / 'contents.pdf'
    pdf.save(str(out))
    pdf.close()
    return out


def make_rotated_stamped_pdf(path: Path, npages: int = 4, rotate: int = 270,
                             stamp: str = 'GETtheMANUALS.org') -> Path:
    """A manual whose pages are /Rotate'd, with the stamp in the margin THE READER SEES.

    The shape of a 346-page JK body-repair manual: MediaBox 612x792, every page
    /Rotate 270 (some spelled -90), and the stamp drawn from a Form XObject at content
    (13.3, 473.8) — 60% of the way up the content box, so a band test done in content
    coordinates finds nothing, while the reader sees it 2% up the bottom of the paper.

    `rotate=0` gives the control: the same operators on an unrotated page really are in
    mid-page, and must NOT be detected.
    """
    import pikepdf
    pdf = pikepdf.Pdf.new()
    for k in range(npages):
        page = pdf.add_blank_page(page_size=(612, 792))
        if rotate:
            # alternating 270 / -90: the real file spells one rotation both ways
            page.obj['/Rotate'] = rotate if k % 2 == 0 else rotate - 360
        res = _sub_dict(page.obj, '/Resources')
        _add_font(pdf, res, '/NxF0')
        body = (f' q BT /NxF0 11 Tf 1 0 0 1 200 300 Tm '
                f'(Section {k + 1}: torque the bolt to {40 + k} Nm.) Tj ET Q\n'
                ).encode('latin1')
        page.contents_add(pikepdf.Stream(pdf, body), prepend=False)

        form = pdf.make_indirect(pikepdf.Stream(pdf, (
            f' q BT /NxF0 8 Tf 0 1 -1 0 13.3 473.8 Tm ({stamp}) Tj ET Q\n'
        ).encode('latin1')))
        form['/Type'] = pikepdf.Name('/XObject')
        form['/Subtype'] = pikepdf.Name('/Form')
        form['/BBox'] = pikepdf.Array([0, 0, 612, 792])
        fres = _sub_dict(form, '/Resources')
        _add_font(pdf, fres, '/NxF0')
        _sub_dict(res, '/XObject')['/NxWm'] = form
        page.contents_add(pikepdf.Stream(pdf, b' q /NxWm Do Q\n'), prepend=False)
    pdf.save(str(path))
    pdf.close()
    return path
