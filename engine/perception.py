"""
Three-channel fast local UI perception for omarchy-agent-cua:
  1. Native AT-SPI accessibility tree (zero screenshot cost, exact element_token)
  2. Browser CDP semantic_v2 snapshots (exact DOM ref + zero screenshot cost)
  3. Adaptive 2-pass dark-mode-aware Tesseract OCR (native <=1600px resolution:
     Pass 1 plain invert ~150ms; Pass 2 dark-mode floor-lift rescues colored
     buttons where Otsu thresholding hides white-on-color labels)
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import io
import os
import re
import subprocess
import threading
import time
from collections import OrderedDict
from typing import Any

# Prevent OpenMP thread thrashing across concurrent agents (3-6x speedup under concurrency)
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

ACTIONABLE_ROLES = {
    "push button",
    "button",
    "toggle button",
    "radio button",
    "check box",
    "checkbox",
    "switch",
    "menu item",
    "check menu item",
    "radio menu item",
    "menu",
    "page tab",
    "tab",
    "text",
    "text box",
    "entry",
    "password text",
    "spin button",
    "combo box",
    "combobox",
    "slider",
    "link",
    "list item",
    "tree item",
    "table cell",
    "icon",
    "option",
}

TEXT_INPUT_ROLES = {
    "text",
    "text box",
    "entry",
    "password text",
    "spin button",
    "searchbox",
    "textbox",
    "combobox",
    "combo box",
}

CHROME_ONLY_ROLES = {
    "frame",
    "window",
    "application",
    "filler",
    "panel",
    "scroll pane",
    "viewport",
    "document frame",
}


class _LibTesseractEngine:
    """
    Persistent in-process libtesseract.so.5 wrapper via ctypes.
    Eliminates per-call subprocess spawn (~40ms), PNG re-encoding (~20ms),
    and Tesseract model load (~90ms), while enforcing OMP_THREAD_LIMIT=1.
    Falls back cleanly to the `tesseract` CLI subprocess if unavailable.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lib: Any = None
        self._api: int | None = None
        self._init_attempted = False
        self._available = False

    def _ensure_init(self) -> bool:
        if self._init_attempted:
            return self._available
        with self._lock:
            if self._init_attempted:
                return self._available
            self._init_attempted = True
            os.environ.setdefault("OMP_THREAD_LIMIT", "1")
            lib = None
            for soname in ("libtesseract.so.5", "libtesseract.so"):
                try:
                    lib = ctypes.CDLL(soname)
                    break
                except OSError:
                    continue
            if lib is None:
                return False
            try:
                lib.TessBaseAPICreate.restype = ctypes.c_void_p
                lib.TessBaseAPIInit2.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
                lib.TessBaseAPIInit2.restype = ctypes.c_int
                lib.TessBaseAPISetPageSegMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
                lib.TessBaseAPISetImage.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                ]
                lib.TessBaseAPISetSourceResolution.argtypes = [ctypes.c_void_p, ctypes.c_int]
                lib.TessBaseAPIGetTsvText.argtypes = [ctypes.c_void_p, ctypes.c_int]
                lib.TessBaseAPIGetTsvText.restype = ctypes.c_void_p
                lib.TessDeleteText.argtypes = [ctypes.c_void_p]
                lib.TessBaseAPISetVariable.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
                lib.TessBaseAPISetVariable.restype = ctypes.c_int

                api = lib.TessBaseAPICreate()
                if not api:
                    return False
                rc = lib.TessBaseAPIInit2(api, None, b"eng", 1)  # OEM_LSTM_ONLY = 1
                if rc != 0:
                    return False
                lib.TessBaseAPISetPageSegMode(api, 11)  # PSM_SPARSE_TEXT = 11
                lib.TessBaseAPISetVariable(api, b"debug_file", b"/dev/null")
                lib.TessBaseAPISetVariable(api, b"tessedit_do_invert", b"0")
                self._lib = lib
                self._api = api
                self._available = True
            except Exception:
                self._lib = None
                self._api = None
                self._available = False
            return self._available

    def warm_async(self) -> None:
        if self._init_attempted:
            return
        t = threading.Thread(target=self._ensure_init, name="ocr-warm", daemon=True)
        t.start()

    def get_tsv(self, gray_im: Any, psm: int = 11) -> str | None:
        if not self._ensure_init():
            return None
        raw = gray_im.tobytes()
        w, h = gray_im.width, gray_im.height
        with self._lock:
            self._lib.TessBaseAPISetPageSegMode(self._api, psm)
            self._lib.TessBaseAPISetImage(self._api, raw, w, h, 1, w)
            self._lib.TessBaseAPISetSourceResolution(self._api, 96)
            ptr = self._lib.TessBaseAPIGetTsvText(self._api, 0)
            if not ptr:
                return ""
            try:
                return ctypes.string_at(ptr).decode("utf-8", errors="ignore")
            finally:
                self._lib.TessDeleteText(ptr)


