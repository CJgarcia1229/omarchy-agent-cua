"""
Muscle memory. A job that worked once is kept as its steps and done again at the speed of the app, with new values.

What makes that safe is what was in front when each input went in: the window that had the keyboard, a picture of the
spot, and what was around it. On a replay nothing goes in until those are as they were. A spot may have moved, but not
changed. Otherwise the replay stops there and the model takes over.

Kept only when the agent asks for it, only from desks with a throwaway home, and from a browser only if it never left
the pages served by this machine. Typed text is kept only if it could be read on the screen afterwards, so never what a
password field hid.
"""

from __future__ import annotations

import base64
import contextlib
import difflib
import fcntl
import io
import json
import os
import re
import secrets
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Iterator

from . import screens, sight

MAX_STEPS = 200
_LOCAL = re.compile(r"^(https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)|file:///|about:blank$)", re.I)
# How much of what was drawn around a spot must be there again, from 0 to 1 (see `around`).
NEAR, FIELD, SAID = 0.5, 0.6, 0.6


def folder() -> Path:
    p = screens.STATE / "routes"
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    return p


def clean(name: Any, most: int = 60) -> str:
    """Names and labels end up in a later prompt, and labels are read off a screen: plain words only, and few of them."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w .,:+%()/-]", " ", str(name))).strip()[:most].strip()


def local(url: str) -> bool:
    return bool(_LOCAL.match(url))


def _file(name: str) -> Path:
    return folder() / (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".json")


# -- what a spot looked like ----------------------------------------------------------------------------------------
def look(arr: Any, x: float, y: float) -> dict[str, Any]:
    """The spot itself, just large enough to show something, and its wider surroundings."""
    out: dict[str, Any] = {}
    for w, h in ((48, 22), (90, 40), (180, 80)):
        out = _cut(arr, x, y, w, h)
        if _contrast(out["px"]) > 7:
            break
    else:
        out["flat"] = True
    out["wide"] = _cut(arr, x, y, 260, 120)
    return out


def _cut(arr: Any, x: float, y: float, w: int, h: int) -> dict[str, Any]:
    H, W = arr.shape[:2]
    x0, y0 = max(0, min(W - w, int(x) - w // 2)), max(0, min(H - h, int(y) - h // 2))
    return {"dx": x0 - int(x), "dy": y0 - int(y), "px": arr[y0:y0 + h, x0:x0 + w].copy()}


def _contrast(px: Any) -> float:
    return float(px[..., :3].astype("f4").std(axis=(0, 1)).max())


def same(arr: Any, spot: dict[str, Any], x: float, y: float, share: float = 0.9) -> bool:
    import numpy as np

    px = spot["px"]
    x0, y0 = int(x) + spot["dx"], int(y) + spot["dy"]
    if x0 < 0 or y0 < 0:
        return False
    now = arr[y0:y0 + px.shape[0], x0:x0 + px.shape[1]]
    return now.shape == px.shape and float((np.abs(now[..., :3].astype(np.int16) - px[..., :3]).max(axis=2) <= 28).mean()) >= share


def around(arr: Any, spot: dict[str, Any], x: float, y: float, *, hole: bool = False, more: bool = False) -> float:
    """
    How much of what was drawn around the spot is drawn there now. Only edges count: empty background says nothing about
    where one is, and a highlight changes colours but not shapes. `hole` leaves out the middle, where a field's text is.
    With `more`, something may have been added, such as the frame of a highlight, but not as much as there was.
    """
    import numpy as np

    was, now = spot["wide"]["px"], cut(arr, spot["wide"], x, y)
    if now.shape != was.shape:
        return 0.0
    a, b = _edges(was), _edges(now)
    if hole:
        cx, cy = -spot["wide"]["dx"], -spot["wide"]["dy"]
        for e in (a, b):
            e[max(0, cy - 13):cy + 13, max(0, cx - 60):cx + 110] = False
    both, every, old = int((a & b).sum()), int((a | b).sum()), int(a.sum())
    if every < 25:
        return 1.0
    return both / old if more and both > 0.45 * every else both / every


def _edges(px: Any) -> Any:
    import numpy as np

    g = px[..., :3].astype(np.int16).sum(axis=2)
    out = np.zeros(g.shape, bool)
    out[:, 1:] |= np.abs(np.diff(g, axis=1)) > 72
    out[1:] |= np.abs(np.diff(g, axis=0)) > 72
    return out


REACH = 30  # how far above and below the pointer the row it is in may be


def differs(was: Any, now: Any, x: int, y: int) -> bool:
    """
    Whether anything but a blinking caret changed in the row at (x, y). Two names may differ in one stroke of one letter,
    so a few pixels are enough. It reaches from the edge of a tall button to its label. A neighbouring row that comes into
    it costs a closer look, not more.
    """
    import numpy as np

    if was.shape != now.shape:
        return True
    part = (slice(max(0, y - REACH), y + REACH), slice(max(0, x - 240), x + 240), slice(0, 3))
    changed = (np.abs(was[part].astype(np.int16) - now[part]) > 24).any(axis=2)
    if changed.sum() < 3:
        return False
    ys, xs = changed.nonzero()
    return bool(xs.max() - xs.min() > 2 or ys.max() - ys.min() < 8)  # a caret is thin and tall


def replaced(reader: sight.Reader, was: Any, now: Any, x: int, y: int) -> bool:
    """
    Whether something else is in the row at (x, y) now. A control may light up under the pointer, get a frame or show
    little arrows, but it still says what it said. One without text keeps its shape.
    """
    if not differs(was, now, x, y):
        return False
    if was.shape != now.shape:
        return True
    bad, _, _, spot = _compare(reader, was, now, x, y)
    return bool(bad) or spot


def _compare(reader: sight.Reader, was: Any, now: Any, x: int, y: int) -> tuple[list[Any], list[Any], list[Any], bool]:
    """
    Around (x, y), place by place: the words that are not there any more, all that are there now, those of them that were
    there before, and whether the shape at that spot is gone.
    """
    top, left = max(0, y - REACH), max(0, x - 240)
    a, b = (q[top:y + REACH, left:x + 240].astype("u1") for q in (was, now))
    old, new = _edges(a), _edges(b)

    def bent(x0: float, y0: float, x1: float, y1: float) -> bool:
        """Whether outlines that were there are gone, looking at a few pixels at a time. New ones may be a frame or arrows."""
        for c in range(max(0, int(x0)), int(x1), 12):
            part = (slice(max(0, int(y0)), int(y1) + 1), slice(c, min(c + 12, int(x1) + 1)))
            n = int(old[part].sum())
            if n >= 10 and int((old & new)[part].sum()) < 0.6 * n:
                return True
        return False

    # Marks without a letter or digit, such as the arrows that a number field shows under the pointer, come and go.
    words, there = ([w for w in reader.words(q.copy()) if re.search(r"[^\W_]", w["t"])] for q in (a, b))
    moved = (a[..., :3] != b[..., :3]).any(axis=2)
    bad, good = [], []
    for was_said, is_said in _pairs(words, there):
        (t, raw), (u, now_raw) = (("".join(sight._fold(w["t"]) for w in q), re.sub(r"\W", "", "".join(w["t"] for w in q))) for q in (was_said, is_said))
        same = t == u and raw == now_raw or not any(moved[max(0, int(w["y"]) - 2):int(w["y"] + w["h"]) + 3, max(0, int(w["x"]) - 2):int(w["x"] + w["w"]) + 3].any() for w in was_said)
        if not same:
            # What was hard to read, or an icon, may come out as something else the next time, and so may a 0 and an O.
            # Then the outlines tell. An arrow that comes up beside a word may be read as part of it.
            sure = all(w["c"] >= sight.MISREAD for w in was_said), all(w["c"] >= sight.MISREAD for w in is_said)
            doubt = not sure[0] or not sure[1] and t in u or t == u and raw.lower() != now_raw.lower()
            same = doubt and not any(bent(w["x"], w["y"], w["x"] + w["w"], w["y"] + w["h"]) for w in was_said)
        if same:
            good += is_said
        else:
            bad += was_said
    named = any(abs(top + w["y"] + w["h"] / 2 - y) < 12 and w["x"] - 30 <= x - left <= w["x"] + w["w"] + 30 for w in words)
    return bad, there, good, not named and bent(x - left - 30, y - top - 10, x - left + 30, y - top + 10)


def _meet(p: dict[str, Any], q: dict[str, Any]) -> bool:
    return p["x"] < q["x"] + q["w"] + 3 and q["x"] < p["x"] + p["w"] + 3 and abs(p["y"] + p["h"] / 2 - q["y"] - q["h"] / 2) < 10


def _pairs(was: list[dict[str, Any]], now: list[dict[str, Any]]) -> list[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """The words that were there, each with what is in the same place now. Two readings may split a line differently."""
    todo, out = list(was), []
    while todo:
        old, new = [todo.pop(0)], []
        while more := [w for w in now if w not in new and any(_meet(w, q) for q in old)]:
            new += more
            old += (add := [w for w in todo if any(_meet(w, q) for q in new)])
            todo = [w for w in todo if w not in add]
        out.append((sorted(old, key=lambda w: w["x"]), sorted(new, key=lambda w: w["x"])))
    return out


def as_lit(reader: sight.Reader, was: Any, now: Any, then: dict[str, Any], x: int, y: int) -> bool:
    """
    Whether it looks the way it did last time with the pointer on it: a tooltip that was in front may be gone, say. A word
    that is not the one from just now must be the one from then, and the other way round: a value may be another one.
    """
    lit = then.get("lit")
    if not lit or was.shape != now.shape or around(now, lit, x, y) < NEAR:
        return False
    if not same(now, lit["wide"] if "flat" in lit else lit, x, y) and not (then.get("field") and around(now, lit, x, y, hole=True) >= FIELD):
        return False
    due, px = was.copy(), lit["wide"]["px"]
    y0, x0 = max(0, y + lit["wide"]["dy"]), max(0, x + lit["wide"]["dx"])
    due[y0:y0 + px.shape[0], x0:x0 + px.shape[1], :3] = px[:due.shape[0] - y0, :due.shape[1] - x0, :3]
    if then.get("field"):  # what is in it may be another value than last time
        hole = (slice(max(0, y - 13), y + 13), slice(max(0, x - 60), x + 110))
        due[hole] = now[hole]
    left, seen, kept, gone = _compare(reader, was, now, x, y)
    bad, _, known, off = _compare(reader, due, now, x, y)
    at = lambda w: [(q["t"], q["x"], q["y"]) for q in seen if _meet(w, q)]  # noqa: E731
    kept, known = ({(q["t"], q["x"], q["y"]) for q in ws} for ws in (kept, known))
    return not (gone and off) and all(at(w) and kept.issuperset(at(w)) for w in bad) and all(known.issuperset(at(w)) for w in left)


def ground(px: Any) -> Any:
    """The colour things are drawn on."""
    import numpy as np

    return np.median(px[..., :3].reshape(-1, 3), axis=0)


def cut(arr: Any, spot: dict[str, Any], x: float, y: float) -> Any:
    h, w = spot["px"].shape[:2]
    y0, x0 = max(0, int(y) + spot["dy"]), max(0, int(x) + spot["dx"])
    return arr[y0:y0 + h, x0:x0 + w].copy()


def says(reader: sight.Reader, spot: dict[str, Any], px: Any) -> str:
    """The label under the click, in the remembered surroundings or in the picture given."""
    x, y = -spot["dx"], -spot["dy"]
    ls = sight.lines(reader.words(spot["px"] if px is None else px))
    return next((sight._fold(ln["t"]) for ln in ls if ln["x"] - 6 <= x <= ln["x"] + ln["w"] + 6 and ln["y"] - 6 <= y <= ln["y"] + ln["h"] + 6), "")


def _pack(px: Any) -> str:
    from PIL import Image

    b = io.BytesIO()
    Image.frombuffer("RGB", px.shape[1::-1], px.tobytes(), "raw", "BGRX", px.shape[1] * 4, 1).save(b, "PNG")
    return base64.b64encode(b.getvalue()).decode()


def _unpack(s: str) -> Any:
    import numpy as np
    from PIL import Image

    im = np.asarray(Image.open(io.BytesIO(base64.b64decode(s))).convert("RGB"))
    out = np.zeros((*im.shape[:2], 4), np.uint8)
    out[..., :3] = im[..., ::-1]
    return out


def _spot(s: dict[str, Any], fn: Any) -> dict[str, Any]:
    return {**s, "px": fn(s["px"]), "wide": {**s["wide"], "px": fn(s["wide"]["px"])}}


# -- keeping --------------------------------------------------------------------------------------------------------
_UNITS = r"(?i:[munpck]?m|in|ft|px|p[tc]|em|rem|%|°[cf]?|deg|rad|[mun]?s|min|h|[kmg]?hz|db|[kmgt]i?b|k?g|lb|oz|fps|dpi|bpm|k?[vw]|m?a|x)"


def _words_near(reader: sight.Reader, was: Any, now: Any) -> tuple[str, str]:
    """
    (label of a field, what is in it) from the strips around it before and after typing: 420 px to the left of the
    click, 220 to the right. What changed is the field, so the label is among the rest.
    """
    import numpy as np

    moved = np.abs(was[..., :3].astype(np.int16) - now[..., :3]).max(axis=2) > 10
    ls = sight.lines(reader.words(now))
    spot = lambda ln: moved[max(0, int(ln["y"])):int(ln["y"] + ln["h"]) + 1, max(0, int(ln["x"])):int(ln["x"] + ln["w"]) + 1]  # noqa: E731
    fresh = [spot(ln).mean() > 0.02 for ln in ls]
    row = [abs(ln["y"] + ln["h"] / 2 - 50) < 13 for ln in ls]
    # "640 px" is what is in the field above this one, not what this one is called.
    word = [bool(re.search(r"[^\W\d]", ln["t"])) and not re.fullmatch(r"\W*[\d.,+-]+\W*" + _UNITS + r"?\W*", ln["t"]) for ln in ls]
    # Typing "10" over "10.00 mm" changes only what is behind the 10, and typing what was there already changes nothing.
    xs = np.nonzero(moved[37:63].any(axis=0))[0]
    x0, x1 = (int(xs[0]) - 40, int(xs[-1]) + 5) if len(xs) else (0, 640)
    inside = " ".join(ln["t"] for ln, r, f in zip(ls, row, fresh) if r and (f or ln["x"] < x1 and ln["x"] + ln["w"] > x0))
    left = [ln for ln, r, f, w in zip(ls, row, fresh, word) if r and w and not f and ln["x"] + ln["w"] <= 420]
    above = [ln for ln, r, f, w in zip(ls, row, fresh, word) if not r and w and not f and ln["y"] + ln["h"] / 2 < 40]
    best = max(left, key=lambda ln: ln["x"] + ln["w"], default=None) or _letter(reader, now, x0 + 40) or max(above, key=lambda ln: ln["y"], default=None)
    return clean(best["t"], 24).rstrip(" :") if best else "", inside


def _letter(reader: sight.Reader, now: Any, edge: int) -> dict[str, Any] | None:
    """A lone "Y" in front of a field is easily missed among all the rest, so look again at just that spot."""
    import numpy as np

    part = now[40:60, max(0, edge - 90):max(0, edge - 8)]  # without the border of the field
    if not part.size:
        return None
    alone = np.zeros((40, part.shape[1] + 40, 4), np.uint8)
    alone[:] = np.median(part.reshape(-1, 4), axis=0)
    alone[10:30, 20:-20] = part
    ws = [w for w in reader.words(alone) if re.fullmatch(r"[A-Za-z]:?", w["t"])]
    return max(ws, key=lambda w: w["x"], default=None)


def _wiped(was: Any, now: Any) -> bool:
    """What changed here only went away: a note that faded out, say. The dots of a password would vary along the row."""
    import numpy as np

    moved = (np.abs(was[..., :3].astype(np.int16) - now[..., :3]).max(axis=2) > 10)[37:63]
    xs = np.nonzero(moved.any(axis=0))[0]
    if not len(xs):
        return False
    part = now[37:63, xs[0]:xs[-1] + 1, :3].astype(np.int16)
    return bool((part.max(axis=1) - part.min(axis=1)).max() <= 6)


def _number(word: str) -> str:
    """A word off the screen, where digits are expected."""
    if re.search(r"[1-9]", word):  # there are digits in it, so what looks like one is one
        return word.translate(str.maketrans("OoDdQlI|SsBZz", "0000011155822"))
    return "" if re.fullmatch(r"\D*0{3,}\D*", word) else word  # the dots of a password field are read as zeros


def _shows(inside: str, typed: str) -> bool:
    """
    Whether all of the text can be read in the field, give or take a letter or two in the middle of a longer one. The dots
    in a password field cannot, and neither can the rest of a text of which only a part shows.
    """
    a, b = sight._fold(inside), sight._fold(typed.strip())
    digits = bool(re.fullmatch(r"[\d.,:+-]+", typed.strip()))
    if digits:  # a time field spreads "000003000" out to "00 h 00 m 03.000 s"
        a, b = re.sub(r"\D", "", "".join(map(_number, inside.split()))), re.sub(r"\D", "", typed)
        if len(b) > 1 and not b.strip("0"):
            return False
    if not b:
        return False
    # Letters and digits are compared below. Of the rest one may be missing, or a few in a long text, but not two in a row.
    if not digits and len(b) > 1 and len(set(b)) == 1:  # "oO0" and the dots of a password field look the same
        return False
    there, signs = re.sub(r"\s", "", inside), re.findall(r"[^\w\s]|_", typed)
    groups, runs = (re.findall(r"(?:[^\w\s]|_){2,}", q) for q in (there, re.sub(r"\s", "", typed)))
    for q in sorted(runs, key=len, reverse=True):  # each needs its own
        n = next((n for n, g in enumerate(groups) if q in g), None)
        if n is None:
            return False
        del groups[n]
    if not digits and sum(signs.count(c) > there.count(c) and signs.count(c) - there.count(c) for c in set(signs)) > max(1, len(typed) // 12):
        return False
    same = [k for k in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks() if k.size >= min(2, len(b))]
    ends = [0, *(e for k in same for e in (k.b, k.b + k.size)), len(b)]
    gaps = [y - x for x, y in zip(ends[::2], ends[1::2])]  # the parts that were not seen
    read = "".join(b[k.b:k.b + k.size] for k in same)
    return len(read) >= 0.85 * len(b) and max(gaps) <= (1 if digits else 2) and max(gaps[0], gaps[-1]) <= 1 and len(set(read)) >= 0.6 * min(len(set(b)), 9)


def _hidden(inside: str) -> bool:
    """Something was drawn, but nothing that can be read, or one letter over and over: dots in place of a text."""
    t = re.sub(r"[\W_]", "", inside)
    return not t or len(t) > 2 and len(set(t.lower())) == 1


def _all_shown(typed: str, insides: list[str], exact: bool = False) -> bool:
    """
    The same for text with tabs or line breaks in it, which goes to several places: each part must show somewhere, and
    not where another part was found: a password may be much like the name above it. `exact` allows no slip at all, and
    only one part.
    """
    left, parts = [re.sub(r"\s", "", i) for i in insides], [re.sub(r"\s", "", p) for p in re.split(r"[\t\n]+", typed) if p.strip()]
    if exact and len(parts) > 1:  # the pictures may overlap, so what looks like two texts may be one
        return False
    for p in parts:
        n = next((n for n, i in enumerate(left) if p in i and (len(p) < 2 or len(set(sight._fold(p))) > 1)), None)  # dots may read as 00000
        if n is not None:
            left[n] = left[n].replace(p, "", 1)
            continue
        n = next((n for n, i in enumerate(insides) if left[n] and _shows(i, p)), None)
        if exact or n is None:
            return False
        left[n] = ""
    return True


def strip(arr: Any, x: float, y: float) -> Any:
    import numpy as np

    H, W = arr.shape[:2]
    out = np.zeros((70, 640, 4), np.uint8)
    out[:] = arr[min(H - 1, int(y)), min(W - 1, int(x))]
    x0, y0 = int(x) - 420, int(y) - 50
    a, b, c, d = max(0, x0), max(0, y0), min(W, x0 + 640), min(H, y0 + 70)
    out[b - y0:d - y0, a - x0:c - x0] = arr[b:d, a:c]
    return out


def places(was: Any, now: Any) -> list[tuple[int, int, bool]]:
    """
    Where text that was just typed may have appeared: the few places that changed, as if each had been clicked, and
    whether that place is a single line.
    """
    todo = {(int(y), int(x)) for y, x in zip(*sight.changed_tiles(was, now).nonzero())}
    found = []
    while todo and len(found) < 24:
        part, edge = set(), [todo.pop()]
        while edge:
            y, x = edge.pop()
            part.add((y, x))
            near = {(y + i, x + j) for i in (-1, 0, 1) for j in range(-3, 4)} & todo
            todo -= near
            edge += near
        ys, xs = [y for y, _ in part], [x for _, x in part]
        x0 = min(xs) * sight.TILE + 40
        top, end = min(ys) * sight.TILE, (max(ys) + 1) * sight.TILE
        line = end - top <= 2 * sight.TILE
        found.append((len(part), [(x0, (top + end) // 2, max(xs) - min(xs) > 1)] if line else [(x0, y, False) for y in range(top + 10, end, 20)][:4]))
    return [p for _, rows in sorted(found, key=lambda f: -f[0])[:3] for p in rows][:6]


def squeeze(px: Any) -> bytes:
    return zlib.compress(px.tobytes(), 1)


def alike(a: Any, b: Any) -> bool:
    import numpy as np

    return a is not None and b is not None and a.shape == b.shape and int((np.abs(a.astype(np.int16) - b) > 3).sum()) <= 3


def _tidy(trail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Leaves out detours: something was opened, Escape was pressed, and the screen was back to what it had been."""
    out: list[dict[str, Any]] = []
    for t in trail:
        out.append(t)
        if t["step"].get("key") != "Escape":
            continue
        for back in range(2, min(6, len(out)) + 1):
            part = out[-back:]
            if any(set(p["step"]) & {"type", "copy", "wait_file", "drag", "snap", "repeat"} for p in part) or part[0].get("before") is None or t.get("after") is None:
                break
            if alike(part[0]["before"], t["after"]) and not alike(part[0]["before"], part[0]["after"]):
                del out[-back:]
                break
    return out


