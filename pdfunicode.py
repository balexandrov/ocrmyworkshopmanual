#!/usr/bin/env python3
"""
pdfunicode.py

Give back the text of PDFs whose embedded fonts are coded by glyph number.

    python pdfunicode.py <file-or-dir>                  # report only
    python pdfunicode.py <file-or-dir> --apply          # rewrite in place
    python pdfunicode.py <file> --dest DIR --apply      # rewrite to a copy

WHAT IT FIXES. The Windows PostScript driver embeds a TrueType face as fonts named MSTT31c...
whose character codes are the face's glyph numbers, with no /Encoding and no /ToUnicode. The
page looks right, but "MB991610 or equivalent tool" is stored as "0%<<4943 RU HTXLYDOHQW WRRO":
nothing can search, copy or index it. Measured on a 374-page 1999 supplement: all 187 fonts.

HOW. Those glyph numbers follow the standard Macintosh glyph order, so each code names its
character: glyph 36 is "A". Glyphs 0-31 sit in a companion font named "...+1", at code + 32.
The same driver also writes MSTT fonts with ordinary character codes; those files have no "+1"
companions (0 of 60 checked), so a file without one is left alone.
Two pi faces come the same way: one that holds only Symbol's characters (ohm, plus-minus,
degree, arrows) and one that holds only bullets and service-point triangles; a font whose
every glyph is one of those is mapped to them. Only a /ToUnicode map is added: no page
content, font program or width is touched.

THE AUDIT DECIDES. A file is only replaced when the page count is unchanged, a spread of pages
renders pixel for pixel as before, and the text now reads as English (or another Latin language
with the same common short words) where it did not. Otherwise the source stays.
"""
import argparse
import os
import shutil
import sys
import tempfile

import pikepdf
import pypdfium2 as pdfium
from fontTools.agl import toUnicode
from fontTools.ttLib.standardGlyphOrder import standardGlyphOrder

SYMBOL = {'ì': '×', 'è': '°', 'ê': '±', 'ç': '→', 'ä': '↔', 'ã': '←', 'W': 'Ω', 'f': 'φ', 'q': 'θ'}
DINGBAT = {'J': '•', 'b': '°', 'G': '◀', '²': '▶', 'R': '★', 'Q': '☆',
           'I': 'II'}   # one glyph that draws the II of MUT-II
COMMON = set('the and of to in is for with remove install check from not on or be if a '
             'der die das und den mit von zu bei auf le la les et des du en pour'.split())


def is_glyph_coded(font):
    return (font.get('/Type') == '/Font' and font.get('/Subtype') == '/TrueType'
            and str(font.get('/BaseFont', '')).split('+', 1)[-1].startswith('MSTT')
            and '/ToUnicode' not in font and '/Encoding' not in font
            and '/FirstChar' in font and '/Widths' in font)


def code_map(font):
    """{character code: text} of one glyph-coded font"""
    shift = 32 if str(font.BaseFont).endswith('+1') else 0
    first = int(font.FirstChar)
    out = {}
    for i, w in enumerate(font.Widths):
        g = first + i - shift
        if float(w) > 0 and 3 <= g < len(standardGlyphOrder):
            u = toUnicode(standardGlyphOrder[g])
            if u:
                out[first + i] = u
    drawn = {u for u in out.values() if u.strip()}
    for pi in (DINGBAT, SYMBOL):
        if drawn and drawn <= set(pi):
            return {c: pi.get(u, u) for c, u in out.items()}
    # the bullet face with a few signs this table does not know: those keep the letter they had
    if 'J' in drawn and len(drawn & set(DINGBAT)) >= 3 and len(drawn - set(DINGBAT)) <= 3:
        return {c: DINGBAT.get(u, u) for c, u in out.items()}
    return out


def cmap_stream(codes):
    items = sorted(codes.items())
    t = ['/CIDInit /ProcSet findresource begin', '12 dict begin', 'begincmap',
         '/CMapName /Adobe-Identity-UCS def', '/CMapType 2 def',
         '1 begincodespacerange', '<00> <FF>', 'endcodespacerange']
    for i in range(0, len(items), 100):
        part = items[i:i + 100]
        t.append(f'{len(part)} beginbfchar')
        t += [f'<{c:02X}> <{u.encode("utf-16-be").hex().upper()}>' for c, u in part]
        t.append('endbfchar')
    t += ['endcmap', 'CMapName currentdict /CMap defineresource pop', 'end', 'end']
    return '\n'.join(t).encode('ascii')


def add_maps(src, dst):
    """write src with its maps to dst; returns how many fonts got one (0: nothing written)"""
    n = 0
    with pikepdf.open(src) as pdf:
        fonts = [o for o in pdf.objects if isinstance(o, pikepdf.Dictionary) and is_glyph_coded(o)]
        if not any(str(o.BaseFont).endswith('+1') for o in fonts):
            return 0
        for o in fonts:
            codes = code_map(o)
            if codes:
                o.ToUnicode = pdf.make_stream(cmap_stream(codes))
                n += 1
        if n:
            pdf.save(dst, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    return n


def spread(n, k=12):
    return sorted({int(i * (n - 1) / max(1, k - 1)) for i in range(k)}) if n else []


def text_of(page):
    tp = page.get_textpage()
    try:
        return tp.get_text_bounded()
    finally:
        tp.close()


def pixels(page):
    return page.render(scale=.7).to_numpy().tobytes()


def english(doc, pages):
    w = [x.lower().strip('.,()') for i in pages for x in text_of(doc[i]).split()]
    return sum(x in COMMON for x in w) / max(1, len(w))


def audit(src, dst):
    """'' when dst may replace src, else the reason it may not"""
    a, b = pdfium.PdfDocument(src), pdfium.PdfDocument(dst)
    try:
        if len(a) != len(b):
            return f'page count {len(a)} -> {len(b)}'
        pages = spread(len(a))
        for i in pages:
            if pixels(a[i]) != pixels(b[i]):
                return f'page {i + 1} renders differently'
        before, after = english(a, pages), english(b, pages)
        if after <= before or after < .02:
            return f'text does not read better (common words {before:.1%} -> {after:.1%})'
    finally:
        a.close()
        b.close()
    return ''


def process(path, dest=None, apply=False):
    tmp = tempfile.mkdtemp(prefix='pdfunicode_')
    try:
        out = os.path.join(tmp, 'out.pdf')
        n = add_maps(path, out)
        if not n:
            return 'nothing to do'
        why = audit(path, out)
        if why:
            return f'KEPT SOURCE: {why}'
        if not apply:
            return f'would map {n} fonts'
        target = os.path.join(dest, os.path.basename(path)) if dest else path
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        part = target + '.part'
        shutil.copyfile(out, part)
        os.replace(part, target)
        return f'mapped {n} fonts'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[3])
    ap.add_argument('path')
    ap.add_argument('--dest')
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()
    files = [a.path] if os.path.isfile(a.path) else [
        os.path.join(r, f) for r, _, fs in os.walk(a.path) for f in sorted(fs) if f.lower().endswith('.pdf')]
    bad = 0
    for f in files:
        try:
            r = process(f, a.dest, a.apply)
        except Exception as e:
            r = f'FAILED: {type(e).__name__}: {e}'
        bad += r.startswith(('FAILED', 'KEPT'))
        if r != 'nothing to do' or len(files) == 1:
            print(f'{f}: {r}', flush=True)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
