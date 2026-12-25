"""Fast text finding on a captured screen: own line detection, one-line OCR on a few threads, and a per-line pixel cache."""

from __future__ import annotations

import ctypes
import difflib
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .perception import _LibTesseractEngine

TILE = 16
EDGE = 24  # smallest step in brightness (of 255) that counts as part of a letter
_WORKERS = max(2, min(4, (os.cpu_count() or 2) // 2))
_local = threading.local()
_exec: ThreadPoolExecutor | None = None
_exec_lock = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    global _exec
    with _exec_lock:
        if _exec is None:
            _exec = ThreadPoolExecutor(_WORKERS, thread_name_prefix="ocr")
        return _exec


def _engine() -> _LibTesseractEngine:
    eng = getattr(_local, "eng", None)
    if eng is None:
        try:
            # One line of text is too little work to share. Left alone, Tesseract starts a team of threads in each of our
            # threads, and on a busy machine they mostly wait for each other: 25 s instead of 0.25 s was measured. The
            # environment variable for this is only read if it is set before the first library that uses OpenMP loads.
            ctypes.CDLL("libgomp.so.1").omp_set_max_active_levels(0)  # it asks for 4 threads by name, so a plain limit is ignored
        except (OSError, AttributeError):
            pass
        eng = _local.eng = _LibTesseractEngine()
    return eng


def warm() -> None:
    import numpy as np

    blank = np.full((40, 120), 255, np.uint8)
    for _ in range(_WORKERS * 2):
        _pool().submit(_tsv, blank)


def _tsv(gray: Any, psm: int = 7) -> str:
    from PIL import Image

    return _engine().get_tsv(Image.fromarray(gray), psm) or ""


def changed_tiles(a: Any, b: Any) -> Any:
    """Boolean tile grid: True where the two frames differ visibly. Runs on every look at the screen."""
    import numpy as np

    h, w = b.shape[:2]
    grid = np.zeros(((h + TILE - 1) // TILE, (w + TILE - 1) // TILE), bool)
    if a.shape != b.shape:
        return ~grid
    rows = np.flatnonzero((a.view(np.uint32)[..., 0] != b.view(np.uint32)[..., 0]).any(axis=1))
    if not len(rows):
        return grid
    y0, y1 = int(rows[0]) // TILE * TILE, min(h, (int(rows[-1]) // TILE + 1) * TILE)
    a, b = a[y0:y1], b[y0:y1]
    d = np.maximum(a, b)
    d -= np.minimum(a, b)
    px = (d.view(np.uint32)[..., 0] & 0x00FFFFFF).view(np.uint8).reshape(d.shape) > 10
    px = px.view(np.uint32)[..., 0] != 0
    t = np.logical_or.reduceat(np.logical_or.reduceat(px, np.arange(0, y1 - y0, TILE), axis=0), np.arange(0, w, TILE), axis=1)
    grid[y0 // TILE:y0 // TILE + len(t)] = t
    return grid


def is_blank(px: Any) -> bool:
    """
    A window that has not drawn anything yet: one flat colour, or two with a straight edge between them if what the app
    gave does not fill the window. A lone prompt or caret is something.
    """
    import numpy as np

    h, w = (n // TILE * TILE for n in px.shape[:2])
    t = px[:h:2, :w:2, 1].reshape(h // TILE, TILE // 2, w // TILE, TILE // 2)
    drawn = t.max(axis=(1, 3)).astype(np.int16) - t.min(axis=(1, 3)) > 24
    if not drawn.any():
        return True
    (y, x), (H, W) = (int(np.flatnonzero(drawn.any(axis=k)).max()) for k in (1, 0)), drawn.shape
    below, beside = drawn[y, :x + 1].all(), drawn[:y + 1, x].all()
    if not (below and beside and min(x, y) > 3 or below and x + 1 == W or beside and y + 1 == H):
        return False
    drawn[y, :x + 1] = drawn[:y + 1, x] = False
    return not drawn.any()


def thumb(a: Any) -> Any:
    """The screen as one brightness per tile: enough to tell whether it is back to what it was."""
    h, w = (n // TILE * TILE for n in a.shape[:2])
    return a[:h:4, :w:4, 1].reshape(h // TILE, TILE // 4, w // TILE, TILE // 4).mean(axis=(1, 3)).astype("u1")


def faded(a: Any, x: float, y: float) -> bool:
    """Whether what is at this place is drawn pale and without colour, the way a control that is switched off is."""
    p = a[max(0, int(y) - 11):int(y) + 11, max(0, int(x) - 13):int(x) + 13, :3].astype("i2")
    if p.size < 600:
        return False
    import numpy as np

    lum = p.mean(axis=2)
    off = float(np.percentile(np.abs(lum - np.median(lum)), 98))
    return 12 < off < 105 and float(np.percentile(p.max(axis=2) - p.min(axis=2), 97)) < 30


def tiles_bbox(t: Any, w: int, h: int) -> tuple[int, int, int, int] | None:
    import numpy as np

    ys, xs = np.where(t)
    if not len(ys):
        return None
    x0, y0 = int(xs.min()) * TILE, int(ys.min()) * TILE
    return x0, y0, min(w, (int(xs.max()) + 1) * TILE) - x0, min(h, (int(ys.max()) + 1) * TILE) - y0


def grey(px: Any) -> Any:
    import numpy as np
    from PIL import Image

    h, w = px.shape[:2]
    return np.asarray(Image.frombuffer("RGB", (w, h), px.tobytes(), "raw", "BGRX", w * 4, 1).convert("L"))


def _ink(g: Any) -> tuple[Any, Any, Any]:
    """
    Pixels next to a visible step in brightness. Says nothing about the background, so any theme or highlight works.
    Also the ones that can belong to an upright or a level line: a step across it, none along it. Letters have both.
    """
    import numpy as np

    v = g.astype(np.int16)
    dx, dy = np.zeros(v.shape, bool), np.zeros(v.shape, bool)
    dx[:, :-1] = np.abs(np.diff(v, axis=1)) > EDGE
    dy[:-1] = np.abs(np.diff(v, axis=0)) > EDGE
    return dx | dy, dx & ~dy, dy & ~dx


def _flatten(g: Any) -> tuple[Any, int, int, int] | None:
    """
    One line as dark text on white, how far its corner moved in, and its background. The background is the line's own most common
    brightness, so a highlight that fits tightly around the words reads as well as plain text.
    """
    import numpy as np

    v = g.astype(np.int32)
    # Counted without the rim: around a short highlighted word there is more page than highlight.
    core = g[4:-4, 4:-4] if min(g.shape) >= 14 else g
    n = np.bincount(core.ravel(), minlength=256)
    near = np.convolve(n, np.ones(9, np.int64), "same")
    bg = int(np.argmax(near + n))
    if max(near[bg] / core.size, np.count_nonzero(np.abs(v - bg) <= 4) / v.size) < 0.35:
        return None
    d = np.abs(v - bg)
    is_bg = d <= 6
    # What lies beyond the edge of a button or a highlight has no background in it at all. Cut that off.
    ys, xs = np.flatnonzero(is_bg.mean(axis=1) > 0.12), np.flatnonzero(is_bg.mean(axis=0) > 0.12)
    if len(ys) < 5 or len(xs) < 5:
        return None
    y0, y1, x0, x1 = int(ys[0]), int(ys[-1]) + 1, int(xs[0]), int(xs[-1]) + 1
    d, is_bg = d[y0:y1, x0:x1].copy(), is_bg[y0:y1, x0:x1]
    # Rounded buttons leave a piece of the outside in each corner, which would read as a bracket.
    for vf in (1, -1):
        for hf in (1, -1):
            c, last = is_bg[::vf, ::hf], len(d)
            for y in range(len(d) // 2):
                run = int(np.argmax(c[y])) if c[y].any() else c.shape[1]
                if not 0 < run <= last:
                    break
                d[::vf, ::hf][y, :run] = 0
                last = run
    # Stretch to full contrast per stretch of the line, so a pale word next to a black one stays readable.
    pk = np.pad(d.max(axis=0), 14, mode="edge")
    pk = np.lib.stride_tricks.sliding_window_view(pk, 29).max(axis=1)
    out = (255 - np.clip(d * 255 // np.maximum(pk, 24), 0, 255)).astype(np.uint8)
    dark = out < 150
    ys, xs = np.flatnonzero(dark.any(axis=1)), np.flatnonzero(dark.any(axis=0))
    if not len(ys):
        return None
    a, b, c, e = max(0, int(ys[0]) - 3), int(ys[-1]) + 4, max(0, int(xs[0]) - 3), int(xs[-1]) + 4
    return out[a:b, c:e], x0 + c, y0 + a, bg


def _stretch(g: Any) -> Any:
    """For lines without one clear background (a gradient, a picture): distance from the smoothed surroundings."""
    import numpy as np
    from PIL import Image, ImageFilter

    bg = np.asarray(Image.fromarray(g).filter(ImageFilter.MedianFilter(15)), np.int32)
    d = np.abs(g.astype(np.int32) - bg)
    return (255 - np.clip(d * 255 // max(28, int(d.max())), 0, 255)).astype(np.uint8)


def _smear(m: Any, n: int, axis: int, both: bool) -> Any:
    """
    True at i where m is True for all (`both`) or any of the n pixels from i on. Doubling the reach each time makes this
    a handful of passes over bytes, whatever n is.
    """
    import numpy as np

    r, reach = m.copy(), 1
    size = m.shape[axis]
    while reach < n:
        d = min(reach, n - reach)
        head, tail = (slice(None, size - d), slice(d, None)) if axis else ((slice(None, size - d),), (slice(d, None),))
        if axis:
            head, tail = (slice(None), head), (slice(None), tail)
        nxt = r.copy() if not both else np.zeros_like(r)
        (np.logical_and if both else np.logical_or)(r[head], r[tail], out=nxt[head])
        r, reach = nxt, reach + d
    return r


def _long_runs(m: Any, n: int, axis: int) -> Any:
    """Pixels that sit in a straight run of at least n: box borders, rules and underlines, never letters."""
    import numpy as np

    if m.shape[axis] <= n:
        return np.zeros_like(m)
    starts = _smear(m, n, axis, True)
    if not starts.any():
        return starts
    flip = (slice(None), slice(None, None, -1)) if axis else (slice(None, None, -1),)
    return _smear(starts[flip], n, axis, False)[flip]


def _split_at_borders(ink: Any, x0: int, y0: int, x1: int, y1: int) -> list[tuple[int, int, int, int]]:
    """
    Neighbouring buttons and fields touch, so they arrive as one box. A column inked over the full height is a border
    if the rest of the box is clearly shorter without it; if the height stays the same it was a letter such as l.
    """
    import numpy as np

    h = y1 - y0
    whole = [(x0, y0, x1, y1)]
    if h < 15 or x1 - x0 < 12:
        return whole
    sub = ink[y0:y1, x0:x1]
    full = sub.mean(axis=0) >= 0.8
    if not full.any():
        return whole
    cut = full | np.roll(full, 1) | np.roll(full, -1)
    # Between two cuts there is a word. A cut is a border if it overshoots the words beside it above AND below;
    # the stem of an l, or the f in "modified", ends where its neighbours end.
    edges = np.flatnonzero(np.diff(np.pad(~cut, 1).astype(np.int8))).tolist()
    words = []
    for a, b in zip(edges[::2], edges[1::2]):
        rows = sub[:, a:b].sum(axis=1)
        if b - a >= 5 and rows.any():
            ys = np.flatnonzero(rows > 0.12 * rows.max())
            words.append([a, int(ys[0]), b, int(ys[-1]) + 1])

    def border(a: int, b: int, *beside: list[int]) -> bool:
        line = np.flatnonzero(sub[:, a:b].mean(axis=1) > 0.3)
        return len(line) > 0 and line[0] <= min(q[1] for q in beside) - 2 and line[-1] + 1 >= max(q[3] for q in beside) + 2

    parts: list[list[int]] = []
    for q in words:
        if parts and not border(parts[-1][2], q[0], parts[-1], q):
            p = parts[-1]
            parts[-1] = [p[0], min(p[1], q[1]), q[2], max(p[3], q[3])]
        else:
            parts.append(q)
    if not parts:
        return whole
    if parts[0][0] > 0 and not border(0, parts[0][0], parts[0]):
        parts[0][0] = 0
    if parts[-1][2] < x1 - x0 and not border(parts[-1][2], x1 - x0, parts[-1]):
        parts[-1][2] = x1 - x0
    out = []
    for a, y, b, z in parts:
        xs = np.flatnonzero(sub[y:z, a:b].any(axis=0))
        if len(xs) and z - y >= 5:
            out.append((x0 + a + int(xs[0]), y0 + y, x0 + a + int(xs[-1]) + 1, y0 + z))
    return out or whole


def text_boxes(g: Any) -> list[tuple[int, int, int, int]]:
    """Boxes (x0, y0, x1, y1) shaped like a line of text."""
    ink = _ink(g)
    big: list[tuple[int, int, int, int]] = []
    boxes = _segment(*ink, 34, 30, big)

    def again(x0: int, y0: int, x1: int, y1: int, high: float) -> list[tuple[int, int, int, int]]:
        """The same area with shorter lines taken for borders."""
        x0, y0, x1, y1 = max(0, x0 - 2), max(0, y0 - 2), x1 + 2, y1 + 2
        inner = _segment(*(m[y0:y1, x0:x1] for m in ink), 15, 18)
        return [(x0 + a, y0 + b, x0 + c, y0 + d) for a, b, c, d in inner if c - a >= 14 and 11 <= d - b <= high]

    extra, stacks = [], set()
    for x0, y0, x1, y1 in boxes:
        # A tall box is a heading or a word stuck to its button's edge. Offer the inside as a second candidate.
        if y1 - y0 >= 24 and x1 - x0 >= 24:
            found = again(x0, y0, x1, y1, 0.8 * (y1 - y0))
            if found and max(q[1] for q in found) + 4 >= min(q[3] for q in found):
                stacks.add((x0, y0, x1, y1))  # several lines, one below the other: only they count
            extra += found
    boxes = [b for b in boxes if b not in stacks]
    if big:
        # Touching cells of a table or a stack of buttons hang together by their borders. Their text is still in there.
        cells: dict[int, list[tuple[int, int, int, int]]] = {}
        for q in boxes:
            for r in range(q[1] // 32, q[3] // 32 + 1):
                cells.setdefault(r, []).append(q)
        for q in again(min(b[0] for b in big), min(b[1] for b in big), max(b[2] for b in big), max(b[3] for b in big), 40):
            cx, cy = (q[0] + q[2]) / 2, (q[1] + q[3]) / 2
            if not any(o[0] <= cx <= o[2] and o[1] <= cy <= o[3] for o in cells.get(int(cy) // 32, ())):
                extra.append(q)
    return boxes + extra


def _blobs(row: Any, start: Any, end: Any, wide: int) -> list[list[int]]:
    """Boxes (x0, y0, x1, y1) around runs of pixels that touch from row to row. Runs come in reading order."""
    import numpy as np

    n = len(row)
    if not n:
        return []
    above = (row - 1) * wide
    lo = np.searchsorted(row * wide + end, above + start, "right")
    k = np.maximum(np.searchsorted(row * wide + start, above + end, "left") - lo, 0)
    a = np.repeat(np.arange(n), k)
    b = np.arange(len(a)) - np.repeat(np.cumsum(k) - k, k) + np.repeat(lo, k)
    lab = np.arange(n)
    while True:  # every touching pair agrees on the smaller number, then every run follows its number down
        p, q = lab[a], lab[b]
        if (p == q).all():
            break
        np.minimum.at(lab, np.maximum(p, q), np.minimum(p, q))
        while (nxt := lab[lab]).tobytes() != lab.tobytes():
            lab = nxt
    order = np.argsort(lab, kind="stable")
    cut = np.flatnonzero(np.diff(lab[order], prepend=-1))
    rows = row[order]
    return np.stack([np.minimum.reduceat(start[order], cut), np.minimum.reduceat(rows, cut), np.maximum.reduceat(end[order], cut), np.maximum.reduceat(rows, cut) + 1], 1).tolist()


def _segment(raw: Any, upright: Any, level: Any, tall: int, wide: int, big: list[tuple[int, int, int, int]] | None = None) -> list[tuple[int, int, int, int]]:
    import numpy as np

    h, w = raw.shape
    ink = raw & ~(_long_runs(upright, tall, 0) | _long_runs(level, wide, 1))
    g = 5
    m = np.zeros((h, w + 2 * g + 1), bool)  # any ink from g pixels before to g - 1 after
    m[:, g + 1:g + 1 + w] = ink
    m = _smear(m, 2 * g, 1, False)[:, 1:w + 1]
    # Label connected runs row by row.
    e = np.zeros((h, w + 2), bool)
    e[:, 1:-1] = m
    at = np.flatnonzero(e[:, 1:] != e[:, :-1])  # starts and ends take turns
    sy, sx = np.divmod(at[::2], w + 1)
    ex = at[1::2] % (w + 1)
    out, bars = [], []
    for x0, y0, x1, y1 in _blobs(sy, sx, ex, w + 1):
        bh = y1 - y0
        if bh < 5 and 2 * g + 4 <= x1 - x0 <= 2 * g + 16:
            bars.append((x0 + g - 1, y0, x1 - g + 1, y1))
        if big is not None and bh > 34 and x1 - x0 > 24:
            big.append((x0, y0, x1, y1))
        if not 5 <= bh <= 90 or x1 - x0 < 2 * g + 1 or (x1 - x0) < 0.5 * bh:
            continue
        fill = float(ink[y0:y1, x0:x1].mean())
        if 0.06 < fill < 0.8:
            out += _split_at_borders(ink, x0 + g - 1, y0, x1 - g + 1, y1)
    # An underscore or dash with a word close on both sides belongs to them: file_01.txt
    for a, b, c, d in bars:
        lt = next((q for q in out if -3 <= a - q[2] <= 6 and q[1] < b and d <= q[3] + 6), None)
        rt = next((q for q in out if -3 <= q[0] - c <= 6 and q[1] < b and d <= q[3] + 6), None)
        if lt and rt:
            out.remove(lt)
            out.append((lt[0], lt[1], c, max(lt[3], d)))
    # Join pieces of one line (dots of an i, words with a normal gap) so they are read in context.
    out.sort(key=lambda b: (b[1] + b[3], b[0]))
    merged: list[list[int]] = []
    solid = _long_runs(upright, 15, 0)
    for b in sorted(out, key=lambda b: b[0]):
        for q in merged:
            if not -4 <= b[0] - q[2] <= 9:
                continue
            ov = min(q[3], b[3]) - max(q[1], b[1])
            if ov > 0.5 * min(q[3] - q[1], b[3] - b[1]) and not solid[(q[1] + q[3]) // 2, max(0, q[2]):b[0]].any() and max(q[3], b[3]) - min(q[1], b[1]) <= 1.5 * max(q[3] - q[1], b[3] - b[1]):
                q[0], q[1], q[2], q[3] = min(q[0], b[0]), min(q[1], b[1]), max(q[2], b[2]), max(q[3], b[3])
                break
        else:
            merged.append(list(b))
    return [(max(0, x0 - 3), max(0, y0 - 3), min(w, x1 + 3), min(h, y1 + 3)) for x0, y0, x1, y1 in merged]


def _read_box(g: Any) -> list[tuple[str, float, float, float, float, float, int]]:
    """OCR one line. Word boxes are relative to the crop that was passed in."""
    import numpy as np
    from PIL import Image

    crop, ox, oy, bg = _flatten(g) or (_stretch(g), 0, 0, -1)
    h, w = crop.shape
    k = max(1.0, min(3.0, 38 / max(8, h - 6))) if h < 40 else max(0.6, 44 / h)
    im = np.pad(np.asarray(Image.fromarray(crop).resize((max(1, round(w * k)), max(1, round(h * k))), Image.BICUBIC)), 10, constant_values=255)
    out = []
    for raw in _tsv(im, 7 if h <= 34 else 6).splitlines()[1:]:
        c = raw.split("\t")
        if len(c) < 12 or not (t := c[11].strip()):
            continue
        # Icons read as short junk with no confidence. Long codes and paths also get none, but are real text.
        if float(c[10]) < 25 and (len(t) < 6 or sum(ch.isalnum() for ch in t) < 0.6 * len(t)):
            continue
        out.append((c[11].strip(), ox + (int(c[6]) - 10) / k, oy + (int(c[7]) - 10) / k, int(c[8]) / k, int(c[9]) / k, float(c[10]), bg))
    return out


def _best_reading(ws: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Where two readings cover the same spot, keep the more confident one."""
    out: list[dict[str, Any]] = []
    grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for w in sorted(ws, key=lambda o: -o["c"]):
        x1, y1 = w["x"] + w["w"], w["y"] + w["h"]
        cells = [(i, j) for i in range(int(w["x"]) // 64, int(x1) // 64 + 1) for j in range(int(w["y"]) // 64, int(y1) // 64 + 1)]
        clash = False
        for o in (o for c in cells for o in grid.get(c, ())):
            iw = min(x1, o["x"] + o["w"]) - max(w["x"], o["x"])
            ih = min(y1, o["y"] + o["h"]) - max(w["y"], o["y"])
            if iw > 0 and ih > 0 and iw * ih > 0.45 * min(w["w"] * w["h"], o["w"] * o["h"]):
                clash = True
                break
        if not clash:
            out.append(w)
            for c in cells:
                grid.setdefault(c, []).append(w)
    return out


class Reader:
    """
    Reads a frame line by line. Every line is remembered by its pixels, so text that did not change, moved or came
    back (closing a menu, scrolling) is never read twice.
    """

    CACHE = 6000

    def __init__(self) -> None:
        self._frame: Any = None
        self._boxes: list[tuple[int, int, int, int]] = []
        self._words: list[dict[str, Any]] = []
        self._seen: dict[tuple[int, bytes], list[tuple[str, float, float, float, float, float, int]]] = {}
        self._lock = threading.Lock()

    def _look(self, arr: Any) -> tuple[Any, list[tuple[int, int, int, int]] | None]:
        """Where the lines of text are. If only a band of the screen changed, only that band is searched again."""
        g = grey(arr)
        if self._frame is None or self._frame.shape != arr.shape:
            return g, text_boxes(g)
        rows = changed_tiles(self._frame, arr).any(axis=1).nonzero()[0]
        if not len(rows):
            return g, None
        h = len(g)
        top, end = int(rows[0]) * TILE - 48, (int(rows[-1]) + 1) * TILE + 48  # what is looked up anew
        a, b = max(0, top - 80), min(h, end + 80)  # with enough around it that no line is cut
        if b - a > 0.7 * h:
            return g, text_boxes(g)
        mid = lambda q: top <= (q[1] + q[3]) / 2 < end  # noqa: E731
        return g, [q for q in self._boxes if not mid(q)] + [q for q in ((x0, y0 + a, x1, y1 + a) for x0, y0, x1, y1 in text_boxes(g[a:b])) if mid(q)]

    def words(self, arr: Any) -> list[dict[str, Any]]:
        with self._lock:
            g, boxes = self._look(arr)
            if boxes is None:
                return list(self._words)
            crops, todo = [], {}
            for x0, y0, x1, y1 in boxes:
                crop = g[y0:y1, x0:x1]
                key = (x1 - x0, crop.tobytes())
                crops.append((x0, y0, key))
                if key not in self._seen and key not in todo:
                    todo[key] = crop.copy()
            keys = sorted(todo, key=lambda k: -k[0])
            # Hand each worker a mixed batch: one future per line would spend more time switching than reading.
            n = max(1, min(_WORKERS * 3, len(keys)))
            for ks, fut in [(ks, _pool().submit(lambda ks: [_read_box(todo[k]) for k in ks], ks)) for ks in (keys[i::n] for i in range(n)) if ks]:
                self._seen.update(zip(ks, fut.result()))
            self._words = _best_reading([
                {"t": t, "x": x0 + x, "y": y0 + y, "w": w, "h": h, "c": c, "bg": bg}
                for x0, y0, key in crops
                for t, x, y, w, h, c, bg in self._seen[key]
            ])
            self._frame, self._boxes = arr, boxes
            if len(self._seen) > self.CACHE:
                live = {k for _, _, k in crops}
                self._seen = {k: v for k, v in self._seen.items() if k in live}
            return list(self._words)


def lines(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group words into on-screen phrases (a wide gap starts a new one)."""
    rows: list[list[dict[str, Any]]] = []
    for w in sorted(words, key=lambda o: (o["y"] + o["h"] / 2)):
        cy = w["y"] + w["h"] / 2
        for r in rows[-6:]:
            m = r[-1]
            if abs(m["y"] + m["h"] / 2 - cy) < max(4, 0.45 * min(m["h"], w["h"])):
                r.append(w)
                break
        else:
            rows.append([w])
    out = []
    for r in rows:
        r.sort(key=lambda o: o["x"])
        cur = [r[0]]
        for w in r[1:]:
            p = cur[-1]
            if w["x"] - (p["x"] + p["w"]) > 1.1 * max(9, min(p["h"], w["h"]) * 1.2):
                out.append(_line(cur))
                cur = [w]
            else:
                cur.append(w)
        out.append(_line(cur))
    out.sort(key=lambda o: (round(o["y"] / 8), o["x"]))
    return out


def _line(ws: list[dict[str, Any]]) -> dict[str, Any]:
    x0, y0 = min(w["x"] for w in ws), min(w["y"] for w in ws)
    x1, y1 = max(w["x"] + w["w"] for w in ws), max(w["y"] + w["h"] for w in ws)
    return {"t": " ".join(w["t"] for w in ws), "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "words": ws}


_SWAP = str.maketrans({"0": "o", "1": "l", "|": "l", "i": "l", "5": "s", "8": "b", "’": "'", "‘": "'"})


def _norm(s: str) -> str:
    s = s.lower().replace("…", "").replace("...", "")
    return re.sub(r"[^\w+#%$/@.-]+", " ", s).strip(" .-_")


def _closed(s: str) -> str:
    """Without the spaces, which older versions of Tesseract like to miss, but "1 23" is not "12 3"."""
    return re.sub(r"(?<!\d) | (?!\d)", "", _norm(s))


def _fold(s: str) -> str:
    return _norm(s).translate(_SWAP).replace(" ", "").replace("rn", "m")


_SHORT = set("a as to in on of at by or no up go is it my me we us do be an if so ok hi am pm x y z".split())


# Tesseract's own confidence, 0 to 100. Real words it got right score above this; its spelling slips score below.
MISREAD = 80


def _is_noise(w: dict[str, Any]) -> bool:
    """
    An icon next to a label reads as a stray scrap: "Cv", "|", ">". Symbols always count as one. Letters only when the
    read was doubtful, because the AI in "Save AI" is part of the name. A lone v is how the arrow of a list box reads.
    """
    n = _norm(w["t"])
    if not any(c.isalnum() for c in n) or w["t"] == "v":
        return True
    return len(n) <= 2 and n not in _SHORT and not n.isdigit() and w["c"] < MISREAD


def _same(read: str, want: str) -> bool:
    """
    Equal but for look-alikes such as 1, l and I. Only inside a real word: "Fi1e" is File, but "Item I" is not "Item 1"
    and "A1" is not "Al".
    """
    a, b = read.split(), want.split()
    return len(a) == len(b) and all(x == y or (len(y) >= 3 and y.isalpha() and _fold(x) == _fold(y)) for x, y in zip(a, b))


_TALL = set("bdfhkltABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


def _apart(a: dict[str, Any], b: dict[str, Any], h: float, limit: float = 1.15) -> bool:
    """
    Whether two neighbouring words belong to different controls. Words of one label sit about a third of their height
    apart (0.26 to 0.50 measured in real apps, 0.8 to 1.1 in a monospace font); the next button is rarely
    closer than 1.5. Another background counts only together with a gap too wide for a space: "Save" selected inside "Save As" is
    still "Save As".
    """
    left, right = (a, b) if a["x"] <= b["x"] else (b, a)
    gap = right["x"] - left["x"] - left["w"]
    p, q = a.get("bg", -1), b.get("bg", -1)
    return gap > (0.6 if min(p, q) >= 0 and abs(p - q) > 4 else limit) * h


def _is_icon(w: dict[str, Any], by: dict[str, Any]) -> bool:
    """A picture beside a label, read as a letter or two. Unlike a real one it is taller than the text or sits higher."""
    guess = len(w["t"]) <= 4 and w.get("c", 100) < 60 and w["w"] < 1.3 * w["h"]  # a grey folder comes out as "was"
    if len(w["t"]) > 2 and not guess or not _TALL & set(by["t"]):
        return False
    return w["h"] > 1.15 * by["h"] or by["y"] - w["y"] > 0.12 * by["h"]


_KINDS = re.compile(r"[(\[{][*\"'“°]{0,2}\.\w")


def _stands_alone(ws: list[dict[str, Any]], i: int, j: int) -> bool:
    """Whether words i to j of a line are one label, and all of it."""
    h = max(6.0, sorted(w["h"] for w in ws)[len(ws) // 2])
    if any(_apart(a, b, h, 1.25) for a, b in zip(ws[i:j], ws[i + 1:j + 1])):
        return False  # "Save" and "As" on two buttons are not "Save As"
    for order in (ws[i::-1], ws[j:]):
        for a, b in zip(order, order[1:]):
            if _KINDS.match(b["t"]) and b["x"] > a["x"]:
                break  # "STL Mesh (*.stl *.ast)" is the entry STL Mesh of a file dialog
            twice = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"]) > 0.5 * h  # a second reading of one spot
            if twice or _apart(a, b, h) or _is_icon(b, a):
                break
            if not _is_noise(b):
                return False
    return True


def find(words: list[dict[str, Any]], target: str) -> list[dict[str, Any]]:
    """
    Matches for `target`, best first. score: 1.0 whole phrase, 0.9 inside a longer phrase, below that a fuzzy read.
    `sure` marks the ones safe to click: the whole label, read exactly or with the kind of slip a blurry read makes.
    "Save" inside "Save As", or "Saved" read clearly, is a different control and is never sure.
    """
    want, fold = _norm(target), _fold(target)
    if not fold:
        return []
    n = len(want.split())
    hits: list[dict[str, Any]] = []
    for ln in lines(words):
        ws = ln["words"]
        found = []
        for k in {n, n - 1, n + 1}:
            if k < 1 or k > len(ws):
                continue
            for i in range(len(ws) - k + 1):
                seg = ws[i:i + k]
                txt = " ".join(w["t"] for w in seg)
                f = _fold(txt)
                if not f:
                    continue
                exact = _norm(txt) == want or _same(_norm(txt), want)
                gap = not exact and len(fold) >= 5 and _closed(txt) == _closed(target)  # "Nextitem" is "Next item"
                if exact:
                    s = 0.9
                elif gap:
                    s = 0.88
                elif len(fold) >= 4:
                    s = difflib.SequenceMatcher(None, f, fold).ratio() * 0.85
                    if s < 0.70:
                        continue
                else:
                    continue
                whole = _stands_alone(ws, i, i + k - 1)
                # A doubtful read may stand in for the word wanted, but never where the difference is a digit.
                slip = abs(len(f) - len(fold)) <= 1 and min(w["c"] for w in seg) < MISREAD and _digits(txt) == _digits(target)
                b = _line(seg)
                found.append({"text": txt, "score": round(s + 0.1 * whole, 3), "x": round(b["x"] + b["w"] / 2), "y": round(b["y"] + b["h"] / 2), "box": [round(b["x"]), round(b["y"]), round(b["w"]), round(b["h"])], "line": ln["t"], "sure": whole and (exact or gap or slip), "gap": gap, "alike": whole and f == fold, "clear": _norm(txt) == want and txt[:1] == target.strip()[:1] or min(w["c"] for w in seg) >= MISREAD, "at": (i, i + k)})
        # Two equal buttons may sit on one line: keep every spot once, in its best reading.
        found.sort(key=lambda o: (-o["score"], o["at"][1] - o["at"][0]))
        kept: list[dict[str, Any]] = []
        for h in found:
            if all(h["at"][1] <= o["at"][0] or h["at"][0] >= o["at"][1] for o in kept):
                kept.append(h)
        hits += kept
    hits.sort(key=lambda o: -o["score"])
    return hits


def _digits(s: str) -> str:
    return "".join(c for c in s if c.isdigit())


def find_like(arr: Any, px: Any, share: float = 0.86) -> list[tuple[int, int, float]]:
    """
    Places that look like the small picture `px`: (centre x, centre y, share of matching pixels), best first. Starts from
    the pixel whose colour is rarest on the screen, so a whole screen takes a few milliseconds.
    """
    import numpy as np

    h, w = px.shape[:2]
    H, W = arr.shape[:2]
    if h > H or w > W:
        return []
    big, small = (a.view(np.uint32)[..., 0] & 0xFFFFFF for a in (arr, np.ascontiguousarray(px)))
    colours, first, n = np.unique(small, return_index=True, return_counts=True)
    if len(colours) < 2:
        return []
    starts: list[tuple[int, Any, int, int]] = []
    # Common colours of the picture survive a shift by part of a pixel, rare ones may be the blur of an edge.
    for k in np.argsort(-n)[:6]:
        at = np.flatnonzero(big == colours[k])
        if len(at):
            starts.append((len(at), at, *divmod(int(first[k]), w)))
    if not starts:
        return []
    _, at, ay, ax = min(starts, key=lambda s: s[0])
    drawn = small != colours[np.argmax(n)]
    if out := _places(arr, px, share, at // W - ay, at % W - ax, drawn):
        return out
    # In another place the edges may be blurred another way. A pixel amid its own colour stays what it is.
    calm = np.zeros((h, w), bool)
    calm[1:-1, 1:-1] = (small[1:-1, 1:-1] == small[:-2, 1:-1]) & (small[1:-1, 1:-1] == small[2:, 1:-1]) & (small[1:-1, 1:-1] == small[1:-1, :-2]) & (small[1:-1, 1:-1] == small[1:-1, 2:])
    for k in np.argsort(-n)[1:4]:
        if (inside := calm & (small == colours[k])).any():
            ay, ax = divmod(int(np.argmax(inside)), w)
            at = np.flatnonzero(big == colours[k])
            if len(at) <= 50_000 and (out := _places(arr, px, share, at // W - ay, at % W - ax, drawn)):
                return out
    return []


def _places(arr: Any, px: Any, share: float, y0: Any, x0: Any, drawn: Any) -> list[tuple[int, int, float]]:
    """
    Which of the corners `y0`, `x0` have the picture at them: first a few dozen pixels of each, then all of the best.
    `drawn`: the pixels that are not ground. Most of them must be right too, or a button that went pale is still the button.
    """
    import numpy as np

    h, w = px.shape[:2]
    H, W = arr.shape[:2]
    ok = (y0 >= 0) & (x0 >= 0) & (y0 <= H - h) & (x0 <= W - w)
    y0, x0 = y0[ok], x0[ok]
    ys, xs = (g.ravel() for g in np.meshgrid(np.linspace(0, h - 1, min(h, 9)).astype(int), np.linspace(0, w - 1, min(w, 9)).astype(int), indexing="ij"))
    want = px[ys, xs, :3].astype(np.int16)
    out: list[tuple[int, int, float]] = []
    good: list[tuple[float, int, int]] = []
    for i in range(0, len(y0), 4096):
        yy, xx = y0[i:i + 4096, None] + ys, x0[i:i + 4096, None] + xs
        s = (np.abs(arr[yy, xx, :3].astype(np.int16) - want).max(axis=2) <= 28).mean(axis=1)
        for j in np.flatnonzero(s >= share - 0.1):
            good.append((float(s[j]), int(y0[i + j]), int(x0[i + j])))
    good.sort(reverse=True)
    full = px[..., :3].astype(np.int16)
    for _, y, x in good[:400]:
        if any(abs(x + w // 2 - ox) < 0.6 * w and abs(y + h // 2 - oy) < 0.6 * h for ox, oy, _ in out):
            continue
        fits = np.abs(arr[y:y + h, x:x + w, :3].astype(np.int16) - full).max(axis=2) <= 28
        s = float(fits.mean())
        if s >= share and fits[drawn].mean() >= 0.6:
            out.append((x + w // 2, y + h // 2, round(s, 3)))
    out.sort(key=lambda o: -o[2])
    return out
