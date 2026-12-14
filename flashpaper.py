"""Convert Macromedia FlashPaper 2 documents (.swf) into vector PDFs.

FlashPaper was a "print to Flash" format; some service-manual discs ship every section as one.
A FlashPaper SWF is its own viewer: the main timeline holds the toolbar and scroll UI, and each
page is a separate sprite exported as 'pageN', drawn in document pixels (documentWidth x
documentHeight at `dpi`, all set by small DoActions). So a generic SWF converter that turns
timeline frames into pages gets the viewer, not the document.

Each page's display list becomes PDF content without rasterising anything:
  - shapes -> PDF paths (SWF edges are joined into closed contours per fill style)
  - DefineText -> Type3 fonts built from the SWF glyph outlines, with a ToUnicode map, so the
    text is real and searchable and no OCR is needed
  - bitmaps -> JPEG passed through, lossless as Flate with an alpha mask

Scrambled fonts. FlashPaper writes some fonts with a per-font scrambled code table (measured on
a 2006 wiring-diagram disc: every label font of the diagrams, ~45% of a schematic section's
text; "INJECTOR" came out as "QLPUWFKH"). The outlines are still the real letters, but in a
face that no honestly coded font on the disc shares, so outline matching recovers nothing.
`charmap` recovers them: every distinct run set in such a font is drawn alone on a specimen
line, the lines are read by Tesseract, and where a line's reading has exactly as many
characters as the run has inked glyphs, each glyph gets a vote for its character. Votes are
pooled by glyph outline over every file given, so one face is decided by all its runs. On the
test disc 98% of runs read at the right length and every font's recovered alphabet had no
letter claimed twice. OCR of the finished pages instead (ocrmypdf --redo-ocr over glyphs drawn
as paths) found only 50% of the words the map gives: the labels are tiny and packed into
diagrams, and connector ids like C137-1 came back as 1].C137-1.

usage:
  flashpaper.py charmap map.json workdir file.swf [file.swf ...]
  flashpaper.py convert in.swf out.pdf [--charmap map.json] [--scrambled map|paths|text]
"""
import collections
import concurrent.futures as cf
import csv
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib

import pikepdf

# ---------------------------------------------------------------- bit reading

class Bits:
    def __init__(self, data, pos=0):
        self.d = data
        self.pos = pos      # byte position
        self.bit = 0        # bits consumed in current byte

    def align(self):
        if self.bit:
            self.bit = 0
            self.pos += 1

    def ub(self, n):
        v = 0
        for _ in range(n):
            byte = self.d[self.pos]
            v = (v << 1) | ((byte >> (7 - self.bit)) & 1)
            self.bit += 1
            if self.bit == 8:
                self.bit = 0
                self.pos += 1
        return v

    def sb(self, n):
        if n == 0:
            return 0
        v = self.ub(n)
        if v & (1 << (n - 1)):
            v -= 1 << n
        return v

    def fb(self, n):
        return self.sb(n) / 65536.0

    def u8(self):
        self.align(); v = self.d[self.pos]; self.pos += 1; return v

    def u16(self):
        self.align(); v, = struct.unpack_from('<H', self.d, self.pos); self.pos += 2; return v

    def s16(self):
        self.align(); v, = struct.unpack_from('<h', self.d, self.pos); self.pos += 2; return v

    def u32(self):
        self.align(); v, = struct.unpack_from('<I', self.d, self.pos); self.pos += 4; return v

    def rect(self):
        self.align()
        n = self.ub(5)
        r = [self.sb(n) for _ in range(4)]
        self.align()
        return r

    def matrix(self):
        self.align()
        a = d = 1.0; b = c = 0.0
        if self.ub(1):
            n = self.ub(5); a = self.fb(n); d = self.fb(n)
        if self.ub(1):
            n = self.ub(5); b = self.fb(n); c = self.fb(n)
        n = self.ub(5)
        tx = self.sb(n); ty = self.sb(n)
        self.align()
        return (a, b, c, d, tx, ty)

    def cxform_alpha(self):
        self.align()
        has_add = self.ub(1); has_mult = self.ub(1); n = self.ub(4)
        mult = [self.sb(n) for _ in range(4)] if has_mult else [256] * 4
        add = [self.sb(n) for _ in range(4)] if has_add else [0] * 4
        self.align()
        return mult, add

    def rgb(self, alpha):
        self.align()
        c = tuple(self.d[self.pos:self.pos + (4 if alpha else 3)])
        self.pos += 4 if alpha else 3
        return c if alpha else c + (255,)

    def string(self):
        self.align()
        e = self.d.index(b'\0', self.pos)
        s = self.d[self.pos:e]
        self.pos = e + 1
        return s


def mat_mul(m, n):
    """Return m then n (point p -> n(m(p)))."""
    a, b, c, d, tx, ty = m          # SWF: x' = a x + c y + tx ; y' = b x + d y + ty
    A, B, C, D, TX, TY = n
    return (A * a + C * b, B * a + D * b, A * c + C * d, B * c + D * d,
            A * tx + C * ty + TX, B * tx + D * ty + TY)


# ---------------------------------------------------------------- shapes

def read_fill_styles(br, shape_ver):
    n = br.u8()
    if n == 0xFF and shape_ver >= 2:
        n = br.u16()
    out = []
    for _ in range(n):
        t = br.u8()
        if t == 0x00:
            out.append(('solid', br.rgb(shape_ver >= 3)))
        elif t in (0x10, 0x12, 0x13):
            m = br.matrix()
            br.align()
            spread_interp = br.ub(4)
            num = br.ub(4)
            stops = []
            for _ in range(num):
                r = br.u8(); stops.append((r, br.rgb(shape_ver >= 3)))
            if t == 0x13:
                br.s16()
            out.append(('gradient', m, stops))
        elif t in (0x40, 0x41, 0x42, 0x43):
            bid = br.u16(); m = br.matrix()
            out.append(('bitmap', bid, m, t))
        else:
            raise ValueError('fill style type %#x' % t)
    return out


