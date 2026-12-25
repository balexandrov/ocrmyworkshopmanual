"""--clear-metadata: everything about the maker goes, everything a reader uses stays."""
import pikepdf
import pytest

import ocrmyworkshopmanual as o
import pdfmeta


@pytest.fixture
def made(tmp_path):
    """Two vector pages with all the places authoring programs leave metadata in."""
    p = tmp_path / 'made.pdf'
    pdf = pikepdf.new()
    for i in range(2):
        pdf.add_blank_page(page_size=(300, 200))
        pg = pdf.pages[i].obj
        pg['/Contents'] = pdf.make_stream(b'0 0 m 100 %d l S' % (50 + i))
        xmp = pdf.make_stream(b'<?xpacket begin=""?><x/>')
        xmp['/Type'] = pikepdf.Name('/Metadata')
        pg['/PieceInfo'] = pikepdf.Dictionary(Illustrator=pikepdf.Dictionary(Private=pdf.make_stream(b'ai' * 500)))
        # a direct dictionary, which pdf.objects does not list
        pg['/Resources'] = pikepdf.Dictionary(Properties=pikepdf.Dictionary(
            MC0=pikepdf.Dictionary(Title='layer', Metadata=xmp)))
        pg['/Annots'] = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name('/Annot'), Subtype=pikepdf.Name('/Link'), Rect=[0, 0, 9, 9],
            A=pikepdf.Dictionary(S=pikepdf.Name('/URI'), URI='other.pdf')))])
    pdf.docinfo['/Title'] = 'untitled'
    pdf.docinfo['/Author'] = 'someone'
    pdf.Root['/Lang'] = pikepdf.String('en')
    with pdf.open_metadata() as m:
        m['dc:creator'] = ['someone']
    with pdf.open_outline() as ol:
        ol.root.append(pikepdf.OutlineItem('Chapter', 1))
    pdf.save(p)
    return p


def info_keys(p):
    """How many the file holds: pikepdf versions differ in what they add on saving."""
    with pikepdf.open(p) as pdf:
        return len(pdf.docinfo)


def assert_clear(p):
    raw = p.read_bytes()
    assert b'someone' not in raw and b'xpacket' not in raw
    with pikepdf.open(p) as pdf:
        assert pdf.trailer.get('/Info') is None
        assert not any(pdfmeta.clear(pdf).values())


def test_all_metadata_goes_and_the_rest_stays(made):
    n = info_keys(made)
    st, err = pdfmeta.clear_file(made)
    assert n >= 2 and err == '' and st == {'info': n, 'xmp': 3, 'private': 2}
    assert_clear(made)
    with pikepdf.open(made) as pdf:
        assert len(pdf.pages) == 2 and str(pdf.Root.Lang) == 'en'
        assert pdf.pages[1].obj.Contents.read_bytes() == b'0 0 m 100 51 l S'
        assert str(pdf.pages[0].obj.Resources.Properties.MC0.Title) == 'layer'
        assert str(pdf.pages[0].obj.Annots[0].A.URI) == 'other.pdf'
        with pdf.open_outline() as ol:
            assert [i.title for i in ol.root] == ['Chapter']


def test_a_file_without_bookmarks_gets_no_empty_outline(made):
    """Every figure PDF of a real set (462 of 462) was refused: reading the outline had added one."""
    with pikepdf.open(made, allow_overwriting_input=True) as pdf:
        del pdf.Root['/Outlines']
        pdf.save(made)
    st, err = pdfmeta.clear_file(made)
    assert err == '' and st['info']
    with pikepdf.open(made) as pdf:
        assert '/Outlines' not in pdf.Root


def test_second_run_writes_nothing(made):
    pdfmeta.clear_file(made)
    was = made.read_bytes()
    assert pdfmeta.clear_file(made) == ({'info': 0, 'xmp': 0, 'private': 0}, '')
    assert made.read_bytes() == was


def test_report_only_and_failures_leave_the_file(made, tmp_path, monkeypatch):
    was = made.read_bytes()
    assert pdfmeta.clear_file(made, apply=False)[0]['info'] == info_keys(made)
    assert made.read_bytes() == was
    calls = iter([['a'], ['b']])
    monkeypatch.setattr(pdfmeta, '_print', lambda pdf: next(calls))
    assert 'more than metadata' in pdfmeta.clear_file(made)[1]
    assert made.read_bytes() == was and [x.name for x in tmp_path.iterdir()] == ['made.pdf']


def test_encrypted_file_is_left_alone(made, tmp_path):
    enc = tmp_path / 'enc.pdf'
    with pikepdf.open(made) as pdf:
        pdf.save(enc, encryption=pikepdf.Encryption(owner='x', user='', R=4))
    was = enc.read_bytes()
    assert pdfmeta.clear_file(enc)[1] == 'encrypted'
    assert enc.read_bytes() == was


@pytest.mark.parametrize('on', [True, False])
def test_the_pass_clears_only_when_asked(made, tmp_path, on):
    out = tmp_path / 'out' / 'made.pdf'
    out.parent.mkdir()
    res = o.compress_one(str(made), str(out), 200, ocr=False, clear_metadata=on)
    assert not res.get('err'), res
    if on:
        assert_clear(out)
        assert 'metadata cleared' in res['note']
    else:
        with pikepdf.open(out) as pdf:
            assert str(pdf.docinfo['/Author']) == 'someone'
