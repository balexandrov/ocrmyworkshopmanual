"""A source text layer that never read its own pages is not text this run can lose.

Measured on a 44-page 1985 body shop manual scanned upside down and stored with /Rotate 180: the
scanner's OCR read the stored image, so its layer says "JeduInq aql lo acepns" for "surface of the
bumper". A correct Tesseract layer scored word recall 0.00 against it, and the file was FAILED,
original kept, unsearchable. The audit now reads the source pages afresh before failing on recall,
and lets the file through only when the old layer does not match what the pages show AND the new
one does -- so a real loss is still caught.
"""
from collections import Counter

import pikepdf
import pytest
from pypdf import PdfReader

import _util as U

owm = U.owm
_missing = U.tools_missing()
_no_ocr = U.ocr_missing()



def _shown(npages=1):
    return Counter(owm._words(' '.join(
        f'Scan page {i + 1} line {ln}: high-resolution service manual text.'
        for i in range(npages) for ln in range(40))))


def _gibberish(npages=1):
    return Counter(owm._words(' '.join(
        'lenuew ecivres uoitulosar-hgih ecaf' for _ in range(40 * npages))))


@pytest.mark.skipif(_no_ocr is not None, reason=str(_no_ocr))
def test_an_unread_layer_is_recognised(tmp_path):
    f = U.make_scan_pdf(tmp_path / 's.pdf', npages=1, dpi=200, readable=True)
    got = owm._source_layer_unread(f, [0], _gibberish(), _shown())
    assert got is not None and got[0] < 0.2 and got[1] >= 0.5, got


@pytest.mark.skipif(_no_ocr is not None, reason=str(_no_ocr))
def test_a_real_loss_is_still_a_loss(tmp_path):
    """The source layer reads the page; ours does not -- that is damage, and stays fatal."""
    f = U.make_scan_pdf(tmp_path / 's.pdf', npages=1, dpi=200, readable=True)
    assert owm._source_layer_unread(f, [0], _shown(), _gibberish()) is None


@pytest.mark.skipif(_no_ocr is not None, reason=str(_no_ocr))
def test_both_layers_unread_is_not_excused(tmp_path):
    """Neither layer reads the page (e.g. a non-Latin book OCR'd with the wrong model): no verdict."""
    f = U.make_scan_pdf(tmp_path / 's.pdf', npages=1, dpi=200, readable=True)
    assert owm._source_layer_unread(f, [0], _gibberish(), _gibberish()) is None


def _turned_scan_with_garbage_layer(path, npages=2, dpi=300):
    """The body shop manual's shape: each page image stored upside down, /Rotate 180 so it shows
    upright, and an invisible text layer that read the stored image -- gibberish."""
    U.make_scan_pdf(path, npages=npages, dpi=dpi, readable=True)
    with pikepdf.open(str(path), allow_overwriting_input=True) as pdf:
        for page in pdf.pages:
            w, h = (float(v) for v in page.mediabox[2:])
            body = b''.join(p.read_bytes() for p in
                            (page.Contents if isinstance(page.Contents, pikepdf.Array)
                             else [page.Contents]))
            U._add_font(pdf, U._sub_dict(page.obj, '/Resources'), '/GbF')
            junk = ' '.join('(lenuew ecivres uoitulosar-hgih ecaf eldb) Tj 0 -14 Td'
                            for _ in range(30))
            page.Contents = pikepdf.Stream(
                pdf, f'q -1 0 0 -1 {w:g} {h:g} cm '.encode() + body +
                f' Q BT 3 Tr /GbF 11 Tf 1 0 0 1 60 740 Tm {junk} ET'.encode())
            page.Rotate = 180
        pdf.save()
    t = PdfReader(str(path)).pages[0].extract_text() or ''
    assert 'ecivres' in t and 'service' not in t, f'fixture broken: {t[:120]!r}'
    return path


@pytest.mark.skipif(_missing is not None, reason=str(_missing))
@pytest.mark.skipif(_no_ocr is not None, reason=str(_no_ocr))
def test_turned_scan_with_a_garbage_layer_is_compressed_not_failed(tmp_path):
    src = _turned_scan_with_garbage_layer(tmp_path / 'src.pdf')
    out = tmp_path / 'out.pdf'
    res = owm.compress_one(str(src), str(out), 200, ocr=True, language='eng')
    assert res.get('err') is None, res
    assert 'did not read its own pages' in (res.get('warn') or '') + res.get('note', ''), res
    words = Counter(owm._words(' '.join(p.extract_text() or '' for p in PdfReader(str(out)).pages)))
    assert words['service'] >= 40, words.most_common(10)
