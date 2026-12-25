#!/usr/bin/env python3
"""Clear a PDF's metadata: who made it, when, with what, and what the program left for itself.

Runs as the last step of a pass with `--clear-metadata`, or on its own:

    python pdfmeta.py FILE [FILE ...]            say what is there
    python pdfmeta.py FILE [FILE ...] --apply    clear it in place

What goes: the document information (/Info: title, author, creator, producer, dates, custom keys),
every XMP packet (the document's and those on pages, images and marked content) and /PieceInfo, the
private data an authoring program stores beside the page. What stays is everything a reader sees or
uses: pages, text, links, bookmarks, named destinations, page labels, form fields, language, tags.

It is opt-in, because a title can be worth keeping: some factory manuals carry their publication
code nowhere else. The result is written beside the file, checked against it (page count, every
page's decoded content and boxes, annotations, bookmarks) and only then put in its place.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys

try:
    import pikepdf
except ImportError:                                      # pragma: no cover
    pikepdf = None

KEYS = ('/Metadata', '/PieceInfo')


def clear(pdf) -> dict:
    """Delete the metadata of an open pikepdf.Pdf. {'info': keys, 'xmp': packets, 'private': dicts}"""
    st = {'info': 0, 'xmp': 0, 'private': 0}
    if pdf.trailer.get('/Info') is not None:
        try:
            st['info'] = max(1, len(pdf.docinfo.keys()))
        except Exception:
            st['info'] = 1                               # not a dictionary: goes all the same
        del pdf.trailer['/Info']

    def strip(o, seen):
        """The carrier itself and the direct dictionaries in it, which pdf.objects does not list."""
        if isinstance(o, pikepdf.Array):
            kids = list(o)
        elif isinstance(o, (pikepdf.Dictionary, pikepdf.Stream)):
            for k, name in zip(KEYS, ('xmp', 'private')):
                if k in o:
                    del o[k]
                    st[name] += 1
            kids = [v for _, v in o.items()]
        else:
            return
        if seen < 50:
            for v in kids:
                if isinstance(v, (pikepdf.Dictionary, pikepdf.Array)) and not v.is_indirect:
                    strip(v, seen + 1)
    for o in pdf.objects:
        strip(o, 0)
    return st


def _print(pdf) -> list:
    """What must be the same before and after."""
    def count(items):
        return sum(1 + count(i.children) for i in items)
    # not "with": leaving it writes the outline back, an empty /Outlines where there was none
    out = [len(pdf.pages), count(pdf.open_outline().root), sorted(k for k in pdf.Root.keys() if k not in KEYS)]
    for pg in pdf.pages:
        c = pg.obj.get('/Contents')
        h = hashlib.sha1()
        for s in (c if isinstance(c, pikepdf.Array) else [c]):
            if s is not None:
                h.update(s.read_bytes())
        res = pg.obj.get('/Resources')
        xo = res.get('/XObject') if res is not None else None
        out.append((h.hexdigest(), str(pg.mediabox), str(pg.obj.get('/Rotate', '')),
                    len(pg.obj.get('/Annots') or []), len(xo.keys()) if xo is not None else 0))
    return out


def clear_file(path, apply: bool = True) -> tuple:
    """(what was cleared, error). The file is replaced only when the result checks out; on an error
    it stays byte for byte as it was. An encrypted file is left alone (clearing would decrypt it)."""
    none = {'info': 0, 'xmp': 0, 'private': 0}
    path = os.path.abspath(str(path))
    part = path + '.nometa'
    try:
        with pikepdf.open(path) as pdf:
            if pdf.is_encrypted:
                return none, 'encrypted'
            before = _print(pdf)
            st = clear(pdf)
            if not any(st.values()) or not apply:
                return st, ''
            pdf.save(part, object_stream_mode=pikepdf.ObjectStreamMode.generate)
        with pikepdf.open(part) as chk:
            if _print(chk) != before:
                raise ValueError('the result differs from the file in more than metadata')
            if any(clear(chk).values()):
                raise ValueError('metadata is left in the result')
        os.replace(part, path)
        return st, ''
    except Exception as exc:
        try:
            os.unlink(part)
        except OSError:
            pass
        return none, str(exc)[:160]


def note_for(st: dict) -> str:
    n = [f'{st[k]} {what}' for k, what in (('info', 'info keys'), ('xmp', 'XMP packets'),
                                           ('private', 'private data')) if st[k]]
    return f' (metadata cleared: {", ".join(n)})' if n else ''


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('files', nargs='+')
    ap.add_argument('--apply', action='store_true', help='clear in place (default: only report)')
    a = ap.parse_args()
    bad = 0
    for f in a.files:
        st, err = clear_file(f, a.apply)
        bad += bool(err)
        print(f, 'FAILED: ' + err if err else
              (note_for(st).strip() or 'no metadata').replace('cleared', 'cleared' if a.apply else 'found'))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