def _keep(t: dict[str, Any]) -> dict[str, Any]:
    """What a step looked like, in a form that can be written down."""
    out: dict[str, Any] = {k: t[k] for k in ("xy", "to_xy", "fresh", "idle", "then", "win", "skipped", "off") if t.get(k)}
    out |= {k: _spot(t[k], _pack) for k in ("spot", "to", "lit") if t.get(k)}
    if t.get("pics"):
        out["pics"] = {" ".join(map(str, k)): _pack(v) for k, v in t["pics"].items()}
    if t.get("inner"):
        out["inner"] = [_keep(q) for q in t["inner"]]
    return out


def _recall(t: dict[str, Any], swap: Any) -> dict[str, Any]:
    """The same, ready to be compared with a screen."""
    out: dict[str, Any] = {**(_spot(t["spot"], _unpack) if t.get("spot") else {}), **{k: t[k] for k in ("xy", "to_xy", "fresh", "skipped", "off") if k in t}}
    for k in ("to", "lit"):
        if t.get(k):
            out[k] = _spot(t[k], _unpack)
    if t.get("then"):
        out["then"] = _thumb(t["then"])
    if t.get("win"):
        out["win"] = {**t["win"], "title": swap(str(t["win"].get("title", "")))}
    out["pics"] = {tuple(map(int, k.split())): _unpack(v) for k, v in t.get("pics", {}).items()}
    out["inner"] = [_recall(q, swap) for q in t.get("inner", [])]
    return out


