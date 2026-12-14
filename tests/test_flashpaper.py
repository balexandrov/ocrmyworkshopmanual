"""FlashPaper SWF -> PDF (flashpaper.py).

The fixture is the real shape, built from scratch: an uncompressed SWF whose page is a sprite
exported as 'page1' (the main timeline is the viewer in a real one), with the document size set
by 'name = number' DoActions, a red rectangle (DefineShape), and a DefineText in a DefineFont2
whose two glyphs are a square and a triangle. The font's code table is either honest ('A', 'B')
or scrambled the way FlashPaper writes diagram label fonts (0xC7, 0xC8).
"""
import struct

import pikepdf
import pypdfium2 as pdfium
import pytest

import flashpaper as F


class BitWriter:
    def __init__(self):
        self.bits = []

    def ub(self, v, n):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def sb(self, v, n):
        self.ub(v & ((1 << n) - 1), n)

    def bytes(self):
        b = self.bits + [0] * (-len(self.bits) % 8)
        return bytes(int(''.join(map(str, b[i:i + 8])), 2) for i in range(0, len(b), 8))


def nbits(*vals):
    return max(max(abs(v) for v in vals).bit_length() + 1, 1)


def rect(x0, x1, y0, y1):
    w = BitWriter(); n = nbits(x0, x1, y0, y1)
    w.ub(n, 5)
    for v in (x0, x1, y0, y1):
        w.sb(v, n)
    return w.bytes()


def identity_matrix(tx=0, ty=0):
    w = BitWriter(); w.ub(0, 1); w.ub(0, 1)
    n = nbits(tx, ty); w.ub(n, 5); w.sb(tx, n); w.sb(ty, n)
    return w.bytes()


def polygon_records(w, pts, nfill, fill1=True):
    """Style change (move + fill style 1) then straight edges back to the start; end record."""
    x0, y0 = pts[0]
    w.ub(0, 1)
    w.ub(0b00101 if fill1 else 0b00011, 5)      # fill1 (or fill0) + moveTo
    n = nbits(x0, y0); w.ub(n, 5); w.sb(x0, n); w.sb(y0, n)
    w.ub(1, nfill)
    for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]):
        dx, dy = bx - ax, by - ay
        n = nbits(dx, dy)
        w.ub(1, 1); w.ub(1, 1); w.ub(n - 2, 4); w.ub(1, 1); w.sb(dx, n); w.sb(dy, n)
    w.ub(0, 6)


def tag(code, body):
    if len(body) < 0x3F:
        return struct.pack('<H', code << 6 | len(body)) + body
    return struct.pack('<HI', code << 6 | 0x3F, len(body)) + body


def setvar(name, value):
    name = name.encode()
    return tag(12, b'\x96' + struct.pack('<H', len(name) + 2) + b'\x00' + name + b'\x00'
               + b'\x96\x05\x00\x01' + struct.pack('<f', value) + b'\x1d\x00')


SQUARE = [(0, -700), (600, -700), (600, 0), (0, 0)]
TRIANGLE = [(0, 0), (300, -700), (600, 0)]


def make_swf(path, codes=(0x41, 0x42), clip=False):
    tags = [setvar('totalPages', 1), setvar('dpi', 72), setvar('documentWidth', 612),
            setvar('documentHeight', 792)]
    # a red rectangle 100..300 x 100..200 (document pixels = points at 72 dpi)
    w = BitWriter(); w.ub(1, 4); w.ub(0, 4)
    polygon_records(w, [(100, 100), (300, 100), (300, 200), (100, 200)], 1)
    tags.append(tag(2, struct.pack('<H', 1) + rect(100, 300, 100, 200)
                    + b'\x01\x00\xff\x00\x00' + b'\x00' + w.bytes()))
    # font 2: glyph 0 a square, glyph 1 a triangle; layout with advances of 700
    glyphs = []
    for pts in (SQUARE, TRIANGLE):
        g = BitWriter(); g.ub(1, 4); g.ub(0, 4)
        polygon_records(g, pts, 1)
        glyphs.append(g.bytes())
    off0 = 2 * 2 + 2
    offsets = [off0, off0 + len(glyphs[0])]
    code_off = off0 + sum(map(len, glyphs))
    font = (struct.pack('<HBBB', 2, 0x80, 0, 1) + b'F' + struct.pack('<H', 2)
            + struct.pack('<HH', *offsets) + struct.pack('<H', code_off) + b''.join(glyphs)
            + bytes(codes) + struct.pack('<hhh', 900, 200, 0) + struct.pack('<hh', 700, 700)
            + rect(0, 600, -700, 0) * 2 + struct.pack('<H', 0))
    tags.append(tag(48, font))
    # text 3: "glyph0 glyph1" at (100, 400), 100 px high, black
    gw = BitWriter()                             # 1 glyph-index bit, 9 advance bits
    for gi in (0, 1):
        gw.ub(gi, 1); gw.sb(70, 9)
    text = (struct.pack('<H', 3) + rect(0, 140, -70, 0) + identity_matrix()
            + bytes([1, 9]) + bytes([0x8F]) + struct.pack('<H', 2) + b'\x00\x00\x00'
            + struct.pack('<hhH', 100, 400, 100) + bytes([2]) + gw.bytes() + b'\x00')
    tags.append(tag(11, text))
    # shape 5: the mask, 100..200 x 100..200 (the left half of the red rectangle)
    w = BitWriter(); w.ub(1, 4); w.ub(0, 4)
    polygon_records(w, [(100, 100), (200, 100), (200, 200), (100, 200)], 1)
    tags.append(tag(2, struct.pack('<H', 5) + rect(100, 200, 100, 200)
                    + b'\x01\x00\x00\x00\x00' + b'\x00' + w.bytes()))
    # sprite 4 = page1: [mask at depth 1 clipping up to depth 2,] rectangle at 2, text at 3
    place = lambda depth, cid: tag(26, bytes([0x06]) + struct.pack('<HH', depth, cid) + identity_matrix())
    mask = tag(26, bytes([0x46]) + struct.pack('<HH', 1, 5) + identity_matrix() + struct.pack('<H', 2))
    sprite = (struct.pack('<HH', 4, 1) + (mask if clip else b'') + place(2, 1) + place(3, 3)
              + tag(1, b'') + tag(0, b''))
    tags.append(tag(39, sprite))
    tags.append(tag(56, struct.pack('<HH', 1, 4) + b'page1\x00'))
    tags += [tag(1, b''), tag(0, b'')]
    body = rect(0, 12240, 0, 15840) + struct.pack('<HH', 12 << 8, 1) + b''.join(tags)
    path.write_bytes(b'FWS' + bytes([6]) + struct.pack('<I', 8 + len(body)) + body)
    return path


