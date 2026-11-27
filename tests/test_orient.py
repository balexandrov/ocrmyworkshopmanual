"""Scan pages whose /Rotate shows them sideways are turned upright (pdforient.py).

Measured case: a 140-page Hyundai Matrix body repair manual stored every upright scan under
/Rotate 270, so it read sideways in every viewer, and the OCR pass -- which reads a page as a
viewer shows it -- read nothing; the audit then kept the original (word recall 0.01).

The decision is tested with a fake OSD reader (no Tesseract needed): what matters is that a
group is turned only on several confident, agreeing reads, that weak reads are outvoted, and
that born-digital pages and upright books are never touched.
"""
from __future__ import annotations

import pytest

import pdforient as PO

pikepdf = pytest.importorskip('pikepdf')


def _book(path, n=10, rotate=270, image=True, inherited=False):
    """n pages, each painting a 1200x1700 image (a scan) or nothing (born-digital)."""
    pdf = pikepdf.Pdf.new()
    for _ in range(n):
        pdf.add_blank_page(page_size=(595, 842))
        pg = pdf.pages[-1]
        if image:
            img = pikepdf.Stream(pdf, b'\x00' * 10)
            img.Type, img.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
            img.Width, img.Height, img.BitsPerComponent = 1200, 1700, 1
            img.ColorSpace = pikepdf.Name.DeviceGray
            pg.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im1=img))
            pg.obj.Contents = pdf.make_stream(b'q 595 0 0 842 0 0 cm /Im1 Do Q')
        if rotate and not inherited:
            pg.obj['/Rotate'] = rotate
    if rotate and inherited:
        pdf.Root.Pages['/Rotate'] = rotate
    pdf.save(str(path))
    return path


def test_parse_osd():
    out = 'Page number: 0\nOrientation in degrees: 270\nRotate: 90\nOrientation confidence: 17.47\nScript: Latin\n'
    assert PO.parse_osd(out) == (90, 17.47)
    assert PO.parse_osd('Too few characters. Skipping this page\n') is None


def test_decide_needs_confident_agreeing_votes():
    assert PO.decide([(90, 17), (90, 12), (90, 6)]) == 90
    assert PO.decide([(90, 17), (90, 12)]) == 0                       # too few
    assert PO.decide([(90, 17), (90, 12), (90, 6), (270, 2.2)]) == 90  # a weak read is outvoted
    assert PO.decide([(90, 17), (270, 12), (90, 6), (0, 9)]) == 0      # no agreement
    assert PO.decide([(0, 17), (0, 12), (0, 9)]) == 0                  # upright


@pytest.mark.parametrize('inherited', [False, True], ids=['on-page', 'inherited'])
def test_sideways_book_is_turned(tmp_path, inherited):
    p = _book(tmp_path / 'b.pdf', inherited=inherited)
    reads = {0: (270, 2.2), 1: None}                  # a contents page reads wrong, one not at all
    with pikepdf.open(p) as pdf:
        res = PO.plan(pdf, lambda i: reads.get(i, (90, 12.0)))
        assert res['groups'] == {270: 90}
        assert PO.apply(pdf, res['groups']) == 10
        assert all(int(pg.obj['/Rotate']) == 0 for pg in pdf.pages)   # set explicitly, even 0
    assert 'fixed on 10 pg: /Rotate 270 -> 0' in PO.note_for(res)


def test_upright_book_stops_early_and_is_left_alone(tmp_path):
    p = _book(tmp_path / 'b.pdf', n=40, rotate=None)
    seen = []
    with pikepdf.open(p) as pdf:
        res = PO.plan(pdf, lambda i: seen.append(i) or (0, 11.0))
    assert res['groups'] == {} and res['pages'] == 0
    assert len(seen) == PO.MIN_VOTES                  # three confident upright reads are enough


def test_born_digital_pages_are_never_read(tmp_path):
    p = _book(tmp_path / 'b.pdf', image=False)
    with pikepdf.open(p) as pdf:
        res = PO.plan(pdf, lambda i: pytest.fail('a born-digital page was read'))
    assert res == {'groups': {}, 'pages': 0, 'read': 0}


def test_spread_covers_both_ends():
    assert PO.spread(list(range(100)), 8)[0] == 0 and PO.spread(list(range(100)), 8)[-1] == 99
    assert PO.spread([3, 4], 8) == [3, 4]