def check(name: str, app: str, trail: list[dict[str, Any]], *, browser: bool) -> list[dict[str, Any]]:
    """The steps worth keeping. Raises if the job cannot be kept."""
    if not re.search(r"\w", clean(name)):
        raise ValueError("`remember` takes a short name for the job")
    if browser and not local(app.split()[-1] if app.split() else ""):
        raise ValueError("not kept: in a browser, only jobs on pages served by this machine (localhost) are remembered")
    trail = _tidy(trail)
    # The last pictures taken on the way were the proof that it worked, and will be again. Earlier ones were to find the way.
    shots = [i for i, t in enumerate(trail) if "snap" in t["step"]]
    trail = [t for i, t in enumerate(trail) if i not in shots[:-4]]
    if not trail:
        raise ValueError("not kept: nothing was done on this desk")
    if len(trail) > MAX_STEPS:
        raise ValueError(f"not kept: more than {MAX_STEPS} steps")
    for t in trail:
        for q in t["step"].get("repeat", ()):
            if "type" in q or any(isinstance(q.get(v), (list, tuple)) for v in ("click", "move", "drag", "scroll")):
                raise ValueError("not kept: a repeat that types or goes by coordinates cannot be checked when it is done again")
    return trail


def save(name: str, app: str, size: tuple[int, int], trail: list[dict[str, Any]], *, browser: bool) -> dict[str, Any]:
    import numpy as np

    trail, name = check(name, app, trail, browser=browser), clean(name)
    reader = sight.Reader()
    steps, slots = [], []
    for i, t in enumerate(trail):
        st = dict(t["step"])
        ahead = next((q["step"] for q in trail[i + 1:i + 4] if q["step"].get("key") not in ("ctrl+a", "Home", "End", "BackSpace", "Delete")), {})
        if t.get("spot") and ("type" in st or "type" in ahead and "at" not in ahead):
            t = {**t, "spot": {**t["spot"], "field": True}}
        if "type" in st:
            text = st["type"]
            pairs = [(*(np.frombuffer(zlib.decompress(p), np.uint8).reshape(70, 640, 4) for p in (was, now)), line) for was, now, line in t.get("strips", ())]
            wiped = [line and _wiped(was, now) for was, now, line in pairs]
            seen = [(*_words_near(reader, was, now), line and not w) for (was, now, line), w in zip(pairs, wiped)]
            # What a later step of this job names in the clear is no secret, even if its field was too short to show it.
            files = [f for q in trail[i + 1:] if isinstance(f := q["step"].get("wait_file"), str)]
            named = {p for f in files for p in (f, os.path.basename(f), os.path.dirname(f), os.path.dirname(f) + "/") if "/" in p or "." in p}
            first = re.split(r"[\t\n]", text.strip())[0]
            label = next((n for n, inside, _ in seen if _shows(inside, first)), seen[0][0] if seen else "")
            keep = not text.strip() or text.strip() in named or _all_shown(text, [q for _, q, _ in seen]) and not any(line and _hidden(q) for _, q, line in seen)
            if keep and any(wiped) and text.strip() not in named:
                # Something also went away. It may have been the hint in a field that shows nothing of what is typed. Then only
                # the very same text will do, and only where it was not to be read before.
                before = [_words_near(reader, now, was)[1] for was, now, _ in pairs]
                keep = _all_shown(text, [i for (_, i, _), b in zip(seen, before) if not _shows(b, first)], exact=True)
            if isinstance(st.get("at"), str):
                label = clean(st["at"], 24)
            slots.append({"label": label or "text", "value": text if keep else None, "tail": text[len(text.rstrip("\n")):]})
            st["type"] = len(slots)
        if isinstance(st.get("wait"), (int, float)) and alike(t.get("before"), t.get("after")):
            st["wait"], t = min(2000, st["wait"]), {**t, "idle": True}  # nothing came of it, so it was only to be sure
        elif isinstance(st.get("wait"), (int, float)) and t.get("after") is not None:
            t = {**t, "then": f"{t['after'].shape[1]} " + base64.b64encode(zlib.compress(t["after"].tobytes())).decode()}
        if t.get("skipped"):
            st.pop("timeout", None)  # it did not come last time, so do not wait long for it
        steps.append({"step": st, **_keep(t)})
    r = {"id": secrets.token_hex(6), "name": name, "app": app, "size": list(size), "browser": browser, "made": int(time.time()), "used": 0, "last": int(time.time()), "slots": slots, "steps": steps}
    with _alone():
        _write(r)
    return r