def read_line_styles(br, shape_ver):
    n = br.u8()
    if n == 0xFF and shape_ver >= 2:
        n = br.u16()
    out = []
    for _ in range(n):
        if shape_ver >= 4:
            raise ValueError('DefineShape4 line styles not handled')
        w = br.u16(); out.append((w, br.rgb(shape_ver >= 3)))
    return out


def read_shape_records(br, shape_ver, fills, lines):
    """Return list of style groups: (fills, lines, edges); edges = (f0, f1, ln, pts) with
    pts = (x0,y0,x1,y1) straight or (x0,y0,cx,cy,x1,y1) curve. Styles index into the
    group's own fill/line arrays (1-based, 0 = none)."""
    br.align()
    nfb = br.ub(4); nlb = br.ub(4)
    groups = [(fills, lines, [])]
    x = y = 0
    f0 = f1 = ln = 0
    while True:
        if br.ub(1) == 0:
            flags = br.ub(5)
            if flags == 0:
                break
            new_styles, line_s, fill1_s, fill0_s, move = [(flags >> k) & 1 for k in (4, 3, 2, 1, 0)]
            if move:
                n = br.ub(5); x = br.sb(n); y = br.sb(n)
            if fill0_s:
                f0 = br.ub(nfb)
            if fill1_s:
                f1 = br.ub(nfb)
            if line_s:
                ln = br.ub(nlb)
            if new_styles:
                fills = read_fill_styles(br, shape_ver)
                lines = read_line_styles(br, shape_ver)
                br.align()
                nfb = br.ub(4); nlb = br.ub(4)
                groups.append((fills, lines, []))
                f0 = f1 = ln = 0
        else:
            if br.ub(1):        # straight
                n = br.ub(4) + 2
                if br.ub(1):
                    dx = br.sb(n); dy = br.sb(n)
                elif br.ub(1):
                    dx = 0; dy = br.sb(n)
                else:
                    dx = br.sb(n); dy = 0
                groups[-1][2].append((f0, f1, ln, (x, y, x + dx, y + dy)))
                x += dx; y += dy
            else:
                n = br.ub(4) + 2
                cdx = br.sb(n); cdy = br.sb(n); adx = br.sb(n); ady = br.sb(n)
                cx, cy = x + cdx, y + cdy
                nx, ny = cx + adx, cy + ady
                groups[-1][2].append((f0, f1, ln, (x, y, cx, cy, nx, ny)))
                x, y = nx, ny
    br.align()
    return groups


def reverse_edge(p):
    if len(p) == 4:
        return (p[2], p[3], p[0], p[1])
    return (p[4], p[5], p[2], p[3], p[0], p[1])


def chain(edges):
    """Join oriented edges into closed contours. Returns list of edge lists."""
    by_start = {}
    for i, e in enumerate(edges):
        by_start.setdefault((e[0], e[1]), []).append(i)
    used = [False] * len(edges)
    contours = []
    for i in range(len(edges)):
        if used[i]:
            continue
        used[i] = True
        cont = [edges[i]]
        start = (edges[i][0], edges[i][1])
        end = (edges[i][-2], edges[i][-1])
        while end != start:
            nxt = None
            for j in by_start.get(end, ()):
                if not used[j]:
                    nxt = j
                    break
            if nxt is None:
                break
            used[nxt] = True
            cont.append(edges[nxt])
            end = (edges[nxt][-2], edges[nxt][-1])
        contours.append(cont)
    return contours


def fmt(v):
    s = '%.3f' % v
    s = s.rstrip('0').rstrip('.')
    return s if s not in ('-0', '') else '0'


def path_ops(contours, close=True):
    out = []
    for cont in contours:
        x0, y0 = cont[0][0], cont[0][1]
        out.append('%s %s m' % (fmt(x0), fmt(y0)))
        cx_, cy_ = x0, y0
        for e in cont:
            if (e[0], e[1]) != (cx_, cy_):
                out.append('%s %s m' % (fmt(e[0]), fmt(e[1])))
            if len(e) == 4:
                out.append('%s %s l' % (fmt(e[2]), fmt(e[3])))
            else:
                x0_, y0_, qx, qy, x1, y1 = e
                c1x = x0_ + 2.0 / 3 * (qx - x0_); c1y = y0_ + 2.0 / 3 * (qy - y0_)
                c2x = x1 + 2.0 / 3 * (qx - x1); c2y = y1 + 2.0 / 3 * (qy - y1)
                out.append('%s %s %s %s %s %s c' % tuple(fmt(v) for v in (c1x, c1y, c2x, c2y, x1, y1)))
            cx_, cy_ = e[-2], e[-1]
        if close:
            out.append('h')
    return out


def glyph_sig(groups):
    """A glyph's outline as a hashable key, translated so its first point is the origin."""
    pts = [e for fills, lines, edges in groups for f0, f1, ln, e in edges]
    if not pts:
        return None
    x0, y0 = pts[0][0], pts[0][1]
    return tuple(tuple(v - (x0 if i % 2 == 0 else y0) for i, v in enumerate(e)) for e in pts)


def honest(font):
    """True when a font's code table is real text. FlashPaper writes some fonts (here the
    small labels of figures and wiring diagrams) with a per-font scrambled code table."""
    printable = [c for c in font['codes'] if c and c != 0x20]
    if not printable:
        return False
    return sum(1 for c in printable if 0x21 <= c <= 0x7E) / len(printable) > 0.95


def rgb_op(c, op):
    return '%s %s %s %s' % (fmt(c[0] / 255), fmt(c[1] / 255), fmt(c[2] / 255), op)


# ---------------------------------------------------------------- the document

