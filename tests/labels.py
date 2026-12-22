#!/usr/bin/env python3
"""
How well the desk reads: 1050 labels drawn by Chrome in 36 styles (selected, highlighted, buttons, dark, pale, links) and
6 sizes. For each: can an agent click it by its text, and would any other label be clicked instead?

Sheets 1 to 3 were used to improve the reader, and sheets 4 and 5 to choose one limit. Sheets 6 and 7 have other words
and other styles, were made after the reader was finished and must not be used for tuning: theirs is the number to
quote. A few labels on them overlap a neighbour, as they do in real windows, and count as misses.

  python3 tests/labels.py
"""
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine import sight  # noqa: E402


def score(sheet: int) -> dict:
    import numpy as np
    from PIL import Image

    here = ROOT / "tests" / "fixtures"
    rgb = np.asarray(Image.open(here / f"labels-{sheet}.png").convert("RGB"))
    px = np.dstack([rgb[..., ::-1], np.full(rgb.shape[:2], 255, np.uint8)]).copy()
    truth = json.loads((here / f"labels-{sheet}.json").read_text())
    words = sight.Reader().words(px)
    names = {t[0] for t in truth}
    out = {"hit": collections.Counter(), "all": collections.Counter(), "missed": [], "wrong": []}

    def inside(h, x, y):
        return x - 5 <= h["x"] <= x + 200 and y - 4 <= h["y"] < y + 23

    for name, style, size, font, x, y in truth:
        sure = [h for h in sight.find(words, name) if h["sure"]]
        out["all"][style] += 1
        out["hit"][style] += any(inside(h, x, y) for h in sure)
        if not any(inside(h, x, y) for h in sure):
            out["missed"].append((name, style, size, font))
        out["wrong"] += [(name, h["line"]) for h in sure if not inside(h, x, y)]
        # The same label with one digit changed is not on the sheet, so nothing may match it.
        i = next((i for i, ch in enumerate(name) if ch.isdigit()), None)
        if i is not None and (other := name[:i] + str((int(name[i]) + 3) % 10) + name[i + 1:]) not in names:
            out["wrong"] += [(other, h["line"]) for h in sight.find(words, other) if h["sure"]]
    return out


if __name__ == "__main__":
    for title, sheets in (("tuned on", (1, 2, 3, 4, 5)), ("never tuned on", (6, 7))):
        total = [score(i) for i in sheets]
        hit = sum((t["hit"] for t in total), collections.Counter())
        n = sum((t["all"] for t in total), collections.Counter())
        for t in total:
            for m in t["missed"]:
                print("missed", *m)
            for w in t["wrong"]:
                print("WRONG ", *w)
        print({k: f"{hit[k]}/{n[k]}" for k in n})
        print(f"{title}: clickable {sum(hit.values())}/{sum(n.values())}, wrong {sum(len(t['wrong']) for t in total)}\n")