@contextlib.contextmanager
def _alone() -> Iterator[None]:
    """One session at a time changes what is kept."""
    fd = os.open(folder() / ".lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(r: dict[str, Any]) -> None:
    f = _file(r["name"])
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=".new-")
    try:
        with os.fdopen(fd, "w") as h:
            json.dump(r, h)
        os.replace(tmp, f)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _thumb(s: str) -> Any:
    import numpy as np

    w, _, data = s.partition(" ")
    return np.frombuffer(zlib.decompress(base64.b64decode(data)), np.uint8).reshape(-1, int(w))


# -- using ----------------------------------------------------------------------------------------------------------
def everything() -> list[dict[str, Any]]:
    out = []
    for f in folder().glob("*.json"):
        try:
            r = json.loads(f.read_text())
            if isinstance(r, dict) and r.get("name") and isinstance(r.get("steps"), list):
                out.append(r)
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda r: -r.get("last", 0))


def load(name: str) -> dict[str, Any]:
    want = _file(clean(name))
    for r in everything():
        if _file(r["name"]) == want:
            return r
    raise ValueError(f"nothing remembered as \"{clean(name)}\". There is: {', '.join(r['name'] for r in everything()[:12]) or 'nothing yet'}")


def forget(name: str) -> bool:
    f = _file(clean(name))
    with _alone():
        if f.exists():
            f.unlink()
            return True
    return False


