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
import hashlib
import io
import re
import subprocess
import time
from typing import Any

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


def _tesseract_tsv_phrases(proc_im: Any, sx: float, sy: float) -> list[dict[str, Any]]:
    buf = io.BytesIO()
    proc_im.save(buf, format="PNG", compress_level=1)
    try:
        p = subprocess.run(
            ["tesseract", "stdin", "stdout", "--oem", "1", "--psm", "11", "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=8,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if p.returncode != 0:
        return []

    lines_map: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    for raw in p.stdout.decode("utf-8", errors="ignore").splitlines()[1:]:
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
            {"text": text, "conf": conf, "x1": left, "y1": top, "x2": left + w, "y2": top + h}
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


def ocr_png_phrases(
    png_bytes: bytes,
    target_width: int | None = None,
    target_height: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    Extract clickable text phrases with exact pixel center (cx, cy).
    Preserves native resolution <= 1600px for crisp 11pt UI legibility.
    """
    try:
        from PIL import Image, ImageOps, ImageStat
    except ImportError:
        return [], 0

    t0 = time.perf_counter()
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
    pass1_im = ImageOps.invert(proc_im) if is_dark else proc_im
    phrases = _tesseract_tsv_phrases(pass1_im, sx, sy)

    # Dark-mode colored-button rescue pass ONLY when Pass 1 is sparse (<= 5 phrases)
    # so standard GTK/Qt dark UIs pay only 1 fast (~150ms) pass while dark canvases rescue colored buttons!
    if is_dark and len(phrases) <= 4:
        lifted_im = proc_im.point(lambda px: 255 if px < 132 else int(255 - (px - 132) * 255 / 123))
        extra = _tesseract_tsv_phrases(lifted_im, sx, sy)
        for cand in extra:
            dup = any(abs(cand["cx"] - ex["cx"]) < 24 and abs(cand["cy"] - ex["cy"]) < 18 for ex in phrases)
            if not dup:
                phrases.append(cand)

    return phrases, round((time.perf_counter() - t0) * 1000)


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

    if not status_lines and structured.get("tree_markdown"):
        for line in str(structured["tree_markdown"]).splitlines():
            m = re.search(r'label\s*=\s*"([^"]+)"', line)
            if m and m.group(1) not in status_lines and len(status_lines) < 24:
                status_lines.append(m.group(1)[:140])

    return candidates, status_lines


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

    for n in raw_nodes:
        if not isinstance(n, dict):
            continue
        ref = n.get("ref") or n.get("id")
        role = str(n.get("role") or n.get("tag") or "element").strip().lower()
        label = str(n.get("name") or n.get("label") or n.get("text") or n.get("aria_label") or n.get("placeholder") or "").strip()
        value = str(n.get("value") if n.get("value") is not None else "").strip()
        if ref:
            candidates.append(
                {
                    "source": "browser",
                    "role": role,
                    "label": label[:100],
                    "value": value[:120],
                    "actions": ["browser_click", "browser_type"] if role in TEXT_INPUT_ROLES else ["browser_click"],
                    "element_token": None,
                    "ref": str(ref),
                    "enabled": not bool(n.get("disabled")),
                    "checked": bool(n.get("checked")),
                    "selected": bool(n.get("selected")),
                    "focused": bool(n.get("focused")),
                    "cx": None,
                    "cy": None,
                }
            )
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


def format_candidate_line(idx: int, cand: dict[str, Any]) -> str:
    parts = [f"[{idx}] {cand.get('role') or 'control'}", f'label="{cand.get("label") or ""}"']
    if cand.get("value"):
        parts.append(f'value="{cand["value"]}"')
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
        parts.append("actions=" + ",".join(cand["actions"][:3]))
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
