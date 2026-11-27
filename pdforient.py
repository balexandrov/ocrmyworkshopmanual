#!/usr/bin/env python3
"""Find and fix scanned pages whose /Rotate shows them sideways or upside down.

A scanner or converter sometimes stores an upright page image and then sets /Rotate on the page
as well: every viewer turns it, so the whole manual reads sideways. Measured on a 140-page
Hyundai Matrix body repair manual: /Rotate 270 on every page over an upright scan. Worse than
looking wrong, it defeats the OCR pass. This tool reads a page the way a viewer shows it, so
Tesseract saw sideways text and read nothing, and the audit kept the original (word recall 0.01).

How it decides, without trusting any single read:

- Only SCAN pages are looked at: a page that paints an image of at least a megapixel. A
  born-digital page is never turned.
- Pages are grouped by the /Rotate they carry, since a fault like the one above is a property of
  how a whole run of pages was stored. From each group a spread of up to `SAMPLE` pages is read
  by Tesseract's orientation detection (OSD) as a viewer shows them.
- A read counts only at OSD confidence >= `MIN_CONF`. Sparse pages (a contents page, a parts
  list) read weakly and sometimes wrongly (measured: 270 at 2.2 where 90 was right), and they
  are outvoted rather than trusted.
- A group is turned only when at least `MIN_VOTES` confident reads exist and at least `AGREE` of
  them name the SAME non-zero turn. Then every scan page of the group gets that turn, so the
  weak pages follow the book instead of each being guessed alone. Anything less certain is left
  exactly as it was.

The page image, its text layer and its annotations all live in page space, so changing /Rotate
turns them together: an existing OCR layer stays aligned.

This module holds the decision and the rewrite. Rendering and OSD are passed in as `read(index)`
-> (rotate, confidence) or None, so the caller decides how pages are rendered.
"""
from collections import Counter, defaultdict

SAMPLE = 8          # pages read per /Rotate group, at most
MIN_CONF = 5.0      # OSD orientation confidence a read needs to count
MIN_VOTES = 3       # confident reads needed before a group is turned
AGREE = 0.8         # share of the confident reads that must name the same turn
MIN_PIXELS = 1_000_000


def _rotate(page) -> int:
    """The page's /Rotate, inherited from its /Pages ancestors when the page sets none."""
    try:
        node, hops = page.obj, 0
        while node is not None and hops < 64:
            if '/Rotate' in node:
                return int(node['/Rotate']) % 360
            node, hops = node.get('/Parent'), hops + 1
    except Exception:
        pass
    return 0


def _paints_big_image(page) -> bool:
    try:
        xo = page.obj.get('/Resources', {}).get('/XObject', {})
        for n in xo.keys():
            x = xo[n]
            if x.get('/Subtype') == '/Image':
                if int(x.get('/Width', 0)) * int(x.get('/Height', 0)) >= MIN_PIXELS:
                    return True
    except Exception:
        return False
    return False


def scan_groups(pdf) -> dict:
    """{stored /Rotate: [page indexes of scan pages carrying it]}."""
    groups = defaultdict(list)
    for i, page in enumerate(pdf.pages):
        if _paints_big_image(page):
            groups[_rotate(page)].append(i)
    return dict(groups)


def spread(idxs, n=SAMPLE) -> list:
    """Up to n indexes spread evenly over `idxs`, both ends included."""
    if len(idxs) <= n:
        return list(idxs)
    step = (len(idxs) - 1) / (n - 1)
    return sorted({idxs[round(k * step)] for k in range(n)})


def parse_osd(text: str):
    """(rotate, confidence) from `tesseract ... --psm 0` output, or None."""
    rot = conf = None
    for line in (text or '').splitlines():
        k, _, v = line.partition(':')
        k = k.strip()
        try:
            if k == 'Rotate':
                rot = int(v.strip()) % 360
            elif k == 'Orientation confidence':
                conf = float(v.strip())
        except ValueError:
            return None
    return (rot, conf) if rot is not None and conf is not None else None


def decide(votes) -> int:
    """The turn (90/180/270) a group's confident reads agree on, else 0 (leave it)."""
    sure = [r for r, c in votes if c >= MIN_CONF]
    if len(sure) < MIN_VOTES:
        return 0
    turn, n = Counter(sure).most_common(1)[0]
    return turn if turn and n / len(sure) >= AGREE else 0


def plan(pdf, read) -> dict:
    """{'groups': {stored_rotate: turn}, 'pages': n_to_turn, 'read': n_reads}. `read(i)` gives
    (rotate, confidence) for page index i as a viewer shows it, or None."""
    out, reads, pages = {}, 0, 0
    for stored, idxs in scan_groups(pdf).items():
        votes, upright = [], 0
        for i in spread(idxs):
            v = read(i)
            reads += 1
            if v is None:
                continue
            votes.append(v)
            if v[0] == 0 and v[1] >= MIN_CONF:
                upright += 1
                if upright >= MIN_VOTES:      # this group reads upright: stop early
                    break
        turn = decide(votes)
        if turn:
            out[stored] = turn
            pages += len(idxs)
    return {'groups': out, 'pages': pages, 'read': reads}


def apply(pdf, groups: dict) -> int:
    """Turn every scan page of each planned group. Returns pages changed."""
    n = 0
    for stored, idxs in scan_groups(pdf).items():
        turn = groups.get(stored)
        if not turn:
            continue
        for i in idxs:
            # set on the page itself, 0 included: a value inherited from /Pages would
            # otherwise still apply to a page whose own key was simply removed
            pdf.pages[i].obj['/Rotate'] = (stored + turn) % 360
            n += 1
    return n


def note_for(res) -> str:
    if not res or not res.get('pages'):
        return ''
    turns = ', '.join(f'/Rotate {s} -> {(s + t) % 360}' for s, t in sorted(res['groups'].items()))
    return f' (page orientation fixed on {res["pages"]} pg: {turns})'