def used(r: dict[str, Any]) -> None:
    """Counts a replay, unless the job was forgotten or done anew in the meantime."""
    f = _file(r["name"])
    with _alone():
        now = screens._read(f)
        if now.get("id") == r.get("id"):
            _write({**now, "used": int(now.get("used", 0)) + 1, "last": int(time.time())})


def _value(v: str | None) -> str:
    """
    A value the way it is shown in the description of a tool, which every later session reads. A number, a file name or
    one word can be shown. Of a longer text only its length: it may have come from anywhere, and could give orders.
    """
    if v is None:
        return "(must be given)"
    t = v.strip()
    if "/" in t and not re.search(r"\s", t) and re.search(r"[^\W\d]", t):  # not 6/2
        t = ".../" + t.rstrip("/").rpartition("/")[2]
    plain = re.fullmatch(r"[\w.,:+%°/@#*-]{0,40}|[\d.,+-]+ ?" + _UNITS + r"|[\d.,+-]+(\t[\d.,+-]+){1,5}", t)
    return json.dumps(t, ensure_ascii=False) if plain and len(re.findall(r"[^\W\d_]{3,}", t)) <= 3 else f"(a text of {len(t)} characters)"


def describe(r: dict[str, Any]) -> str:
    vals = ", ".join(f"{i} {' '.join(clean(s['label'], 24).split()[:3])}={_value(s['value'])}" for i, s in enumerate(r["slots"], 1))
    return f"\"{clean(r['name'])}\" ({clean(r['app'], 40)})" + (f" values: {vals}" if vals else "")