_TESS_ENGINE = _LibTesseractEngine()
_OCR_FRAME_CACHE: OrderedDict[tuple[str, int, int], list[dict[str, Any]]] = OrderedDict()
_OCR_PREV_FRAME: OrderedDict[Any, tuple[Any, list[dict[str, Any]], float, float, int]] = OrderedDict()
_OCR_CACHE_LOCK = threading.Lock()
_OCR_FRAME_CACHE_MAX = 16
_OCR_PREV_FRAME_MAX = 8
# After this many consecutive changed-region merges, force a full-frame OCR to reset the baseline.
_OCR_MAX_CROP_CHAIN = 6


def warm_ocr_engine() -> None:
    """Kick off background initialization of in-process libtesseract."""
    _TESS_ENGINE.warm_async()


def _clone_phrases(phrases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in phrases:
        cp = dict(p)
        if isinstance(cp.get("bounds"), dict):
            cp["bounds"] = dict(cp["bounds"])
        if isinstance(cp.get("actions"), list):
            cp["actions"] = list(cp["actions"])
        out.append(cp)
    return out


def _parse_tsv_phrases(
    tsv_text: str,
    sx: float,
    sy: float,
    ox: int = 0,
    oy: int = 0,
) -> list[dict[str, Any]]:
    lines_map: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    for raw in tsv_text.splitlines()[1:]:
        cols = raw.split("\t")
        if len(cols) < 12:
            continue
        text = cols[11].strip()
        if not text:
            continue
        try:
            conf = float(cols[10])
            left, top, w, h = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
            key = (int(cols[2]), int(cols[3]), int(cols[4]))
        except ValueError:
            continue
        if conf < 46 or w <= 1 or h <= 1:
            continue
        lines_map.setdefault(key, []).append(
            {"text": text, "conf": conf, "x1": left + ox, "y1": top + oy, "x2": left + ox + w, "y2": top + oy + h}
        )

    phrases: list[dict[str, Any]] = []
    for _k, words in sorted(lines_map.items(), key=lambda kv: (min(w["y1"] for w in kv[1]), min(w["x1"] for w in kv[1]))):
        words.sort(key=lambda w: w["x1"])
        clusters: list[list[dict[str, Any]]] = []
        for w in words:
            if not clusters:
                clusters.append([w])
                continue
            prev = clusters[-1][-1]
            avg_h = max(8, prev["y2"] - prev["y1"])
            if w["x1"] - prev["x2"] > avg_h * 1.8:
                clusters.append([w])
            else:
                clusters[-1].append(w)

        for cl in clusters:
            label = " ".join(w["text"] for w in cl).strip()
            if len(label) <= 1 and not label.isdigit():
                continue
            if not any(ch.isalnum() for ch in label):
                continue
            x1 = int(round(min(w["x1"] for w in cl) * sx))
            y1 = int(round(min(w["y1"] for w in cl) * sy))
            x2 = int(round(max(w["x2"] for w in cl) * sx))
            y2 = int(round(max(w["y2"] for w in cl) * sy))
            phrases.append(
                {
                    "source": "ocr",
                    "role": "ocr_text",
                    "label": label[:80],
                    "value": "",
                    "actions": ["pixel_click"],
                    "element_token": None,
                    "ref": None,
                    "bounds": {"x": x1, "y": y1, "w": max(1, x2 - x1), "h": max(1, y2 - y1)},
                    "cx": (x1 + x2) // 2,
                    "cy": (y1 + y2) // 2,
                    "ocr_conf": round(sum(w["conf"] for w in cl) / len(cl), 1),
                    "enabled": True,
                }
            )
    return phrases


def _tesseract_tsv_phrases(proc_im: Any, sx: float, sy: float, ox: int = 0, oy: int = 0) -> list[dict[str, Any]]:
    tsv = _TESS_ENGINE.get_tsv(proc_im)
    if tsv is None:
        buf = io.BytesIO()
        proc_im.save(buf, format="PNG", compress_level=1)
        env = dict(os.environ)
        env.setdefault("OMP_THREAD_LIMIT", "1")
        try:
            p = subprocess.run(
                ["tesseract", "stdin", "stdout", "--oem", "1", "--psm", "11", "tsv"],
                input=buf.getvalue(),
                capture_output=True,
                timeout=8,
                env=env,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return []
        if p.returncode != 0:
            return []
        tsv = p.stdout.decode("utf-8", errors="ignore")
    return _parse_tsv_phrases(tsv, sx, sy, ox=ox, oy=oy)


def _run_ocr_on_image(
    proc_im: Any,
    sx: float,
    sy: float,
    *,
    is_dark: bool,
    ox: int = 0,
    oy: int = 0,
    outside_count: int = 0,
) -> list[dict[str, Any]]:
    from PIL import ImageOps

    pass1_im = ImageOps.invert(proc_im) if is_dark else proc_im
    phrases = _tesseract_tsv_phrases(pass1_im, sx, sy, ox=ox, oy=oy)

    # Dark-mode colored-button rescue pass ONLY when Pass 1 is sparse (<= 4 phrases)
    # so standard GTK/Qt dark UIs pay only 1 fast (~40ms) pass while dark canvases rescue colored buttons!
    # `outside_count` = phrases kept from outside a re-read band, so the sparse-frame rule matches full-frame OCR.
    if is_dark and len(phrases) + outside_count <= 4:
        lifted_im = proc_im.point(lambda px: 255 if px < 132 else int(255 - (px - 132) * 255 / 123))
        extra = _tesseract_tsv_phrases(lifted_im, sx, sy, ox=ox, oy=oy)
        for cand in extra:
            dup = any(abs(cand["cx"] - ex["cx"]) < 24 and abs(cand["cy"] - ex["cy"]) < 18 for ex in phrases)
            if not dup:
                phrases.append(cand)
    return phrases


def ocr_png_phrases(
    png_bytes: bytes,
    target_width: int | None = None,
    target_height: int | None = None,
    *,
    cache_key: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    Extract clickable text phrases with exact pixel center (cx, cy).
    Preserves native resolution <= 1600px for crisp 11pt UI legibility.
    Uses in-process libtesseract, frame-hash caching, and changed-region crop OCR.
    """
    try:
        from PIL import Image, ImageChops, ImageStat
    except ImportError:
        return [], 0

    t0 = time.perf_counter()
    frame_hash = hashlib.sha1(png_bytes).hexdigest()
    f_key = (frame_hash, int(target_width or 0), int(target_height or 0))
    with _OCR_CACHE_LOCK:
        cached = _OCR_FRAME_CACHE.get(f_key)
        if cached is not None:
            _OCR_FRAME_CACHE.move_to_end(f_key)
            return _clone_phrases(cached), round((time.perf_counter() - t0) * 1000)

    im = Image.open(io.BytesIO(png_bytes)).convert("L")
    img_w, img_h = im.size
    out_w = target_width or img_w
    out_h = target_height or img_h

    scale = min(1.0, 1600.0 / max(img_w, 1))
    proc_im = (
        im.resize((max(1, int(img_w * scale)), max(1, int(img_h * scale))), Image.Resampling.BILINEAR)
        if scale < 1.0
        else im
    )
    sx = out_w / proc_im.width
    sy = out_h / proc_im.height
    is_dark = ImageStat.Stat(proc_im).mean[0] < 128

    phrases: list[dict[str, Any]] | None = None
    chain = 0
    if cache_key is not None:
        with _OCR_CACHE_LOCK:
            prev = _OCR_PREV_FRAME.get(cache_key)
        if prev is not None:
            prev_im, prev_phrases, prev_sx, prev_sy, prev_chain = prev
            if prev_im.size == proc_im.size and abs(prev_sx - sx) < 1e-4 and abs(prev_sy - sy) < 1e-4:
                diff = ImageChops.difference(prev_im, proc_im)
                bbox = diff.point(lambda d: 255 if d > 16 else 0).getbbox()
                if bbox is None:
                    phrases = _clone_phrases(prev_phrases)
                    chain = prev_chain
                elif prev_chain < _OCR_MAX_CROP_CHAIN:
                    # Re-read a FULL-WIDTH horizontal band so no phrase can be cut at a vertical edge,
                    # then grow the band until every previous phrase touching it lies wholly inside.
                    # Phrases outside the band are untouched pixels and keep their previous OCR.
                    pad = 24
                    by1 = max(0, bbox[1] - pad)
                    by2 = min(proc_im.height, bbox[3] + pad)
                    grown = True
                    while grown:
                        grown = False
                        for p in prev_phrases:
                            b = p.get("bounds") or {}
                            py1 = max(0, int(b.get("y", p.get("cy", 0)) / sy) - 3)
                            py2 = min(proc_im.height, int((b.get("y", p.get("cy", 0)) + b.get("h", 1)) / sy) + 3)
                            if py2 >= by1 and py1 <= by2 and (py1 < by1 or py2 > by2):
                                new_by1 = min(by1, py1)
                                new_by2 = max(by2, py2)
                                if new_by1 < by1 or new_by2 > by2:
                                    by1, by2 = new_by1, new_by2
                                    grown = True
                    if (by2 - by1) >= 16 and (by2 - by1) < 0.5 * proc_im.height:
                        kept: list[dict[str, Any]] = []
                        for p in prev_phrases:
                            b = p.get("bounds") or {}
                            py1 = max(0, int(b.get("y", p.get("cy", 0)) / sy) - 3)
                            py2 = min(proc_im.height, int((b.get("y", p.get("cy", 0)) + b.get("h", 1)) / sy) + 3)
                            if py2 < by1 or py1 > by2:
                                kept.append(p)
                        band_im = proc_im.crop((0, by1, proc_im.width, by2))
                        new_phrases = _run_ocr_on_image(
                            band_im, sx, sy, is_dark=is_dark, ox=0, oy=by1, outside_count=len(kept)
                        )
                        phrases = _clone_phrases(kept) + new_phrases
                        phrases.sort(key=lambda p: (int((p.get("bounds") or {}).get("y", 0)), int((p.get("bounds") or {}).get("x", 0))))
                        chain = prev_chain + 1

    if phrases is None:
        phrases = _run_ocr_on_image(proc_im, sx, sy, is_dark=is_dark)

    with _OCR_CACHE_LOCK:
        _OCR_FRAME_CACHE[f_key] = _clone_phrases(phrases)
        _OCR_FRAME_CACHE.move_to_end(f_key)
        while len(_OCR_FRAME_CACHE) > _OCR_FRAME_CACHE_MAX:
            _OCR_FRAME_CACHE.popitem(last=False)
        if cache_key is not None:
            _OCR_PREV_FRAME[cache_key] = (proc_im, _clone_phrases(phrases), sx, sy, chain)
            _OCR_PREV_FRAME.move_to_end(cache_key)
            while len(_OCR_PREV_FRAME) > _OCR_PREV_FRAME_MAX:
                _OCR_PREV_FRAME.popitem(last=False)

    return phrases, round((time.perf_counter() - t0) * 1000)


def _tesseract_cli_phrases(proc_im: Any, sx: float, sy: float, ox: int, oy: int, psm: int) -> list[dict[str, Any]]:
    """One tesseract CLI read with an explicit page-segmentation mode (6 = uniform block: reads grids of single-glyph keys)."""
    buf = io.BytesIO()
    proc_im.save(buf, format="PNG", compress_level=1)
    env = dict(os.environ)
    env.setdefault("OMP_THREAD_LIMIT", "1")
    try:
        p = subprocess.run(
            ["tesseract", "stdin", "stdout", "--oem", "1", "--psm", str(psm), "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=12,
            env=env,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if p.returncode != 0:
        return []
    return _parse_tsv_phrases(p.stdout.decode("utf-8", errors="ignore"), sx, sy, ox=ox, oy=oy)


def ocr_png_phrases_enhanced(
    png_bytes: bytes,
    target_width: int | None = None,
    target_height: int | None = None,
    *,
    region: dict[str, Any] | None = None,
    scale: float = 2.5,
    max_side: int = 2800,
    thorough: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """
    Slower, more thorough OCR for small, low-contrast or custom-drawn text (GL toolkits, numeric read-outs,
    keypads of single-glyph buttons).

    The (optional) ``region`` {x, y, width, height} is cropped from the screenshot (coordinates in the
    ``target_width`` x ``target_height`` pixel space), upscaled by ``scale``, contrast-stretched and read in several
    passes: sparse-text mode on dark-on-light, light-on-dark and lifted (light text on mid-tone buttons) copies, and
    uniform-block mode, which is what reads grids of single large glyphs that sparse mode drops. Results are merged
    (first reading of a spot wins) and returned in the original screenshot's pixel space, so the centres can be
    clicked directly. ``thorough=False`` runs the four most productive passes (used as the automatic rescue). Not cached.
    """
    try:
        from PIL import Image, ImageOps, ImageStat
    except ImportError:
        return [], 0
    t0 = time.perf_counter()
    im = Image.open(io.BytesIO(png_bytes)).convert("L")
    img_w, img_h = im.size
    out_w = float(target_width or img_w)
    out_h = float(target_height or img_h)
    kx, ky = out_w / img_w, out_h / img_h  # source-image px -> output px
    x0 = y0 = 0
    if region:
        rx = int(float(region.get("x") or 0) / kx)
        ry = int(float(region.get("y") or 0) / ky)
        rw = int(float(region.get("width") or region.get("w") or 0) / kx)
        rh = int(float(region.get("height") or region.get("h") or 0) / ky)
        x0, y0 = max(0, min(img_w - 1, rx)), max(0, min(img_h - 1, ry))
        x1, y1 = max(x0 + 1, min(img_w, x0 + max(1, rw))), max(y0 + 1, min(img_h, y0 + max(1, rh)))
        im = im.crop((x0, y0, x1, y1))
    sc = max(1.0, min(float(scale), max_side / max(im.width, im.height, 1)))
    if sc > 1.0:
        im = im.resize((max(1, int(im.width * sc)), max(1, int(im.height * sc))), Image.Resampling.LANCZOS)
    # Tesseract wants dark text on a light page; which polarity / contrast copy reads a widget best depends on the toolkit.
    is_dark = ImageStat.Stat(im).mean[0] < 128
    base = ImageOps.invert(im) if is_dark else im
    stretched = ImageOps.autocontrast(base, cutoff=0)
    sx, sy = kx / sc, ky / sc
    ox, oy = int(round(x0 * sc)), int(round(y0 * sc))
    lifted = im.point(lambda px: 255 if px < 140 else int(255 - (px - 140) * 255 / 115))
    if thorough:
        jobs: list[tuple[Any, int]] = [
            (base, 11), (ImageOps.invert(base), 11), (stretched, 11), (lifted, 11), (ImageOps.invert(stretched), 11),
            (base, 6), (stretched, 6), (ImageOps.invert(base), 6),
        ]
    else:
        jobs = [(base, 11), (lifted, 11), (base, 6), (stretched, 6)]
    merged: list[dict[str, Any]] = []
    for pim, psm in jobs:
        found = _tesseract_tsv_phrases(pim, sx, sy, ox=ox, oy=oy) if psm == 11 else _tesseract_cli_phrases(pim, sx, sy, ox, oy, psm)
        for cand in found:
            if any(abs(cand["cx"] - ex["cx"]) < 14 and abs(cand["cy"] - ex["cy"]) < 10 for ex in merged):
                continue
            merged.append(cand)
    merged.sort(key=lambda p: (p["cy"], p["cx"]))
    return merged, round((time.perf_counter() - t0) * 1000)


def extract_png_from_mcp_result(result: dict[str, Any]) -> bytes | None:
    for c in result.get("content") or []:
        if c.get("type") == "image" and c.get("data"):
            try:
                return base64.b64decode(c["data"])
            except Exception:
                return None
    return None


def _keywords(text: str) -> set[str]:
    return {
        w
        for w in re.findall(r"[a-z0-9]{2,}", (text or "").lower())
        if w not in {"the", "and", "for", "with", "into", "then", "click", "type"}
    }


def rank_and_cap(
    candidates: list[dict[str, Any]],
    goal: str,
    extra_text: str = "",
    limit: int = 28,
) -> list[dict[str, Any]]:
    if len(candidates) <= limit:
        return candidates
    kws = _keywords(goal + " " + extra_text)

    def score(c: dict[str, Any]) -> tuple[int, int]:
        blob = f"{c.get('role', '')} {c.get('label', '')} {c.get('value', '')}".lower()
        hits = sum(3 for kw in kws if kw in blob)
        role = (c.get("role") or "").lower()
        role_bonus = 2 if role in ACTIONABLE_ROLES else (1 if c.get("actions") else 0)
        if not c.get("label") and role not in TEXT_INPUT_ROLES:
            role_bonus -= 2
        return (hits + role_bonus, 1 if c.get("enabled", True) else 0)

    ranked = sorted(enumerate(candidates), key=lambda ic: (score(ic[1]), -ic[0]), reverse=True)
    kept_indices = sorted(i for i, _ in ranked[:limit])
    return [candidates[i] for i in kept_indices]


def extract_markdown_widget_roles(tree_markdown: str | None) -> dict[str, str]:
    """Extract role hints for non-actionable widgets (e.g. GTK4 `- checkbox = "<label>"`) from tree_markdown."""
    roles: dict[str, str] = {}
    if not tree_markdown:
        return roles
    for line in str(tree_markdown).splitlines():
        m = re.search(r"-\s+(checkbox|check box|radio button|radio|switch|toggle button|combobox|combo box)\s*=\s*\"([^\"]+)\"", line, re.IGNORECASE)
        if m:
            role_raw = m.group(1).strip().lower()
            lbl = m.group(2).strip().lower()
            if lbl:
                roles[lbl] = "checkbox" if role_raw in ("checkbox", "check box") else role_raw
    return roles


def parse_ax_elements(structured: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse cua-driver get_window_state(tree_format='elements') structuredContent."""
    frame_scale = float(structured.get("frame_scale") or 1.0)
    win_bounds = structured.get("window_bounds") or {}
    wx = float(win_bounds.get("x") or 0)
    wy = float(win_bounds.get("y") or 0)
    ww = float(win_bounds.get("width") or 0)
    wh = float(win_bounds.get("height") or 0)

    raw_elems = structured.get("elements") or []
    candidates: list[dict[str, Any]] = []
    status_lines: list[str] = []

    for el in raw_elems:
        if not isinstance(el, dict):
            continue
        role = str(el.get("role") or "").strip().lower()
        label = str(el.get("label") or el.get("name") or el.get("title") or el.get("description") or "").strip()
        value = str(el.get("value") if el.get("value") is not None else "").strip()
        actions = [str(a).lower() for a in (el.get("actions") or [])]
        token = el.get("element_token") or el.get("token")
        enabled = el.get("enabled", True) is not False
        checked = bool(el.get("checked"))
        selected = bool(el.get("selected"))
        focused = bool(el.get("focused"))

        # Collect readable status / label text
        if role in ("label", "static", "status bar", "heading", "paragraph", "alert"):
            txt = f"{label}: {value}".strip(": ") if value and value != label else (label or value)
            if txt and txt not in status_lines and len(status_lines) < 30:
                status_lines.append(txt[:160])

        if role in CHROME_ONLY_ROLES:
            continue
        is_actionable = (
            role in ACTIONABLE_ROLES
            or role in TEXT_INPUT_ROLES
            or bool(token and actions)
        )
        if not is_actionable:
            if label and len(status_lines) < 24 and label not in status_lines:
                status_lines.append(label[:160])
            continue

        b = el.get("frame") or el.get("bounds") or {}
        lx = ly = cx = cy = None
        if isinstance(b, dict):
            bw = float(b.get("w") or b.get("width") or 0)
            bh = float(b.get("h") or b.get("height") or 0)
            if bw > 0 and bh > 0:
                bx = float(b.get("x") or 0)
                by = float(b.get("y") or 0)
                if bx >= wx and by >= wy and (wx > 0 or wy > 0):
                    bx -= wx
                    by -= wy
                lx = bx + bw / 2.0
                ly = by + bh / 2.0
                cx = int(round(lx * frame_scale))
                cy = int(round(ly * frame_scale))

        candidates.append(
            {
                "source": "ax",
                "role": role,
                "label": label[:100],
                "value": value[:120],
                "actions": actions or (["click"] if token else []),
                "element_token": token,
                "ref": None,
                "enabled": enabled,
                "checked": checked,
                "selected": selected,
                "focused": focused,
                "lx": lx,
                "ly": ly,
                "win_w": ww,
                "win_h": wh,
                "cx": cx,
                "cy": cy,
            }
        )

    if structured.get("tree_markdown"):
        for line in str(structured["tree_markdown"]).splitlines():
            m = re.search(r'label\s*=\s*"([^"]+)"', line)
            if m:
                txt = m.group(1).strip()
                if txt and txt not in status_lines and len(status_lines) < 30:
                    status_lines.append(txt[:160])

    return candidates, status_lines


def _browser_flag(node: dict[str, Any], key: str) -> bool:
    """Read a boolean-ish state from a browser ref, top level or inside its `states` dict ('true'/'false'/'mixed')."""
    raw = node.get(key)
    if raw is None and isinstance(node.get("states"), dict):
        raw = node["states"].get(key)
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "mixed", "1", "yes")
    return bool(raw)


def parse_browser_refs(structured: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse cua-driver get_browser_state(snapshot_format='semantic_v2') structuredContent."""
    candidates: list[dict[str, Any]] = []
    status_lines: list[str] = []

    for item in (structured.get("content_refs") or [])[:16]:
        if isinstance(item, dict):
            txt = str(item.get("text") or item.get("name") or "").strip()
            if txt and txt not in status_lines:
                status_lines.append(txt[:140])
    raw_nodes = (
        structured.get("action_refs")
        or structured.get("interactive_elements")
        or structured.get("elements")
        or structured.get("refs")
        or structured.get("nodes")
        or []
    )
    if isinstance(raw_nodes, dict):
        raw_nodes = [{"ref": k, **(v if isinstance(v, dict) else {"name": str(v)})} for k, v in raw_nodes.items()]

    last_select_ref: str | None = None
    for n in raw_nodes:
        if not isinstance(n, dict):
            continue
        ref = n.get("ref") or n.get("id")
        role = str(n.get("role") or n.get("tag") or "element").strip().lower()
        label = str(n.get("name") or n.get("label") or n.get("text") or n.get("aria_label") or n.get("placeholder") or "").strip()
        value = str(n.get("value") if n.get("value") is not None else "").strip()
        if ref:
            if role in ("combobox", "combo box", "select", "listbox"):
                last_select_ref = str(ref)
            cand_entry: dict[str, Any] = {
                "source": "browser",
                "role": role,
                "label": label[:100],
                "value": value[:120],
                "actions": (
                    ["browser_select"]
                    if role in ("combobox", "combo box", "select", "listbox")
                    else (["browser_click", "browser_type"] if role in TEXT_INPUT_ROLES else ["browser_click"])
                ),
                "element_token": None,
                "ref": str(ref),
                "enabled": not _browser_flag(n, "disabled"),
                "checked": _browser_flag(n, "checked"),
                "selected": _browser_flag(n, "selected"),
                "focused": _browser_flag(n, "focused"),
                "cx": None,
                "cy": None,
            }
            if role == "option" and last_select_ref:
                cand_entry["parent_select_ref"] = last_select_ref
            candidates.append(cand_entry)
        elif label and len(status_lines) < 24:
            status_lines.append(label[:160])

    # Fallback: parse markdown/text snapshot if structured list was empty
    snap = structured.get("snapshot") or structured.get("text") or ""
    if not candidates and isinstance(snap, str) and snap:
        for line in snap.splitlines():
            m = re.search(r"\[(e\d+|ref_[a-zA-Z0-9_-]+)\]\s*([a-zA-Z0-9_-]+)?\s*(.*)", line)
            if m:
                ref, role, rest = m.group(1), (m.group(2) or "element").lower(), m.group(3).strip(' :"')
                candidates.append(
                    {
                        "source": "browser",
                        "role": role,
                        "label": rest[:100],
                        "value": "",
                        "actions": ["browser_click"],
                        "element_token": None,
                        "ref": ref,
                        "enabled": True,
                        "checked": False,
                        "selected": False,
                        "focused": False,
                        "cx": None,
                        "cy": None,
                    }
                )
    return candidates, status_lines


_ESC_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029]")


def escape_field(text: Any, max_len: int | None = None) -> str:
    """
    Make untrusted label/value text safe to embed in the line-oriented state text.

    Backslash, double quote, newline, CR, tab and the pipe character become the escapes
    backslash-backslash, backslash-quote, \\n, \\r, \\t and \\x7c; other control characters
    (including the Unicode line separators that `str.splitlines` honours) become spaces.
    The parser in `decision_models` reverses exactly this mapping, so a field round-trips
    and can never open a new line, forge a `[N] role |` candidate, or a `Status:` /
    `Step History:` header.
    """
    s = "" if text is None else str(text)
    if max_len is not None and len(s) > max_len:
        s = s[:max_len]
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t").replace("|", "\\x7c")
    return _ESC_CTRL_RE.sub(" ", s)


def unescape_field(text: str) -> str:
    """Inverse of `escape_field` (unknown backslash sequences are left untouched)."""
    if "\\" not in text:
        return text
    return re.sub(r'\\(x7c|["\\nrt])', lambda m: {"x7c": "|", "n": "\n", "r": "\r", "t": "\t"}.get(m.group(1), m.group(1)), text)


def format_candidate_line(idx: int, cand: dict[str, Any]) -> str:
    role = escape_field(cand.get("role") or "control", 40)
    parts = [f"[{idx}] {role}", f'label="{escape_field(cand.get("label") or "")}"']
    if cand.get("value"):
        parts.append(f'value="{escape_field(cand["value"])}"')
    flags: list[str] = []
    if cand.get("checked"):
        flags.append("checked")
    if cand.get("selected"):
        flags.append("selected")
    if cand.get("focused"):
        flags.append("focused")
    if cand.get("enabled") is False:
        flags.append("disabled")
    if flags:
        parts.append("state=" + ",".join(flags))
    if cand.get("actions"):
        parts.append("actions=" + ",".join(escape_field(a, 24) for a in cand["actions"][:3]))
    if cand.get("source") == "ocr":
        parts.append("src=ocr")
    return " | ".join(parts)


def state_fingerprint(title: str, candidates: list[dict[str, Any]], status_lines: list[str]) -> str:
    h = hashlib.sha1()
    h.update(title.encode("utf-8", errors="ignore"))
    for s in status_lines[:20]:
        h.update(b"\x1e")
        h.update(s.encode("utf-8", errors="ignore"))
    for c in candidates[:32]:
        h.update(b"\x1f")
        h.update(
            f"{c.get('role')}|{c.get('label')}|{c.get('value')}|{c.get('checked')}|{c.get('selected')}|{c.get('enabled')}".encode(
                "utf-8", errors="ignore"
            )
        )
    return h.hexdigest()[:16]