def page_text(pdf_path):
    return pdfium.PdfDocument(str(pdf_path))[0].get_textpage().get_text_range()


def test_page_size_shapes_and_text(tmp_path):
    out = tmp_path / 'out.pdf'
    n, size, warns, v = F.convert(str(make_swf(tmp_path / 'doc.swf')), str(out))
    assert n == 1 and size == (612.0, 792.0) and not warns
    assert page_text(out).replace(' ', '') == 'AB'
    with pikepdf.open(out) as pdf:
        assert pdf.pages[0].MediaBox == [0, 0, 612, 792]
        assert not list(pdf.pages[0].get_images())           # vector: nothing rasterised
    img = pdfium.PdfDocument(str(out))[0].render(scale=1).to_pil().convert('RGB')
    assert img.getpixel((200, 150)) == (255, 0, 0)      # inside the rectangle, y measured down
    assert img.getpixel((130, 380)) == (0, 0, 0)        # inside the square glyph
    assert img.getpixel((50, 50)) == (255, 255, 255)


def test_scrambled_font_gets_no_bogus_text(tmp_path):
    out = tmp_path / 'out.pdf'
    F.convert(str(make_swf(tmp_path / 'doc.swf', codes=(0xC7, 0xC8))), str(out))
    assert page_text(out).strip(' \r\n￾\x00') == ''


def test_scrambled_font_takes_letters_from_charmap(tmp_path):
    swf = make_swf(tmp_path / 'doc.swf', codes=(0xC7, 0xC8))
    doc = F.Doc(str(swf))
    font = doc.chars[2][1]
    assert not F.honest(font)
    cmap = {F.glyph_sig(font['glyphs'][0]): 'X', F.glyph_sig(font['glyphs'][1]): 'Y'}
    F.save_charmap(cmap, tmp_path / 'map.json')
    out = tmp_path / 'out.pdf'
    F.convert(str(swf), str(out), 'map', F.load_charmap(tmp_path / 'map.json'))
    assert page_text(out).replace(' ', '') == 'XY'


def test_paths_mode_draws_scrambled_glyphs_without_text(tmp_path):
    out = tmp_path / 'out.pdf'
    F.convert(str(make_swf(tmp_path / 'doc.swf', codes=(0xC7, 0xC8))), str(out), 'paths')
    assert page_text(out).strip() == ''
    img = pdfium.PdfDocument(str(out))[0].render(scale=1).to_pil().convert('RGB')
    assert img.getpixel((130, 380)) == (0, 0, 0)


def test_vote_counts_only_runs_read_at_full_length():
    a, b, c = ((1,),), ((2,),), ((3,),)       # three glyph outlines
    sig_runs = [(a, b), (a, b, None, c), (b, a), (a, c)]
    readings = ['XY', 'XYZ', 'YX', 'X']       # a space glyph (None) is not read; last is short
    cmap, st = F.vote([((sigs, ()), None) for sigs in sig_runs], readings)
    assert cmap == {a: 'X', b: 'Y', c: 'Z'}
    assert st['read'] == 3 and st['length mismatch'] == 1


def test_not_flashpaper_is_refused(tmp_path):
    p = tmp_path / 'x.swf'
    p.write_bytes(b'not an swf')
    with pytest.raises(ValueError):
        F.Doc(str(p))


def test_vote_gives_a_letter_claimed_twice_in_a_font_to_the_better_supported_glyph():
    e, bullet, x = ((1,),), ((2,),), ((3,),)
    sig_runs = [(e, x), (e, x), (bullet, x)]
    readings = ['ex', 'ex', 'ex']             # the rare bullet is read as 'e' once
    cmap, st = F.vote([((sigs, ()), None) for sigs in sig_runs], readings,
                      [frozenset([e, bullet, x])])
    assert cmap == {e: 'e', x: 'x'}
    assert st['letter claimed twice in a font, dropped'] == 1


def test_clip_layer_masks_the_layers_it_covers_only(tmp_path):
    out = tmp_path / 'out.pdf'
    n, size, warns, v = F.convert(str(make_swf(tmp_path / 'doc.swf', clip=True)), str(out))
    assert not warns
    img = pdfium.PdfDocument(str(out))[0].render(scale=1).to_pil().convert('RGB')
    assert img.getpixel((150, 150)) == (255, 0, 0)      # inside the mask
    assert img.getpixel((250, 150)) == (255, 255, 255)  # masked away
    assert img.getpixel((130, 380)) == (0, 0, 0)        # the text above the clip depth shows