def _like_it_was(new: str, slot: dict[str, Any]) -> str:
    """A new value ends the way the old one did: with Enter, or a folder with a slash. Nobody sees that they are missing."""
    was = str(slot["value"] or "")
    old = was.rstrip("\n")
    tail = slot["tail"] if "tail" in slot else was[len(old):]
    new = new.rstrip("\n")
    return new + ("/" if old.endswith("/") and len(old) > 1 and not new.endswith("/") else "") + tail


def fill(r: dict[str, Any], values: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The steps with these values in them, and what each one looked like."""
    if isinstance(values, list):
        values = {str(i): v for i, v in enumerate(values, 1) if v is not None}
    values = {str(k): str(v) for k, v in (values or {}).items()}
    odd = set(values) - {str(i) for i in range(1, len(r["slots"]) + 1)}
    if odd:
        raise ValueError(f"no value number {', '.join(sorted(odd))}. {describe(r)}")
    now = [_like_it_was(values[str(i)], s) if str(i) in values else s["value"] for i, s in enumerate(r["slots"], 1)]
    missing = [f"{i} {s['label']}" for i, s in enumerate(r["slots"], 1) if now[i - 1] is None]
    if missing:
        raise ValueError(f"\"{r['name']}\" also needs values for: {', '.join(missing)}")
    # A file name typed into a dialog comes back in the step that waits for that file.
    new = {s["value"].strip(): n.strip() for s, n in zip(r["slots"], now) if s["value"] and len(s["value"].strip()) > 3 and s["value"] != n}
    either = re.compile("|".join(re.escape(k) for k in sorted(new, key=len, reverse=True)) or r"(?!)")
    swap = lambda t: either.sub(lambda m: new[m[0]], t)  # noqa: E731  (all at once: two names may trade places)
    steps, spots = [], []
    owed = 0.0  # seconds
    for t, after in zip(r["steps"], [*r["steps"][1:], {}]):
        # Hovering does nothing, so it does not have to go where it went, and then there is nothing to watch for either.
        hover = isinstance(after.get("step", {}).get("move"), list)
        if isinstance(t["step"].get("wait"), (int, float)) and not after.get("step", {}).get("optional") and not hover and (after.get("fresh") or t.get("idle") and after.get("spot") or "wait_file" in after.get("step", ()) or isinstance(after.get("step", {}).get("wait"), str)):
            owed += t["step"]["wait"] / 1000  # what it was for can be seen, so watch for that instead
            continue
        st, look_ = dict(t["step"]), _recall(t, swap)
        if "type" in st:
            look_["hide"] = r["slots"][st["type"] - 1]["value"] is None
            st["type"] = now[st["type"] - 1]
        for verb in ("wait_file", "wait", "wait_gone", "click", "move", "focus", "at"):
            if isinstance(st.get(verb), str) and swap(st[verb]) != st[verb]:
                st[verb] = swap(st[verb])
                look_["renamed"] = True  # so it is not to look the way it did
        if owed:
            st["timeout"], owed = min(300.0, float(st.get("timeout", 5.0 if t.get("spot") else 15.0)) + 2 * owed), 0.0
        steps.append(st)
        spots.append(look_)
    return steps, spots
