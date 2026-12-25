"""Fonts coded by glyph number get a character map; nothing else about the file changes."""
import pikepdf
import pypdfium2 as pdfium
from fontTools.ttLib.standardGlyphOrder import standardGlyphOrder as ORDER

import pdfunicode

TEXT = 'remove the oil filter and install the new filter with the tool'


def gid(ch):
    return ORDER.index('space' if ch == ' ' else ch)


def read(path):
    d = pdfium.PdfDocument(path)
    t = pdfunicode.text_of(d[0])
    d.close()
    return t


def make(path, encoded=True, companion=True):
    pdf = pikepdf.new()

    def font(name, first, last, used):
        return pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.TrueType, BaseFont=pikepdf.Name('/ABCDEF+' + name),
            FirstChar=first, LastChar=last,
            Widths=pikepdf.Array([500 if c in used else 0 for c in range(first, last + 1)])))

    codes = [gid(c) for c in TEXT]
    digits = [ORDER.index(n) + 32 for n in ('one', 'two', 'period')]
    fonts = pikepdf.Dictionary(F1=font('MSTT31c62000', 0, 255, codes),
                               F2=font('MSTT31c62000' + '+1' * companion, 32, 63, digits),
                               F3=font('MSTT31c65200', 0, 255, [ORDER.index('J')]))
    if not encoded:
        for f in fonts.values():
            f.Encoding = pikepdf.Name.WinAnsiEncoding
    body = (f'BT /F1 9 Tf 20 700 Td <{bytes(codes).hex()}> Tj 0 -20 Td /F2 9 Tf <{bytes(digits).hex()}> Tj '
            f'0 -20 Td /F3 9 Tf <{ORDER.index("J"):02x}> Tj ET')
    pdf.add_blank_page(page_size=(612, 792))
    pdf.pages[0].Resources = pikepdf.Dictionary(Font=fonts)
    pdf.pages[0].Contents = pdf.make_stream(body.encode())
    pdf.save(path)


def test_text_digits_and_bullets_come_back(tmp_path):
    f = tmp_path / 'a.pdf'
    make(f)
    assert 'filter' not in read(f)
    assert pdfunicode.process(str(f), apply=True) == 'mapped 3 fonts'
    assert [x.strip() for x in read(f).splitlines()] == [TEXT, '12.', '•']
    assert pdfunicode.process(str(f), apply=True) == 'nothing to do'


def test_report_only_leaves_the_file_alone(tmp_path):
    f = tmp_path / 'a.pdf'
    make(f)
    before = f.read_bytes()
    assert pdfunicode.process(str(f)) == 'would map 3 fonts'
    assert f.read_bytes() == before


def test_fonts_with_an_encoding_are_not_touched(tmp_path):
    f = tmp_path / 'a.pdf'
    make(f, encoded=False)
    assert pdfunicode.process(str(f), apply=True) == 'nothing to do'


def test_a_file_without_companion_fonts_has_ordinary_codes(tmp_path):
    f = tmp_path / 'a.pdf'
    make(f, companion=False)
    assert pdfunicode.process(str(f), apply=True) == 'nothing to do'


def test_the_pi_face_with_the_roman_two():
    first = ORDER.index('G')
    used = {ORDER.index(c): 500 for c in 'IJG'}
    f = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.TrueType,
                           BaseFont=pikepdf.Name('/ABCDEF+MSTT31c24000'), FirstChar=first,
                           Widths=pikepdf.Array([used.get(first + i, 0) for i in range(4)]))
    assert list(pdfunicode.code_map(f).values()) == ['◀', 'II', '•']


def test_a_text_font_of_dashes_is_not_read_as_triangles():
    f = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.TrueType,
                           BaseFont=pikepdf.Name('/ABCDEF+MSTT31c1f200'),
                           FirstChar=ORDER.index('endash'), Widths=pikepdf.Array([500]))
    assert list(pdfunicode.code_map(f).values()) == ['–']