class Doc:
    def __init__(self, path):
        b = open(path, 'rb').read()
        if b[:3] == b'CWS':
            b = b[:8] + zlib.decompress(b[8:])
        elif b[:3] != b'FWS':
            raise ValueError('not an SWF')
        self.version = b[3]
        self.d = b
        br = Bits(b, 8)
        self.frame_rect = br.rect()
        br.pos += 4
        self.chars = {}
        self.exports = {}
        self.jpeg_tables = None
        self.vars = {}
        self.actions = []
        self.warn = set()
        for code, p, ln in self.tags(br.pos, len(b)):
            self.tag(code, p, ln)

    def tags(self, pos, end):
        d = self.d
        while pos < end:
            cl, = struct.unpack_from('<H', d, pos); pos += 2
            code, ln = cl >> 6, cl & 0x3F
            if ln == 0x3F:
                ln, = struct.unpack_from('<I', d, pos); pos += 4
            yield code, pos, ln
            pos += ln
            if code == 0:
                break

    def tag(self, code, p, ln):
        d = self.d
        if code in (2, 22, 32):
            cid, = struct.unpack_from('<H', d, p)
            self.chars[cid] = ('shape', {2: 1, 22: 2, 32: 3}[code], p + 2, ln - 2)
        elif code == 39:
            cid, nf = struct.unpack_from('<HH', d, p)
            self.chars[cid] = ('sprite', p + 4, ln - 4)
        elif code in (11, 33):
            cid, = struct.unpack_from('<H', d, p)
            self.chars[cid] = ('text', 2 if code == 33 else 1, p + 2, ln - 2)
        elif code == 48:
            cid, = struct.unpack_from('<H', d, p)
            self.chars[cid] = ('font', self.parse_font2(p + 2, ln - 2))
        elif code in (6, 21, 35):
            cid, = struct.unpack_from('<H', d, p)
            if code == 35:
                alen, = struct.unpack_from('<I', d, p + 2)
                self.chars[cid] = ('jpeg', d[p + 6:p + 6 + alen], d[p + 6 + alen:p + ln])
            else:
                self.chars[cid] = ('jpeg', d[p + 2:p + ln], None)
        elif code == 8:
            self.jpeg_tables = d[p:p + ln]
        elif code in (20, 36):
            cid, = struct.unpack_from('<H', d, p)
            self.chars[cid] = ('lossless', 2 if code == 36 else 1, p + 2, ln - 2)
        elif code == 56:
            n, = struct.unpack_from('<H', d, p); q = p + 2
            for _ in range(n):
                cid, = struct.unpack_from('<H', d, q); q += 2
                e = d.index(b'\0', q)
                self.exports[d[q:e].decode('latin1')] = cid
                q = e + 1
        elif code == 12:
            self.actions.append(d[p:p + ln])
        elif code in (7, 34, 37, 10, 75):
            cid, = struct.unpack_from('<H', d, p)
            self.chars[cid] = ('ignored', code)

    # -------- fonts

    def parse_font2(self, p, ln):
        d = self.d
        flags = d[p]; q = p + 2
        nl = d[q]; name = d[q + 1:q + 1 + nl].decode('latin1', 'replace').rstrip('\0'); q += 1 + nl
        n, = struct.unpack_from('<H', d, q); q += 2
        wide_off = flags & 0x08
        wide_codes = flags & 0x04
        base = q
        if wide_off:
            offs = struct.unpack_from('<%dI' % n, d, q); q += 4 * n
            code_off, = struct.unpack_from('<I', d, q)
        else:
            offs = struct.unpack_from('<%dH' % n, d, q); q += 2 * n
            code_off, = struct.unpack_from('<H', d, q)
        glyphs = []
        for i in range(n):
            br = Bits(d, base + offs[i])
            try:
                groups = read_shape_records(br, 1, [('solid', (0, 0, 0, 255))], [])
            except Exception as e:  # noqa
                self.warn.add('glyph parse: %s' % e)
                groups = []
            glyphs.append(groups)
        q = base + code_off
        if wide_codes:
            codes = list(struct.unpack_from('<%dH' % n, d, q)); q += 2 * n
        else:
            codes = list(d[q:q + n]); q += n
        advances = None
        if flags & 0x80:
            q += 6   # ascent, descent, leading
            advances = list(struct.unpack_from('<%dh' % n, d, q))
        return {'name': name, 'glyphs': glyphs, 'codes': codes, 'adv': advances,
                'bold': bool(flags & 1), 'italic': bool(flags & 2)}

    # -------- page display lists

    def display_list(self, sprite_id):
        kind, p, ln = self.chars[sprite_id]
        dl = {}
        for code, q, l in self.tags(p, p + ln):
            if code == 26:
                br = Bits(self.d, q)
                flags = br.u8(); depth = br.u16()
                cid = br.u16() if flags & 0x02 else None
                m = br.matrix() if flags & 0x04 else None
                cx = br.cxform_alpha() if flags & 0x08 else None
                if flags & 0x10:
                    br.u16()
                if flags & 0x20:
                    br.string()
                clip = br.u16() if flags & 0x40 else None
                prev = dl.get(depth, {})
                ent = {'cid': cid if cid is not None else prev.get('cid'),
                       'm': m or prev.get('m') or (1, 0, 0, 1, 0, 0),
                       'cx': cx or prev.get('cx'), 'clip': clip}
                dl[depth] = ent
            elif code == 28:
                depth, = struct.unpack_from('<H', self.d, q)
                dl.pop(depth, None)
            elif code == 1:
                break
        return [dict(dl[k], depth=k) for k in sorted(dl)]


