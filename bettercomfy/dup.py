"""Finds pictures that look the same or alike by comparing them (small fingerprints of each one; no AI, nothing leaves
the PC). Nothing is ever deleted here: look-alikes only get the same stack number.

Two fingerprints per picture:
- the outline: is each pixel of a tiny grey version brighter than the one next to it (64 bits). Nearly the same
  outline is the same picture, maybe saved again or a little changed.
- the look: where light, dark and the colours sit in a very blurred 4 x 4 version (brightness and contrast taken out,
  so a lighter or darker version still matches), and which colours it has. Alike there is the same scene drawn again:
  another face angle, a hand moved, a slightly other light."""
import uuid

import numpy as np
from PIL import Image, ImageFilter

MAX_DIST = 4                            # of 64 bits: near-identical only
# how strict: (outline only?, the most the look may differ, the most the colours may differ, how much more contrast
# one may have than the other)
LEVELS = {"same": (True, 0, 0, 0), "alike": (False, 0.42, 0.3, 1.6), "loose": (False, 0.56, 0.4, 2.0)}
DEFAULT = "alike"
NAMES = {"same": "Same picture", "alike": "Look-alikes", "loose": "Loosely alike"}
TIPS = {"same": "Only the same picture, saved again or barely changed",
        "alike": "Also the same scene drawn again: another face angle, a hand moved, other light",
        "loose": "Also the same character or setting in another pose. Stacks more, check them before deleting"}


def _square(im):
    w, h = im.size
    s = min(w, h)                       # the middle square: a slightly other crop or frame matters less
    return im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))


def _hash(im):
    px = list(im.convert("L").resize((9, 8), Image.BILINEAR).getdata())
    h = 0
    for y in range(8):
        for x in range(8):
            h = (h << 1) | (px[y * 9 + x] > px[y * 9 + x + 1])
    return h


def fingerprint(path):
    """64 bits: is each pixel of a tiny grey version brighter than the one next to it."""
    with Image.open(path) as im:
        return _hash(im)


def _look(im):
    """(layout, colours, contrast): the first two unit vectors, so a dot product says how alike two are."""
    sq = _square(im.convert("RGB")).resize((96, 96), Image.BILINEAR)
    ycc = np.asarray(sq.filter(ImageFilter.GaussianBlur(8)).convert("YCbCr").resize((4, 4), Image.BOX), np.float32)
    parts = []
    for k in range(3):
        a = ycc[..., k].ravel()
        a = a - a.mean()
        n = np.linalg.norm(a)
        parts.append(a / n if n > 4.0 else np.zeros_like(a))     # a channel that is all one value says nothing
    lay = np.concatenate(parts)
    lay /= max(1e-6, np.linalg.norm(lay))
    hsv = np.asarray(sq.convert("HSV"), np.int32).reshape(-1, 3)
    sat = hsv[:, 1] > 40
    hist = np.zeros(19, np.float32)
    hist[:18] = np.bincount(hsv[sat, 0] * 18 // 256, minlength=18)
    hist[18] = (~sat).sum() * 0.5       # grey: counts, a little
    hist = np.sqrt(hist / max(1.0, hist.sum()))
    return lay, hist, max(1.0, float(np.asarray(sq.convert("L"), np.float32).std()))


def _flat(h):
    """A plain colour has hardly any edges: all such pictures would look alike."""
    return h.bit_count() < 6 or h.bit_count() > 58


def groups(entries, progress=None, cancel=None, load=None, level=DEFAULT):
    """[[entry, …], …]: the stacks. Same kind only (a picture is never stacked with a video). load(entry): where its
    picture comes from (a path or an open file), when it is not its thumbnail or file (the vault)."""
    only_outline, *most = LEVELS.get(level, LEVELS[DEFAULT])
    prints = []
    for i, e in enumerate(entries):
        if cancel and cancel():
            return []
        try:
            with Image.open(load(e) if load else (e.get("thumb") or e["file"])) as im:
                im.load()
                h = _hash(im)
                look = None if only_outline else _look(im)
        except Exception:
            continue
        if not _flat(h):
            prints.append((e, h, look))
        if progress and i % 25 == 0:
            progress(i, len(entries))
    if only_outline:
        return _same(prints)
    return _alike(prints, most)


def _same(prints):
    roots = _roots(prints)
    out = {}
    for i, (e, _h, _l) in enumerate(prints):
        out.setdefault(roots[i], []).append(e)
    return [g for g in out.values() if len(g) > 1]


def _roots(prints):
    """For each print: which near-identical group it is in (a number shared by the group)."""
    parent = list(range(len(prints)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    # two prints at most 4 bits apart agree completely on at least one of 5 slices of the 64 bits
    buckets = {}
    for i, (e, h, _l) in enumerate(prints):
        for band in range(5):
            key = (band, e.get("kind"), (h >> (band * 13)) & 0x1FFF)
            for j in buckets.setdefault(key, []):
                if (h ^ prints[j][1]).bit_count() <= MAX_DIST:
                    parent[find(i)] = find(j)
            buckets[key].append(i)
    return [find(i) for i in range(len(prints))]


def _alike(prints, limits):
    """Each stack is built around one picture: only what looks like that one joins (no chains of
    a-like-b-like-c that end with pictures that have nothing to do with each other)."""
    n = len(prints)
    if n < 2:
        return []
    lay = np.stack([p[2][0] for p in prints])
    col = np.stack([p[2][1] for p in prints])
    con = np.array([p[2][2] for p in prints], np.float32)
    most, most_col, most_con = limits
    kinds = np.array([hash(p[0].get("kind")) for p in prints])
    same = np.array(_roots(prints))
    taken = np.zeros(n, bool)
    out = []
    for i in range(n):
        if taken[i]:
            continue
        cdiff = np.sqrt(np.clip(1.0 - col @ col[i], 0.0, 1.0))
        diff = (1.0 - lay @ lay[i]) + 0.5 * cdiff
        contrast = np.maximum(con, con[i]) / np.minimum(con, con[i])
        ok = (diff <= most) & (cdiff <= most_col) & (contrast <= most_con) & ~taken & (kinds == kinds[i])
        ok |= (same == same[i]) & ~taken            # the same picture always counts
        ok[i] = True
        members = np.nonzero(ok)[0]
        if len(members) > 1:
            taken[members] = True
            out.append([prints[j][0] for j in members])
    return out


def new_id():
    return uuid.uuid4().hex[:8]
