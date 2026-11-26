"""A page tree nested deeper than qpdf allows is flattened before anything opens the file.

The shape of a 391-page scanned bulletin collection: 191 intermediate /Pages nodes, leaves at
depth up to 170. pikepdf refused it ("/Pages structure too deeply nested"), pypdf's page list hit
its depth limit, and the tool failed the file as "source page count unknown (no reader could open
it)" although MuPDF and Ghostscript read it fine.
"""
import pikepdf
import pytest
from pypdf import PdfReader

import pdfrepair as R
import _util as U

owm = U.owm
_missing = U.tools_missing()


def _deep_pdf(path, npages=3, depth=120, mediabox_on_node=True, outline=True):
    """Hand-written PDF: Catalog -> a chain of `depth` /Pages nodes -> `npages` pages.
    The /MediaBox sits on an intermediate node only, so every page inherits it."""
    objs = {}                                  # num -> bytes (without "n 0 obj")
    font = 3
    objs[font] = b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>'
    first_node = 10
    nodes = [first_node + k for k in range(depth)]
    page_nums = [first_node + depth + 2 * k for k in range(npages)]
    for k, num in enumerate(page_nums):
        content = f'BT /F1 24 Tf 72 700 Td (Deep page {k + 1}) Tj ET'.encode()
        objs[num + 1] = b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream'
        objs[num] = (b'<< /Type /Page /Parent %d 0 R /Contents %d 0 R '
                     b'/Resources << /Font << /F1 %d 0 R >> >> >>' % (nodes[-1], num + 1, font))
    for k, num in enumerate(nodes):
        kids = (b' '.join(b'%d 0 R' % p for p in page_nums) if k == len(nodes) - 1
                else b'%d 0 R' % nodes[k + 1])
        parent = b'' if k == 0 else b' /Parent %d 0 R' % nodes[k - 1]
        mb = b' /MediaBox [0 0 612 792]' if (mediabox_on_node and k == depth // 2) else b''
        objs[num] = b'<< /Type /Pages /Kids [%s] /Count %d%s%s >>' % (kids, npages, parent, mb)
    cat = b'<< /Type /Catalog /Pages %d 0 R' % nodes[0]
    if outline:
        o1, o2, top = 5, 6, 4
        objs[o1] = (b'<< /Title (First) /Parent %d 0 R /Next %d 0 R /Dest [%d 0 R /Fit] >>'
                    % (top, o2, page_nums[0]))
        objs[o2] = (b'<< /Title (Last) /Parent %d 0 R /Prev %d 0 R /Dest [%d 0 R /Fit] >>'
                    % (top, o1, page_nums[-1]))
        objs[top] = b'<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count 2 >>' % (o1, o2)
        cat += b' /Outlines %d 0 R' % top
    objs[1] = cat + b' >>'
    if not mediabox_on_node:
        # put it on every page instead, so the file is still valid
        for num in page_nums:
            objs[num] = objs[num][:-2] + b' /MediaBox [0 0 612 792] >>'
    size = max(objs) + 1
    out = bytearray(b'%PDF-1.4\n')
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += b'%d 0 obj\n' % num + objs[num] + b'\nendobj\n'
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % size
    for num in range(1, size):
        out += (b'%010d 00000 n \n' % offsets[num]) if num in offsets else b'0000000000 65535 f \n'
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (size, xref)
    path.write_bytes(bytes(out))
    return path


def test_fixture_is_refused_by_qpdf(tmp_path):
    f = _deep_pdf(tmp_path / 'deep.pdf')
    with pytest.raises(pikepdf.PdfError, match=R.DEEP_TREE):
        pikepdf.open(str(f))
    assert R.is_deep_page_tree(f)


def test_a_normal_file_is_not_deep(tmp_path):
    f = U.make_scan_pdf(tmp_path / 's.pdf', npages=2, dpi=100)
    assert not R.is_deep_page_tree(f)


def test_flatten_keeps_pages_content_and_outline(tmp_path):
    f = _deep_pdf(tmp_path / 'deep.pdf', npages=3, depth=120)
    out = tmp_path / 'flat.pdf'
    rep = R.flatten_page_tree(f, out)
    assert rep['pages'] == 3 and rep['depth'] == 120 and rep['outline'] == 2, rep
    assert rep['inherited'] == 3, 'the node\'s /MediaBox must be written onto each page'
    with pikepdf.open(str(out)) as p:
        assert len(p.pages) == 3
        assert [list(map(float, pg.mediabox)) for pg in p.pages] == [[0, 0, 612, 792]] * 3
        assert p.Root.Pages.Kids[0].objgen == p.pages[0].obj.objgen   # one level now
    texts = [pg.extract_text() for pg in PdfReader(str(out)).pages]
    assert [f'Deep page {k}' in t for k, t in enumerate(texts, 1)] == [True] * 3, texts
    assert len(PdfReader(str(out)).outline) == 2


def test_page_count_reads_the_flattened_copy(tmp_path):
    """The tool's own page count, the number every guard downstream depends on."""
    f = _deep_pdf(tmp_path / 'deep.pdf', npages=4, depth=150)
    assert owm._page_count(f) == 0                 # the failure, as it was
    src, rep, err = owm._flattentree_source(f, tmp_path / 'work')
    assert err is None and rep['pages'] == 4
    assert owm._page_count(src) == 4


def test_flattentree_leaves_a_normal_file_alone(tmp_path):
    f = U.make_scan_pdf(tmp_path / 's.pdf', npages=2, dpi=100)
    src, rep, err = owm._flattentree_source(f, tmp_path / 'work')
    assert (src, rep, err) == (f, None, None)