class Writer:
    """Accumulates PDF pages, images and Type3 fonts."""

    def __init__(self, doc, mode='map', charmap=None):
        """mode for fonts with a scrambled code table: 'text' (keep their codes), 'paths'
        (draw their glyphs as shapes, no text, for OCR to read) or 'map' (text, with the
        letters from charmap: glyph outline -> character)."""
        self.doc = doc
        self.mode = mode
        self.charmap = charmap or {}
        self.glyph_forms = {}  # (font cid, glyph index) -> (name, obj)
        self.pdf = pikepdf.new()
        self.images = {}      # cid -> (name, obj)
        self.fonts = {}       # (font cid, chunk) -> (name, obj)
        self.font_maps = {}   # font cid -> {glyph index: (chunk, code)}

    # -------- images

    def image(self, cid):
        if cid in self.images:
            return self.images[cid]
        ch = self.doc.chars[cid]
        pdf = self.pdf
        if ch[0] == 'jpeg':
            data = ch[1]
            data = data.replace(b'\xff\xd9\xff\xd8', b'', 1) if data.startswith(b'\xff\xd9\xff\xd8') else data
            if self.doc.jpeg_tables and data.startswith(b'\xff\xd8') and b'\xff\xc4' not in data[:2000]:
                t = self.doc.jpeg_tables
                t = t[:-2] if t.endswith(b'\xff\xd9') else t
                data = t + data[2:]
            data = re.sub(b'\\xff\\xd9\\xff\\xd8', b'', data, count=1) if data.count(b'\xff\xd8') > 1 else data
            w, h, ncomp = jpeg_size(data)
            obj = pikepdf.Stream(pdf, data)
            obj.Type = pikepdf.Name.XObject; obj.Subtype = pikepdf.Name.Image
            obj.Width = w; obj.Height = h; obj.BitsPerComponent = 8
            obj.ColorSpace = pikepdf.Name.DeviceGray if ncomp == 1 else pikepdf.Name.DeviceRGB
            obj.Filter = pikepdf.Name.DCTDecode
            if ch[2]:
                a = zlib.decompress(ch[2])
                sm = pikepdf.Stream(pdf, zlib.compress(a, 9))
                sm.Type = pikepdf.Name.XObject; sm.Subtype = pikepdf.Name.Image
                sm.Width = w; sm.Height = h; sm.BitsPerComponent = 8
                sm.ColorSpace = pikepdf.Name.DeviceGray; sm.Filter = pikepdf.Name.FlateDecode
                obj.SMask = sm
        else:
            _, ver, p, ln = ch
            d = self.doc.d
            fmt_, w, h = struct.unpack_from('<BHH', d, p)
            q = p + 5
            if fmt_ == 3:
                nc = d[q] + 1; q += 1
                raw = zlib.decompress(d[q:p + ln])
                csize = 4 if ver == 2 else 3
                pal = raw[:nc * csize]
                stride = (w + 3) & ~3
                rgb = bytearray(); alpha = bytearray()
                for y in range(h):
                    row = raw[nc * csize + y * stride: nc * csize + y * stride + w]
                    for i in row:
                        c = pal[i * csize:(i + 1) * csize]
                        rgb += c[:3]
                        alpha.append(c[3] if csize == 4 else 255)
            elif fmt_ == 5:
                raw = zlib.decompress(d[q:p + ln])
                rgb = bytearray(w * h * 3); alpha = bytearray(w * h)
                rgb[0::3] = raw[1::4]; rgb[1::3] = raw[2::4]; rgb[2::3] = raw[3::4]
                alpha[:] = raw[0::4] if ver == 2 else b'\xff' * (w * h)
                if ver == 2:   # un-premultiply
                    for i, a in enumerate(alpha):
                        if 0 < a < 255:
                            for k in range(3):
                                rgb[i * 3 + k] = min(255, rgb[i * 3 + k] * 255 // a)
            else:
                raise ValueError('lossless format %d' % fmt_)
            obj = pikepdf.Stream(pdf, zlib.compress(bytes(rgb), 9))
            obj.Type = pikepdf.Name.XObject; obj.Subtype = pikepdf.Name.Image
            obj.Width = w; obj.Height = h; obj.BitsPerComponent = 8
            obj.ColorSpace = pikepdf.Name.DeviceRGB; obj.Filter = pikepdf.Name.FlateDecode
            if any(a != 255 for a in alpha):
                sm = pikepdf.Stream(pdf, zlib.compress(bytes(alpha), 9))
                sm.Type = pikepdf.Name.XObject; sm.Subtype = pikepdf.Name.Image
                sm.Width = w; sm.Height = h; sm.BitsPerComponent = 8
                sm.ColorSpace = pikepdf.Name.DeviceGray; sm.Filter = pikepdf.Name.FlateDecode
                obj.SMask = sm
        name = '/Im%d' % cid
        self.images[cid] = (name, pdf.make_indirect(obj), w, h)
        return self.images[cid]

    # -------- Type3 fonts

    def font(self, fid, gi):
        """Return (resource name, byte code) for glyph gi of font fid."""
        font = self.doc.chars[fid][1]
        m = self.font_maps.setdefault(fid, {})
        if gi not in m:
            chunk = gi // 256
            m[gi] = (chunk, gi % 256)
        chunk, code = m[gi]
        key = (fid, chunk)
        if key not in self.fonts:
            self.fonts[key] = ('/F%d_%d' % (fid, chunk), None)
        return self.fonts[key][0], code

    def finish_fonts(self):
        pdf = self.pdf
        for (fid, chunk), (name, _) in list(self.fonts.items()):
            font = self.doc.chars[fid][1]
            n = len(font['glyphs'])
            lo, hi = chunk * 256, min(n, chunk * 256 + 256)
            procs = pikepdf.Dictionary()
            diffs = [0]
            widths = []
            tounicode = []
            minx = miny = 1e9; maxx = maxy = -1e9
            for gi in range(lo, hi):
                adv = font['adv'][gi] if font['adv'] else 0
                ops = ['%d 0 d0' % adv]
                edges = []
                for fills, lines, es in font['glyphs'][gi]:
                    for f0, f1, ln, pts in es:
                        if f1:
                            edges.append(pts)
                        if f0:
                            edges.append(reverse_edge(pts))
                        for v in pts[0::2]:
                            minx = min(minx, v); maxx = max(maxx, v)
                        for v in pts[1::2]:
                            miny = min(miny, v); maxy = max(maxy, v)
                if edges:
                    ops += path_ops(chain(edges))
                    ops.append('f')
                gname = 'g%d' % (gi - lo)
                procs[pikepdf.Name('/' + gname)] = pdf.make_indirect(pikepdf.Stream(pdf, '\n'.join(ops).encode()))
                diffs.append(pikepdf.Name('/' + gname))
                widths.append(adv)
                cp = font['codes'][gi]
                if not honest(font) and self.mode == 'map':
                    ch_ = self.charmap.get(glyph_sig(font['glyphs'][gi]))
                    cp = ord(ch_) if ch_ else (0x20 if glyph_sig(font['glyphs'][gi]) is None else 0)
                if cp:
                    tounicode.append('<%02X> <%04X>' % (gi - lo, cp))
            if minx > maxx:
                minx = miny = 0; maxx = maxy = 1024
            cmap = ('/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n'
                    '/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n'
                    '/CMapName /Adobe-Identity-UCS def /CMapType 2 def\n'
                    '1 begincodespacerange <00> <FF> endcodespacerange\n')
            for i in range(0, len(tounicode), 100):
                part = tounicode[i:i + 100]
                cmap += '%d beginbfchar\n%s\nendbfchar\n' % (len(part), '\n'.join(part))
            cmap += 'endcmap CMapName currentdict /CMap defineresource pop end end\n'
            fd = pikepdf.Dictionary(
                Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type3,
                FontBBox=[minx, miny, maxx, maxy],
                FontMatrix=[1 / 1024, 0, 0, 1 / 1024, 0, 0],
                CharProcs=procs,
                Encoding=pikepdf.Dictionary(Type=pikepdf.Name.Encoding, Differences=diffs),
                FirstChar=0, LastChar=hi - lo - 1, Widths=widths,
                ToUnicode=pdf.make_indirect(pikepdf.Stream(pdf, cmap.encode())),
                Resources=pikepdf.Dictionary(),
                Name=pikepdf.Name('/' + re.sub(r'[^A-Za-z0-9]', '', font['name'] or 'F') + str(fid)))
            self.fonts[(fid, chunk)] = (name, pdf.make_indirect(fd))

    # -------- drawing

    def draw(self, cid, m, out, res, depth=0):
        ch = self.doc.chars.get(cid)
        if ch is None:
            self.doc.warn.add('missing char %s' % cid)
            return
        kind = ch[0]
        if kind == 'shape':
            self.draw_shape(ch, m, out, res)
        elif kind == 'text':
            self.draw_text(ch, m, out, res)
        elif kind == 'sprite':
            # A placement with a clip depth is a mask: its shape clips every layer above it up
            # to that depth (FlashPaper uses them to crop figures and table cells). It becomes
            # a PDF clip path, held in a q..Q until the last layer it covers is drawn.
            clips = []                       # clip depths, innermost last
            for ent in self.doc.display_list(cid):
                while clips and ent['depth'] > clips[-1]:
                    clips.pop(); out.append('Q')
                if ent['clip']:
                    ops = self.clip_ops(ent['cid'], mat_mul(ent['m'], m))
                    if ops is None:
                        self.doc.warn.add('clip by a non-shape ignored')
                        continue
                    out.append('q'); out.extend(ops)
                    clips.append(ent['clip'])
                    continue
                if ent['cx']:
                    mult, add = ent['cx']
                    if mult != [256] * 4 or add != [0] * 4:
                        self.doc.warn.add('colour transform ignored %s %s' % (mult, add))
                self.draw(ent['cid'], mat_mul(ent['m'], m), out, res, depth + 1)
            out.extend('Q' * len(clips))
        elif kind == 'ignored':
            self.doc.warn.add('ignored tag %d' % ch[1])
        else:
            self.doc.warn.add('cannot place %s' % kind)

    def clip_ops(self, cid, m):
        """A shape's filled area as a clip path, drawn under matrix m and then m undone (a
        clip cannot be wrapped in its own q..Q: Q would drop it)."""
        ch = self.doc.chars.get(cid)
        if not ch or ch[0] != 'shape':
            return None
        _, ver, p, ln = ch
        br = Bits(self.doc.d, p)
        br.rect()
        fills = read_fill_styles(br, ver)
        lines = read_line_styles(br, ver)
        edges = []
        for fills_, lines_, es in read_shape_records(br, ver, fills, lines):
            for f0, f1, lnst, pts in es:
                if f1:
                    edges.append(pts)
                if f0:
                    edges.append(reverse_edge(pts))
        a, b, c, d, tx, ty = m
        det = a * d - b * c
        if not edges or abs(det) < 1e-12:
            return ['0 0 m h W n']            # an empty mask hides what it covers
        inv = (d / det, -b / det, -c / det, a / det, (c * ty - d * tx) / det, (b * tx - a * ty) / det)
        return [self.cm(m)] + path_ops(chain(edges)) + ['W n', self.cm(inv)]

    def cm(self, m):
        a, b, c, d, tx, ty = m
        return '%s %s %s %s %s %s cm' % tuple(fmt(v) for v in (a, b, c, d, tx, ty))

    def draw_shape(self, ch, m, out, res):
        _, ver, p, ln = ch
        br = Bits(self.doc.d, p)
        br.rect()
        fills = read_fill_styles(br, ver)
        lines = read_line_styles(br, ver)
        groups = read_shape_records(br, ver, fills, lines)
        out.append('q ' + self.cm(m))
        for fills, lines, edges in groups:
            per_fill = {}
            for f0, f1, lnst, pts in edges:
                if f1:
                    per_fill.setdefault(f1, []).append(pts)
                if f0:
                    per_fill.setdefault(f0, []).append(reverse_edge(pts))
            for fi in sorted(per_fill):
                style = fills[fi - 1]
                ops = path_ops(chain(per_fill[fi]))
                if style[0] == 'solid':
                    out.append(rgb_op(style[1], 'rg'))
                    out += ops
                    out.append('f')
                elif style[0] == 'gradient':
                    self.doc.warn.add('gradient fill drawn as its middle colour')
                    out.append(rgb_op(style[2][len(style[2]) // 2][1], 'rg'))
                    out += ops
                    out.append('f')
                else:
                    _, bid, bm, t = style
                    if bid == 0xFFFF or bid not in self.doc.chars:
                        continue
                    name, obj, w, h = self.image(bid)
                    res['XObject'][name] = obj
                    out.append('q')
                    out += ops
                    out.append('W n ' + self.cm(bm))
                    out.append('%d 0 0 -%d 0 %d cm %s Do Q' % (w, h, h, name))
            # lines, in drawing order
            cur = None; lastpt = None; buf = []
            def flush():
                if cur and buf:
                    w, col = lines[cur - 1]
                    out.append('%s w %s 1 J 1 j' % (fmt(max(w, 1)), rgb_op(col, 'RG')))
                    out.extend(buf); out.append('S')
            for f0, f1, lnst, pts in edges:
                if lnst != cur:
                    flush(); buf = []; cur = lnst; lastpt = None
                if not lnst:
                    continue
                if lastpt != (pts[0], pts[1]):
                    buf.append('%s %s m' % (fmt(pts[0]), fmt(pts[1])))
                buf.extend(path_ops([[pts]], close=False)[1:])
                lastpt = (pts[-2], pts[-1])
            flush()
        out.append('Q')

    def glyph_form(self, fid, gi):
        key = (fid, gi)
        if key not in self.glyph_forms:
            st = glyph_form_stream(self.pdf, self.doc.chars[fid][1]['glyphs'][gi])
            self.glyph_forms[key] = ('/G%d_%d' % (fid, gi), st)
        return self.glyph_forms[key]

    def draw_text(self, ch, m, out, res):
        tm, records = text_records(self.doc, ch)
        out.append('q ' + self.cm(mat_mul(tm, m)))
        for font, height, color, x, y, glyphs in records:
            if not glyphs or height == 0:
                continue
            fdef = self.doc.chars[font][1]
            out.append(rgb_op(color, 'rg'))
            # a glyph of a scrambled font is text only when its letter is known; otherwise it
            # is drawn as a shape, so it shows but adds no bogus character to the text
            shapes = []
            out.append('BT')
            out.append('1 0 0 1 %s %s Tm' % (fmt(x), fmt(y)))
            curname = None; parts = []
            def flush_tj():
                if parts:
                    out.append('[%s] TJ' % ' '.join(parts))
            for gi, adv in glyphs:
                if not self.is_text(fdef, gi):
                    shapes.append((gi, x))
                    parts.append(fmt(-adv / height * 1000))
                    x += adv
                    continue
                name, code = self.font(font, gi)
                res['Font'][name] = None
                if name != curname:
                    if curname:          # before the first Tf, keep pending shifts for after it
                        flush_tj(); parts.clear()
                    out.append('%s %s Tf' % (name, fmt(height)))
                    curname = name
                natural = (fdef['adv'][gi] if fdef['adv'] else 0) * height / 1024.0
                parts.append('<%02X>' % code)
                extra = adv - natural
                if abs(extra) > 1e-6:
                    parts.append(fmt(-extra / height * 1000))
                x += adv
            if curname:
                flush_tj()
            out.append('ET')
            s = height / 1024.0
            for gi, gx in shapes:
                name, obj = self.glyph_form(font, gi)
                res['XObject'][name] = obj
                out.append('q %s 0 0 %s %s %s cm %s Do Q' % (fmt(s), fmt(s), fmt(gx), fmt(y), name))
        out.append('Q')

    def is_text(self, fdef, gi):
        if self.mode == 'text' or honest(fdef):
            return True
        if self.mode == 'paths':
            return False
        sig = glyph_sig(fdef['glyphs'][gi])
        return sig is None or sig in self.charmap


def glyph_form_stream(pdf, groups):
    """A glyph outline (in its 1024-unit em, y down) as a Form XObject that fills with the
    current colour."""
    edges = []
    for fills, lines, es in groups:
        for f0, f1, ln, pts in es:
            if f1:
                edges.append(pts)
            if f0:
                edges.append(reverse_edge(pts))
    ops = path_ops(chain(edges)) + ['f'] if edges else []
    xs = [v for e in edges for v in e[0::2]] or [0]
    ys = [v for e in edges for v in e[1::2]] or [0]
    st = pikepdf.Stream(pdf, '\n'.join(ops).encode())
    st.Type = pikepdf.Name.XObject; st.Subtype = pikepdf.Name.Form
    st.BBox = [min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1]
    return pdf.make_indirect(st)


def text_records(doc, ch):
    """A DefineText's matrix and its records: (font, height, colour, x, y, [(glyph, advance)])."""
    _, ver, p, ln = ch
    br = Bits(doc.d, p)
    br.rect()
    tm = br.matrix()
    gbits = br.u8(); abits = br.u8()
    out = []
    font = None; height = 0; x = y = 0; color = (0, 0, 0, 255)
    while True:
        flags = br.u8()
        if flags == 0:
            break
        if flags & 0x08:
            font = br.u16()
        if flags & 0x04:
            color = br.rgb(ver == 2)
        if flags & 0x01:
            x = br.s16()
        if flags & 0x02:
            y = br.s16()
        if flags & 0x08:
            height = br.u16()
        n = br.u8()
        glyphs = []
        for _ in range(n):
            gi = br.ub(gbits); adv = br.sb(abits)
            glyphs.append((gi, adv))
        br.align()
        out.append((font, height, color, x, y, glyphs))
        x += sum(a for _, a in glyphs)
    return tm, out


def jpeg_size(data):
    i = 2
    while i < len(data):
        if data[i] != 0xFF:
            i += 1; continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2; continue
        seg, = struct.unpack_from('>H', data, i + 2)
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack_from('>HH', data, i + 5)
            return w, h, data[i + 9]
        i += 2 + seg
    raise ValueError('no JPEG SOF')


def flashpaper_vars(doc):
    """totalPages, documentWidth, documentHeight, dpi from the simple 'name = number' DoActions."""
    out = {}
    for a in doc.actions:
        mm = re.match(rb'\x96(..)\x00(\w+)\x00\x96\x05\x00\x01(....)\x1d', a, re.S)
        if mm:
            out[mm.group(2).decode()] = struct.unpack('<f', mm.group(3))[0]
    return out


def convert(src, dst, mode='map', charmap=None):
    doc = Doc(src)
    v = flashpaper_vars(doc)
    pages = sorted((int(k[4:]), cid) for k, cid in doc.exports.items() if re.fullmatch(r'page\d+', k))
    if not pages:
        raise SystemExit('no pageN sprites: not a FlashPaper document?')
    if 'totalPages' in v and int(v['totalPages']) != len(pages):
        doc.warn.add('totalPages %s but %d page sprites' % (v['totalPages'], len(pages)))
    w = Writer(doc, mode, charmap)
    # FlashPaper page sprites are drawn in document pixels (documentWidth x documentHeight at dpi);
    # the page's first shape is its white sheet, 0..documentWidth x 0..documentHeight
    dpi = v.get('dpi', 72.0)
    W_px, H_px = v['documentWidth'], v['documentHeight']
    scale = 72.0 / dpi                # document pixels -> points
    pw, ph = W_px * 72.0 / dpi, H_px * 72.0 / dpi
    page_objs = []
    for num, cid in pages:
        out = ['%s 0 0 %s 0 %s cm' % (fmt(scale), fmt(-scale), fmt(ph))]
        res = {'XObject': {}, 'Font': {}}
        w.draw(cid, (1, 0, 0, 1, 0, 0), out, res)
        page_objs.append((out, res))
    w.finish_fonts()
    for out, res in page_objs:
        resources = pikepdf.Dictionary()
        if res['XObject']:
            resources.XObject = pikepdf.Dictionary({k: v for k, v in res['XObject'].items()})
        if res['Font']:
            resources.Font = pikepdf.Dictionary({k: w.fonts[next(key for key, val in w.fonts.items() if val[0] == k)][1]
                                                 for k in res['Font']})
        page = pikepdf.Page(pikepdf.Dictionary(
            Type=pikepdf.Name.Page, MediaBox=[0, 0, pw, ph], Resources=resources,
            Contents=w.pdf.make_stream(zlib.compress('\n'.join(out).encode(), 9))))
        page.obj.Contents.Filter = pikepdf.Name.FlateDecode
        w.pdf.pages.append(page)
    w.pdf.save(dst, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    return len(pages), (pw, ph), sorted(doc.warn), v


# ---------------------------------------------------------------- letters of scrambled fonts

SPEC_EM = 28.0             # points per em on the specimen pages
SPEC_GAP = 56.0            # line pitch
SPEC_W, SPEC_H = 1800.0, 2400.0
SPEC_MARGIN = 40.0
SPEC_DPI = 200


def scrambled_runs(path, outlines, fontsets=None):
    """Distinct runs set in a scrambled font, as {(glyph signatures, advances in em): None};
    adds each glyph's outline to `outlines` (signature -> shape records). Only the outlines
    are kept, never the parsed file: holding every parsed section of a 162-file disc took
    12.8 GB before the first specimen page was drawn. And the same label ("0.5W") recurs
    thousands of times in a wiring section; one reading of each distinct run is all the
    vote needs."""
    doc = Doc(path)
    out = {}
    seen_fonts = set()
    for cid, ch in doc.chars.items():
        if ch[0] != 'text':
            continue
        _, recs = text_records(doc, ch)
        for font, height, color, x, y, glyphs in recs:
            if not glyphs or not height:
                continue
            f = doc.chars[font][1]
            if honest(f):
                continue
            if fontsets is not None and font not in seen_fonts:
                seen_fonts.add(font)
                fontsets.append(frozenset(s for s in map(glyph_sig, f['glyphs']) if s))
            sigs = []
            for gi, adv in glyphs:
                s = glyph_sig(f['glyphs'][gi])
                if s is not None and s not in outlines:
                    outlines[s] = f['glyphs'][gi]
                sigs.append(s)
            if sum(1 for s in sigs if s) < 2:
                continue
            out[(tuple(sigs), tuple(round(a / height, 3) for gi, a in glyphs))] = None
    return out


def _specimen(runs, outlines, pdf_path):
    """Draw runs one per line; return the (page, line) slot of each run (None if too wide)."""
    pdf = pikepdf.new()
    forms = {}
    pages, slots = [], []
    per_page = int((SPEC_H - 2 * SPEC_MARGIN) // SPEC_GAP)
    cur = None
    s = SPEC_EM / 1024.0
    for (sigs, advs), _ in runs:
        if sum(advs) * SPEC_EM > SPEC_W - 2 * SPEC_MARGIN:
            slots.append(None)
            continue
        if cur is None or cur['n'] == per_page:
            cur = {'ops': ['1 0 0 -1 0 %s cm 0 g' % fmt(SPEC_H)], 'res': {}, 'n': 0}
            pages.append(cur)
        base = SPEC_MARGIN + (cur['n'] + 1) * SPEC_GAP
        x = SPEC_MARGIN
        for sig, adv in zip(sigs, advs):
            if sig is not None:
                if sig not in forms:
                    forms[sig] = ('/G%d' % len(forms), glyph_form_stream(pdf, outlines[sig]))
                name, obj = forms[sig]
                cur['res'][name] = obj
                cur['ops'].append('q %s 0 0 %s %s %s cm %s Do Q' % (fmt(s), fmt(s), fmt(x), fmt(base), name))
            x += adv * SPEC_EM
        slots.append((len(pages) - 1, cur['n']))
        cur['n'] += 1
    for p in pages:
        pdf.pages.append(pikepdf.Page(pikepdf.Dictionary(
            Type=pikepdf.Name.Page, MediaBox=[0, 0, SPEC_W, SPEC_H],
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(p['res'])),
            Contents=pdf.make_stream('\n'.join(p['ops']).encode()))))
    pdf.save(pdf_path)
    return slots, len(pages)


def _ocr_lines(png):
    """Tesseract a specimen page; [(line centre y in px, text without spaces)]."""
    r = subprocess.run([shutil.which('tesseract') or 'tesseract', png, 'stdout', '-l', 'eng',
                        '--psm', '6', 'tsv'], capture_output=True, text=True, encoding='utf-8')
    lines = collections.defaultdict(list)
    for row in csv.DictReader(io.StringIO(r.stdout), delimiter='\t', quoting=csv.QUOTE_NONE):
        if row['level'] == '5' and row['text'].strip():
            lines[(row['block_num'], row['par_num'], row['line_num'])].append(
                (int(row['left']), int(row['top']), int(row['height']), row['text']))
    out = []
    for words in lines.values():
        words.sort()
        yc = sum(t + h / 2 for _, t, h, _ in words) / len(words)
        out.append((yc, ''.join(w for *_, w in words)))
    return out


def vote(runs, readings, fontsets=()):
    """runs: [((sigs, advs), ...)]; readings: per run, the text read or None; fontsets: the
    glyph outlines of each scrambled font. Returns ({outline: char}, stats).

    A letter claimed by two glyphs of one font keeps only the glyph with most votes for it;
    the others get no letter (they are drawn, but add no text). Measured on the 2006 disc:
    the fonts are full character sets, and a rare symbol seen in a few runs takes the nearest
    letter -- a bullet read as 'e' in 34 fonts, a plus-minus as '+', a times sign as 'x',
    micro as 'u', E-acute as 'E', eszett as 'R'."""
    votes = collections.defaultdict(collections.Counter)
    st = collections.Counter()
    for ((sigs, advs), _), text in zip(runs, readings):
        if text is None:
            st['not read'] += 1
            continue
        inked = [s for s in sigs if s]
        if len(text) != len(inked):
            st['length mismatch'] += 1
            continue
        st['read'] += 1
        for s, c in zip(inked, text):
            votes[s][c] += 1
    cmap = {}
    for s, v in votes.items():
        c, n = v.most_common(1)[0]
        cmap[s] = c
        if n / sum(v.values()) < 0.8:
            st['weak glyphs'] += 1
    for fs in fontsets:
        by = collections.defaultdict(list)
        for s in fs:
            if s in cmap:
                by[cmap[s]].append(s)
        for c, ss in by.items():
            if len(ss) > 1:
                ss.sort(key=lambda s: -votes[s][c])
                for s in ss[1:]:
                    if cmap.pop(s, None) is not None:
                        st['letter claimed twice in a font, dropped'] += 1
    st['glyphs'] = len({s for (sigs, _), _ in runs for s in sigs if s})
    st['mapped'] = len(cmap)
    return cmap, st


def _runs_of_file(path):
    outlines, fontsets = {}, []
    return path, scrambled_runs(path, outlines, fontsets), outlines, fontsets


def _render_and_read(args):
    """Render one specimen page and read it (runs in a worker process)."""
    import pypdfium2 as pdfium
    spec, i, png = args
    pdf = pdfium.PdfDocument(spec)
    pdf[i].render(scale=SPEC_DPI / 72.0, grayscale=True).to_pil().save(png)
    pdf.close()
    return _ocr_lines(png)


def build_charmap(paths, workdir, log=print, workers=None):
    """Parsing the files and rendering + reading the specimen pages both run in worker
    processes: one file at a time spent minutes per file on a 162-file disc."""
    os.makedirs(workdir, exist_ok=True)
    workers = workers or os.cpu_count()
    runs, outlines, fontsets = {}, {}, set()
    with cf.ProcessPoolExecutor(workers) as ex:
        for p, r, o, fs in ex.map(_runs_of_file, paths):
            runs.update(r)
            fontsets.update(fs)
            for k, v in o.items():
                outlines.setdefault(k, v)
            log('%s: %d distinct scrambled runs' % (os.path.basename(p), len(r)))
    runs = list(runs.items())
    if not runs:
        return {}, collections.Counter()
    spec = os.path.join(workdir, 'specimen.pdf')
    slots, npages = _specimen(runs, outlines, spec)
    log('%d distinct runs on %d specimen pages' % (len(runs), npages))
    jobs = [(spec, i, os.path.join(workdir, 'spec_%04d.png' % i)) for i in range(npages)]
    with cf.ProcessPoolExecutor(workers) as ex:
        ocr = list(ex.map(_render_and_read, jobs, chunksize=4))
    px = SPEC_DPI / 72.0
    by_slot = collections.defaultdict(list)
    for pi, lines in enumerate(ocr):
        for yc, text in lines:
            # a glyph's ink centre sits ~0.35 em above its baseline
            by_slot[(pi, round((yc / px + 0.35 * SPEC_EM - SPEC_MARGIN) / SPEC_GAP) - 1)].append(text)
    readings = []
    for sl in slots:
        got = by_slot.get(sl) if sl else None
        readings.append(got[0] if got and len(got) == 1 else None)
    # the readings are the slow part (minutes of OCR): keep them, to re-vote without re-reading
    ids = {}
    for (k, _) in runs:
        for g in k[0]:
            ids.setdefault(g, len(ids))
    with open(os.path.join(workdir, 'readings.json'), 'w', encoding='utf-8') as f:
        json.dump({'glyphs': [json.dumps(g) for g in ids],
                   'runs': [[[ids[g] for g in k[0]], t] for (k, _), t in zip(runs, readings)],
                   'fontsets': [[ids[g] for g in fs if g in ids] for fs in fontsets]}, f)
    return vote(runs, readings, fontsets)


def save_charmap(cmap, path):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({json.dumps(s): c for s, c in cmap.items()}, f)


def load_charmap(path):
    with open(path, encoding='utf-8') as f:
        return {tuple(tuple(e) for e in json.loads(k)): c for k, c in json.load(f).items()}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('convert', help='one FlashPaper .swf -> .pdf')
    c.add_argument('src'); c.add_argument('dst')
    c.add_argument('--charmap', help='JSON from the charmap command, for scrambled fonts')
    c.add_argument('--scrambled', choices=('map', 'paths', 'text'), default='map',
                   help="scrambled fonts: 'map' = text with the charmap's letters (glyphs it "
                        "lacks carry no text), 'paths' = draw as shapes, no text, 'text' = keep "
                        "their bogus codes")
    m = sub.add_parser('charmap', help='recover the letters of scrambled fonts by OCR vote')
    m.add_argument('out'); m.add_argument('workdir'); m.add_argument('swf', nargs='+')
    a = ap.parse_args(argv)
    if a.cmd == 'convert':
        cmap = load_charmap(a.charmap) if a.charmap else None
        n, size, warns, v = convert(a.src, a.dst, a.scrambled, cmap)
        print('%s: %d pages, %.0f x %.0f pt' % (os.path.basename(a.src), n, size[0], size[1]))
        for x in warns:
            print('  warning:', x)
    else:
        cmap, st = build_charmap(a.swf, a.workdir)
        save_charmap(cmap, a.out)
        print(dict(st))


if __name__ == '__main__':
    main()


