"""
Helpers that make long, real-world tasks practical.

Everything here is app-agnostic and free of GUI side effects except where a function is handed a tool
executor. Nothing keys on an application name or on the label of a specific example.

  - ``wait_for``            progress-aware waiting (text, element state, window title, file growth)
  - ``snapshot_dir`` / ``diff_snapshots``   what files did a task create or change
  - ``build_failure_report``  a compact explanation when ``cua_act`` did not complete
  - ``find_overlay_dismiss``  conservative detection of a dismissible banner / consent overlay
  - ``validation_message``    natural wording of form validation messages
  - ``read_text_regions``     region-of-interest OCR with upscaling (display read-outs, small text)
  - ``file_dialog``          type a path into a native open / save dialog and confirm it
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from .config import STATE_DIR
from .perception import (
    extract_png_from_mcp_result,
    ocr_png_phrases,
    ocr_png_phrases_enhanced,
    parse_ax_elements,
    parse_browser_refs,
)

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]

# --------------------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------------------

_TEXT_KEYS = ("text", "name", "label", "value", "title", "description", "aria_label", "placeholder", "window_title")
_BIG_TEXT_KEYS = ("tree_markdown", "snapshot")


def _fold(text: Any) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", s).strip().casefold()


def _alnum(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _fold(text))


def collect_text(obj: Any, out: list[str] | None = None, *, limit: int = 4000) -> list[str]:
    """Every human-readable string in a structured tool result (labels, values, names, markdown trees)."""
    if out is None:
        out = []
    if len(out) >= limit:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str):
                if k in _TEXT_KEYS and v.strip():
                    out.append(v)
                elif k in _BIG_TEXT_KEYS and v.strip():
                    out.append(v)
            elif isinstance(v, (dict, list)):
                collect_text(v, out, limit=limit)
    elif isinstance(obj, list):
        for item in obj:
            collect_text(item, out, limit=limit)
    return out


def text_present(needle: str, haystack_parts: list[str], *, loose: bool = False) -> bool:
    """Case/accent-insensitive containment. ``loose`` also ignores punctuation and spacing (for OCR text)."""
    n = _fold(needle)
    if not n:
        return False
    blob = _fold(" \n ".join(haystack_parts))
    if n in blob:
        return True
    if loose:
        na = _alnum(needle)
        return len(na) >= 3 and na in _alnum(" ".join(haystack_parts))
    return False


# --------------------------------------------------------------------------------------
# Validation wording (post-action error detection)
# --------------------------------------------------------------------------------------

_VALIDATION_RE = re.compile(
    r"\b(?:must\s+(?:be|contain|have|match|not|include|start|end)|should\s+(?:be|contain|have|match)\s+(?:at\s+least|between|a\s+valid)|"
    r"do(?:es)?\s*n[o']?t\s+match|doesn't\s+match|don't\s+match|not\s+match(?:ing)?|mismatch|"
    r"enter\s+(?:a|an|your)\s+(?:valid|correct)|please\s+(?:enter|provide|select|choose|fill|correct|try)|"
    r"(?:is|are)\s+required|required\s+field|field\s+is\s+required|cannot\s+be\s+(?:blank|empty)|can't\s+be\s+(?:blank|empty)|"
    r"too\s+(?:short|long|weak|small|large)|at\s+least\s+\d+\s+(?:characters?|letters?|digits?|numbers?|chars?)|"
    r"at\s+most\s+\d+\s+(?:characters?|letters?)|already\s+(?:taken|exists?|in\s+use|registered)|"
    r"not\s+a\s+valid|isn't\s+valid|is\s+not\s+valid|incorrect|try\s+again|"
    r"wrong\s+(?:password|username|format|value)|unknown\s+(?:user|username|email)|"
    r"unavailable|not\s+allowed|not\s+permitted|unsupported)\b",
    re.IGNORECASE,
)
_NEGATED_VALIDATION_RE = re.compile(r"\b(?:no|0|zero|without)\s+(?:validation\s+)?(?:errors?|problems?|issues?)\b", re.IGNORECASE)


def validation_message(text: str) -> bool:
    """True when ``text`` reads like a form validation / rejection message (natural wording, not just 'error')."""
    t = _fold(text)[:300]
    if not t or _NEGATED_VALIDATION_RE.search(t):
        return False
    return bool(_VALIDATION_RE.search(t))


# --------------------------------------------------------------------------------------
# Overlay / banner dismissal (opt-in)
# --------------------------------------------------------------------------------------

_DISMISS_LABELS = {
    "close", "dismiss", "close banner", "dismiss banner", "close dialog", "no thanks", "no, thanks", "no thank you",
    "not now", "got it", "reject all", "reject", "decline", "decline all", "deny", "necessary only", "only necessary",
    "continue without accepting", "skip", "close notification", "close message", "hide",
}
_OVERLAY_HINT_RE = re.compile(
    r"\b(?:cookies?|consent|gdpr|privacy|we\s+use|banner|donat\w*|fundrais\w*|subscribe|newsletter|notification|"
    r"announcement|promo\w*|survey|feedback|welcome|what's\s+new|tip\s+of\s+the\s+day|not\s+now|no\s+thanks)\b",
    re.IGNORECASE,
)
_DISMISS_ROLES = {"button", "push button", "link", "image", "graphic", "toggle button"}


def find_overlay_dismiss(
    cands: list[dict[str, Any]],
    status_lines: list[str],
    goal: str,
    quoted_labels: list[str],
) -> dict[str, Any] | None:
    """
    Return the single dismiss control of a consent / promo overlay, or None.

    Conservative on purpose: the page must show overlay wording, exactly one enabled dismiss-style control must
    be visible, it must not be a control the goal itself names, and the goal must not be about dismissing.
    Accept-style buttons ("Accept all", "I agree") are never candidates: a banner is declined or closed, never consented.
    """
    blob = " ".join(list(status_lines) + [str(c.get("label") or "") for c in cands])
    if not _OVERLAY_HINT_RE.search(blob):
        return None
    named = {_fold(q) for q in quoted_labels}
    goal_low = _fold(goal)
    matches = []
    for c in cands:
        lbl = _fold(c.get("label"))
        if lbl not in _DISMISS_LABELS or c.get("enabled") is False:
            continue
        if str(c.get("role") or "").lower() not in _DISMISS_ROLES:
            continue
        if lbl in named or re.search(rf"\b{re.escape(lbl)}\b", goal_low):
            return None  # the goal talks about this control: let the normal loop decide
        matches.append(c)
    return matches[0] if len(matches) == 1 else None


# --------------------------------------------------------------------------------------
# Files produced by a task
# --------------------------------------------------------------------------------------

_MAX_FILES = 5000
_MAX_DEPTH = 8


def _norm_dir(path: str) -> Path:
    p = Path(os.path.expanduser(str(path))).resolve()
    if not p.is_dir():
        raise ValueError(f"not a directory: {path}")
    return p


def snapshot_dir(path: str, *, max_files: int = _MAX_FILES, max_depth: int = _MAX_DEPTH) -> dict[str, tuple[int, int]]:
    """{absolute file path: (mtime_ns, size)} for regular files under ``path`` (symlinks are never followed)."""
    root = _norm_dir(path)
    out: dict[str, tuple[int, int]] = {}
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        depth = len(Path(dirpath).parts) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                if os.path.islink(fp):
                    continue
                st = os.stat(fp)
            except OSError:
                continue
            out[fp] = (st.st_mtime_ns, st.st_size)
            if len(out) >= max_files:
                return out
    return out


def diff_snapshots(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> dict[str, list[dict[str, Any]]]:
    created: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    for fp, (mt, size) in sorted(after.items()):
        prev = before.get(fp)
        if prev is None:
            created.append({"path": fp, "size": size})
        elif prev != (mt, size):
            modified.append({"path": fp, "size": size, "previous_size": prev[1]})
    for fp in sorted(set(before) - set(after)):
        deleted.append({"path": fp})
    return {"created": created, "modified": modified, "deleted": deleted}


def files_report(
    directory: str,
    before: dict[str, tuple[int, int]],
    *,
    settle_ms: int = 300,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Diff ``directory`` against ``before`` and say which changed files are still growing (a write in progress)."""
    after = snapshot_dir(directory)
    diff = diff_snapshots(before, after)
    changed = [e["path"] for e in diff["created"] + diff["modified"]]
    growing: list[str] = []
    if changed and settle_ms > 0:
        sleep(settle_ms / 1000.0)
        for fp in changed:
            try:
                if os.stat(fp).st_size != after.get(fp, (0, -1))[1]:
                    growing.append(fp)
            except OSError:
                pass
        if growing:
            again = snapshot_dir(directory)
            diff = diff_snapshots(before, again)
    out: dict[str, Any] = {"directory": str(_norm_dir(directory)), **diff, "still_growing": growing}
    out["count"] = len(diff["created"]) + len(diff["modified"])
    return out


# --------------------------------------------------------------------------------------
# Failure report
# --------------------------------------------------------------------------------------

FAIL_DIR = STATE_DIR / "failures"
_MAX_FAIL_SHOTS = 30


def save_failure_screenshot(img: dict[str, Any] | None, *, directory: Path | None = None) -> str | None:
    """Write the final screenshot of a failed ``cua_act`` to the private state dir; returns its path (pruned to the newest 30)."""
    if not img or not img.get("data"):
        return None
    import base64

    d = directory or FAIL_DIR
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        name = f"act-{time.strftime('%Y%m%d-%H%M%S')}-{time.monotonic_ns() % 100000:05d}.png"
        path = d / name
        path.write_bytes(base64.b64decode(img["data"]))
        os.chmod(path, 0o600)
        shots = sorted(d.glob("act-*.png"), key=lambda p: p.stat().st_mtime)
        for old in shots[:-_MAX_FAIL_SHOTS]:
            old.unlink(missing_ok=True)
        return str(path)
    except (OSError, ValueError):
        return None


_SUGGESTIONS = {
    "escalate_system2": "Look at screenshot_path, then act with the native click/type tools or reword the goal to name the control exactly as it is labelled.",
    "error_indicated": "The app reported a problem: read new_errors, fix the input and call cua_act again instead of repeating the same goal.",
    "unconfirmed": "The action was sent but nothing confirmed it. Check visible_text or screenshot_path before repeating it; repeating may double the effect.",
    "action_error": "The input was refused or its outcome is unknown. Check screenshot_path before retrying; the click may already have landed.",
    "max_steps_reached": "The goal needs more steps than allowed or is not progressing. Split it into smaller cua_act calls or raise max_steps.",
}


def build_failure_report(
    *,
    status: str,
    reason: str,
    goal: str,
    trace: list[dict[str, Any]],
    obs: dict[str, Any] | None,
    results: dict[str, Any] | None,
    expected_clause: str | None,
    new_errors: list[str] | None,
    screenshot_path: str | None,
    pending_texts: dict[str, str] | None = None,
    windows_opened: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compact, agent-readable explanation of a non-completed ``cua_act``."""
    cands = list((obs or {}).get("candidates") or [])
    res = results or {}
    cand_q = res.get("candidate") or {}
    dist = cand_q.get("distribution") if isinstance(cand_q.get("distribution"), dict) else {}
    ranked: list[tuple[float, int]] = []
    for k, v in dist.items():
        if str(k).isdigit() and int(k) < len(cands):
            try:
                ranked.append((float(v), int(k)))
            except (TypeError, ValueError):
                continue
    if not ranked and str(cand_q.get("answer") or "").isdigit() and int(cand_q["answer"]) < len(cands):
        ranked.append((float(cand_q.get("confidence") or 0.0), int(cand_q["answer"])))
    ranked.sort(reverse=True)
    considered = []
    for score, idx in ranked[:3]:
        c = cands[idx]
        considered.append(
            {
                "label": str(c.get("label") or c.get("role") or "")[:60],
                "role": c.get("role"),
                "source": c.get("source"),
                "score": round(score, 3),
            }
        )
    last = trace[-1] if trace else {}
    visible = [str(s)[:80] for s in ((obs or {}).get("status_lines") or [])[:8]]
    labels = [str(c.get("label"))[:40] for c in cands if c.get("label")][:10]
    saw: str
    if new_errors:
        saw = f"error text on screen: {new_errors[0][:120]!r}"
    elif status == "unconfirmed":
        saw = "no change on screen that confirms the goal"
    elif status == "escalate_system2":
        saw = reason or "no control scored high enough"
    else:
        saw = reason or "unexpected state"
    report: dict[str, Any] = {
        "outcome": status,
        "stopped_on_step": int(last.get("step") or len(trace) or 0),
        "stopped_on_action": last.get("action_kind"),
        "expected": (expected_clause or goal)[:200],
        "saw": saw[:240],
        "reason": (reason or "")[:240],
        "candidates_considered": considered,
        "visible_controls": labels,
        "visible_text": visible,
        "screenshot_path": screenshot_path,
        "next_step": _SUGGESTIONS.get(status, "Inspect screenshot_path and decide manually."),
    }
    if new_errors:
        report["new_errors"] = [e[:160] for e in new_errors[:3]]
    if pending_texts:
        report["text_inputs_not_typed"] = sorted(pending_texts)
    if windows_opened:
        report["windows_opened"] = windows_opened
    return report


# --------------------------------------------------------------------------------------
# Window tracking (modal dialogs, popups, wizards appearing mid-task)
# --------------------------------------------------------------------------------------


def list_pid_windows(exec_tool: ToolExecutor, route: dict[str, Any], pid: int) -> dict[int, dict[str, Any]]:
    res = exec_tool("list_windows", dict(route))
    if res.get("isError"):
        return {}
    wins = (res.get("structuredContent") or {}).get("windows") or []
    out: dict[int, dict[str, Any]] = {}
    for w in wins:
        try:
            if int(w.get("pid") or -1) == int(pid):
                out[int(w["window_id"])] = {
                    "window_id": int(w["window_id"]),
                    "title": str(w.get("title") or "")[:80],
                    "width": w.get("width"),
                    "height": w.get("height"),
                }
        except (TypeError, ValueError, KeyError):
            continue
    return out


def diff_windows(before: dict[int, dict[str, Any]], after: dict[int, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    opened = [after[k] for k in after if k not in before]
    closed = [before[k] for k in before if k not in after]
    return opened, closed


# --------------------------------------------------------------------------------------
# wait_for
# --------------------------------------------------------------------------------------


def _as_list(v: Any) -> list[str]:
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v if str(x).strip()]
    return [str(v)]


class WaitError(Exception):
    pass


def _read_state(
    engine: Any,
    exec_tool: ToolExecutor,
    params: dict[str, Any],
    *,
    want_ocr: bool,
    ocr_enhanced: bool,
    needles: list[str],
) -> dict[str, Any]:
    """One observation: {'parts': [str], 'cands': [...], 'title': str, 'ocr': bool, 'truncated': bool}."""
    route = engine._base_route(params)
    if params.get("target_id") and params.get("tab_id"):
        res = exec_tool(
            "get_browser_state",
            {**route, "target_id": params["target_id"], "tab_id": params["tab_id"], "snapshot_format": "semantic_v2", "include_screenshot": False},
        )
        if res.get("isError"):
            raise WaitError(f"get_browser_state failed: {engine._err_text(res)}")
        st = res.get("structuredContent") or {}
        cands, status = parse_browser_refs(st)
        return {"parts": collect_text(st) + status, "cands": cands, "title": str(st.get("title") or ""), "ocr": False, "truncated": False}

    pid, wid = params.get("pid"), params.get("window_id")
    if not pid or not wid:
        raise WaitError("Provide (pid + window_id) or (target_id + tab_id) for text / element conditions.")
    res = exec_tool(
        "get_window_state",
        {**route, "pid": int(pid), "window_id": int(wid), "tree_format": "both", "include_screenshot": False, "max_elements": 400, "timeout_ms": 1500},
    )
    if res.get("isError"):
        raise WaitError(f"get_window_state failed: {engine._err_text(res)}")
    st = res.get("structuredContent") or {}
    cands, status = parse_ax_elements(st)
    parts = collect_text(st) + status
    state = {
        "parts": parts,
        "cands": cands,
        "title": str(st.get("window_title") or ""),
        "ocr": False,
        "truncated": bool(st.get("truncated")) and st.get("elements_complete") is not True,
    }
    missing = [n for n in needles if not text_present(n, parts)]
    if want_ocr and (missing or not needles):
        shot = exec_tool(
            "get_window_state",
            {**route, "pid": int(pid), "window_id": int(wid), "include_accessibility_tree": False, "include_screenshot": True},
        )
        png = extract_png_from_mcp_result(shot) if not shot.get("isError") else None
        if png:
            sst = shot.get("structuredContent") or {}
            sw, sh = sst.get("screenshot_width"), sst.get("screenshot_height")
            phrases, _ = ocr_png_phrases(png, sw, sh)
            state["parts"] = parts + [p["label"] for p in phrases]
            state["ocr"] = True
            if ocr_enhanced and any(not text_present(n, state["parts"], loose=True) for n in needles):
                more, _ = ocr_png_phrases_enhanced(png, sw, sh)
                state["parts"] = state["parts"] + [p["label"] for p in more]
    return state


def run_wait_for(
    engine: Any,
    exec_tool: ToolExecutor,
    params: dict[str, Any],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """
    Wait until EVERY given condition holds, without a model call per poll.

    Conditions: text_appears, text_disappears (string or list), element_enabled (label), window_title /
    window_title_gone (substring, optional pid), file_exists, file_stable (path unchanged for stable_ms).
    Returns {status: satisfied|timeout|error, conditions: [...], waited_ms, polls, ...}. A timeout is a
    normal, informative result (``satisfied`` is false), not an exception.
    """
    appears = _as_list(params.get("text_appears"))
    gone = _as_list(params.get("text_disappears"))
    enabled = _as_list(params.get("element_enabled"))
    title = _as_list(params.get("window_title"))
    title_gone = _as_list(params.get("window_title_gone"))
    file_exists = _as_list(params.get("file_exists"))
    file_stable = _as_list(params.get("file_stable"))
    if not (appears or gone or enabled or title or title_gone or file_exists or file_stable):
        raise ValueError("Give at least one condition: text_appears, text_disappears, element_enabled, window_title, window_title_gone, file_exists or file_stable.")

    timeout_ms = max(100, min(600_000, int(params.get("timeout_ms") or 30_000)))
    poll_ms = max(50, min(5_000, int(params.get("poll_ms") or 400)))
    stable_ms = max(200, min(60_000, int(params.get("stable_ms") or 1_500)))
    use_ocr = str(params.get("use_ocr") or "auto")
    needs_obs = bool(appears or gone or enabled)
    want_ocr = use_ocr != "never" and bool(appears or gone)
    sandbox = params.get("sandbox")
    if (title or title_gone) and not (params.get("pid") or sandbox):
        # Without a scope this would list every window of the user's main desktop and act as a title-probing oracle.
        raise ValueError("window_title / window_title_gone need `pid` (the app's process id) or `sandbox`; they never scan the whole main desktop.")
    route = engine._base_route(params)
    if sandbox:
        route["sandbox"] = sandbox

    start = clock()
    deadline = start + timeout_ms / 1000.0
    polls = 0
    interval = poll_ms / 1000.0
    gone_streak: dict[str, int] = {}
    file_marks: dict[str, tuple[tuple[int, int], float]] = {}  # path -> ((size, mtime_ns), since when unchanged)
    obs_fail = 0
    last: dict[str, Any] = {}
    last_state: dict[str, Any] = {}

    def result(status: str, conds: list[dict[str, Any]], extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": status,
            "satisfied": status == "satisfied",
            "waited_ms": int((clock() - start) * 1000),
            "polls": polls,
            "conditions": conds,
        }
        if status == "timeout":
            unmet = [c for c in conds if not c["met"]]
            out["unmet"] = [f"{c['condition']}: {c['value']}" for c in unmet]
            out["hint"] = "The condition never held. Check the screen (cua_act with a failure_report, or get_window_state) before waiting again; raise timeout_ms only if the task is genuinely slow."
        if last_state:
            out["last_title"] = last_state.get("title")
            out["last_text_sample"] = [str(p)[:80] for p in last_state.get("parts", [])[:12]]
            out["used_ocr"] = bool(last_state.get("ocr"))
        if extra:
            out.update(extra)
        return out

    while True:
        polls += 1
        conds: list[dict[str, Any]] = []
        # --- files (no GUI cost) ---
        now = clock()
        for fp in file_exists:
            ok = os.path.exists(os.path.expanduser(fp))
            conds.append({"condition": "file_exists", "value": fp, "met": ok})
        for fp in file_stable:
            p = os.path.expanduser(fp)
            met = False
            detail: dict[str, Any] = {}
            try:
                st = os.stat(p)
                size = st.st_size
                sig = (size, st.st_mtime_ns)  # an in-place rewrite at the same size still changes mtime
                prev = file_marks.get(p)
                if prev is None or prev[0] != sig:
                    file_marks[p] = (sig, now)
                    detail = {"size": size, "growing": prev is not None}
                else:
                    stable_for = (now - prev[1]) * 1000.0
                    met = stable_for >= stable_ms and size > 0
                    detail = {"size": size, "stable_ms": int(stable_for)}
            except OSError:
                file_marks.pop(p, None)
                detail = {"exists": False}
            conds.append({"condition": "file_stable", "value": fp, "met": met, **detail})
        # --- windows (cheap) ---
        if title or title_gone:
            res = exec_tool("list_windows", dict(route) if not params.get("pid") else {**route})
            wins = (res.get("structuredContent") or {}).get("windows") or [] if not res.get("isError") else []
            if params.get("pid"):
                wins = [w for w in wins if int(w.get("pid") or -1) == int(params["pid"])]
            titles = [str(w.get("title") or "") for w in wins]
            for t in title:
                conds.append({"condition": "window_title", "value": t, "met": any(_fold(t) in _fold(x) for x in titles)})
            for t in title_gone:
                conds.append({"condition": "window_title_gone", "value": t, "met": not any(_fold(t) in _fold(x) for x in titles)})
        # --- screen text / element state ---
        if needs_obs:
            try:
                last_state = _read_state(
                    engine,
                    exec_tool,
                    params,
                    want_ocr=want_ocr,
                    ocr_enhanced=bool(params.get("enhanced_ocr", True)),
                    needles=appears + [g for g in gone if want_ocr],
                )
                obs_fail = 0
            except WaitError as exc:
                obs_fail += 1
                if obs_fail >= 5:
                    return result("error", conds, {"error": str(exc)})
                last_state = {}
            if last_state:
                parts = last_state["parts"]
                loose = bool(last_state.get("ocr"))
                for t in appears:
                    conds.append({"condition": "text_appears", "value": t, "met": text_present(t, parts, loose=loose)})
                for t in gone:
                    present = text_present(t, parts, loose=loose)
                    gone_streak[t] = 0 if present else gone_streak.get(t, 0) + 1
                    # A read of a half-truncated tree must not count as "gone": require two clean absent reads.
                    need = 2 if last_state.get("truncated") or polls < 2 else 1
                    conds.append({"condition": "text_disappears", "value": t, "met": gone_streak[t] >= need})
                for t in enabled:
                    hits = [c for c in last_state["cands"] if _fold(t) in _fold(c.get("label"))]
                    conds.append(
                        {
                            "condition": "element_enabled",
                            "value": t,
                            "met": any(c.get("enabled") is not False for c in hits),
                            "found": bool(hits),
                        }
                    )
            else:
                for t in appears:
                    conds.append({"condition": "text_appears", "value": t, "met": False})
                for t in gone:
                    conds.append({"condition": "text_disappears", "value": t, "met": False})
                for t in enabled:
                    conds.append({"condition": "element_enabled", "value": t, "met": False, "found": False})
        last = {"conds": conds}
        if conds and all(c["met"] for c in conds):
            return result("satisfied", conds)
        if clock() >= deadline:
            return result("timeout", conds)
        sleep(min(interval, max(0.0, deadline - clock())))
        interval = min(2.0, interval * 1.25)


# --------------------------------------------------------------------------------------
# Region-of-interest OCR (display read-outs, small text)
# --------------------------------------------------------------------------------------


def read_text_regions(
    png: bytes,
    width: int | None,
    height: int | None,
    *,
    region: dict[str, Any] | None = None,
    scale: float = 2.5,
) -> dict[str, Any]:
    """
    OCR a window screenshot (optionally one region) with upscaling and several contrast passes.

    ``region`` is {x, y, width, height} in the same pixel space as the screenshot of ``get_window_state``.
    Returns {text, lines: [{text, x, y, w, h, confidence}], words: [{text, cx, cy}] (click-ready centres), region}.
    """
    phrases, ms = ocr_png_phrases_enhanced(png, width, height, region=region, scale=scale)
    rows: list[list[dict[str, Any]]] = []
    for p in sorted(phrases, key=lambda p: (p["cy"], p["cx"])):
        if rows and abs(rows[-1][0]["cy"] - p["cy"]) <= max(8, int((rows[-1][0].get("bounds") or {}).get("h", 12) * 0.6)):
            rows[-1].append(p)
        else:
            rows.append([p])
    lines = []
    for row in rows:
        row.sort(key=lambda p: p["cx"])
        text = " ".join(p["label"] for p in row)
        b0 = row[0].get("bounds") or {}
        lines.append(
            {
                "text": text,
                "x": min((p.get("bounds") or {}).get("x", p["cx"]) for p in row),
                "y": min((p.get("bounds") or {}).get("y", p["cy"]) for p in row),
                "w": sum((p.get("bounds") or {}).get("w", 0) for p in row),
                "h": b0.get("h", 0),
                "confidence": round(sum(float(p.get("ocr_conf") or 0) for p in row) / len(row), 1),
            }
        )
    words = [{"text": p["label"], "cx": p["cx"], "cy": p["cy"], "confidence": p.get("ocr_conf")} for p in sorted(phrases, key=lambda p: (p["cy"], p["cx"]))]
    return {"text": "\n".join(ln["text"] for ln in lines), "lines": lines, "words": words, "region": region, "ocr_ms": ms}


# --------------------------------------------------------------------------------------
# Native file dialog (open / save)
# --------------------------------------------------------------------------------------

# A chooser title STARTS with a dialog verb ("Save File As", "Export Audio", "Choose files") and is not shaped like a
# document window ("export.csv - Editor", "Open Questions - Notes": a spaced dash means "<document> - <app>").
_DIALOG_TITLE_RE = re.compile(r"^\s*(open|save|export|import|choose|select|browse|upload)\b(?!.*\s[-\u2013\u2014]\s)", re.IGNORECASE)


def find_dialog_windows(wins: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    return [w for w in wins.values() if _DIALOG_TITLE_RE.search(str(w.get("title") or ""))]


def run_file_dialog(
    engine: Any,
    exec_tool: ToolExecutor,
    params: dict[str, Any],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """
    Type a path into a native open/save dialog and confirm it, by keyboard only.

    The dialog must already be open (a hotkey or menu item opened it). It is located as a window of the same
    process whose title reads like a file chooser, or taken from ``dialog_window_id``. The path is typed into the
    location/file-name field the toolkit focuses (Ctrl+L first for GTK-style choosers, which opens a location
    entry that accepts absolute paths), then Return confirms. Success needs a confirming observation: the dialog
    window disappeared, and for ``mode='save'`` the file (or ``expect_file``) exists.
    """
    path = str(params.get("path") or "").strip()
    if not path:
        raise ValueError("`path` is required.")
    mode = str(params.get("mode") or "open").lower()
    pid = int(params["pid"]) if params.get("pid") else None
    route = engine._base_route(params)
    if params.get("sandbox"):
        route["sandbox"] = params["sandbox"]
    if pid is None:
        raise ValueError("`pid` (the app's process id) is required.")

    dlg_pid = [pid]

    def windows() -> dict[int, dict[str, Any]]:
        return list_pid_windows(exec_tool, route, dlg_pid[0])

    def portal_dialogs() -> list[dict[str, Any]]:
        """Chooser windows of ANOTHER process in the same sandbox (xdg-desktop-portal serves them)."""
        res = exec_tool("list_windows", dict(route))
        out = []
        for w in ((res.get("structuredContent") or {}).get("windows") or []) if not res.get("isError") else []:
            try:
                if int(w.get("pid") or -1) != int(pid) and _DIALOG_TITLE_RE.search(str(w.get("title") or "")):
                    out.append({"window_id": int(w["window_id"]), "pid": int(w["pid"])})
            except (TypeError, ValueError, KeyError):
                continue
        return out

    dlg_id = int(params["dialog_window_id"]) if params.get("dialog_window_id") else None
    wait_ms = max(500, min(30_000, int(params.get("wait_ms") or 6_000)))
    t0 = clock()
    while dlg_id is None and (clock() - t0) * 1000 < wait_ms:
        cands = find_dialog_windows(windows())
        if len(cands) > 1:
            return {"status": "ambiguous_dialog", "completed": False, "candidates": [{"window_id": w["window_id"], "title": w.get("title")} for w in cands],
                    "reason": "More than one window looks like a file chooser. Pass `dialog_window_id` to pick one; nothing was typed."}
        if cands:
            dlg_id = int(cands[0]["window_id"])
            break
        if route.get("sandbox"):  # never look at other processes on the main desktop
            pd = portal_dialogs()
            if len(pd) > 1:
                return {"status": "ambiguous_dialog", "completed": False, "candidates": [{"window_id": w["window_id"]} for w in pd],
                        "reason": "More than one window looks like a file chooser. Pass `dialog_window_id` to pick one; nothing was typed."}
            if pd:
                dlg_id, dlg_pid[0] = pd[0]["window_id"], pd[0]["pid"]
                break
        sleep(0.25)
    if dlg_id is None:
        return {"status": "no_dialog", "completed": False, "reason": "No file chooser window of this process is open. Open it first (for example with its hotkey), then call again."}

    base = {**route, "pid": dlg_pid[0], "window_id": dlg_id}
    steps_done: list[str] = []
    # A freshly mapped dialog needs a moment to take keyboard focus; input sent before that is refused as "target busy".
    sleep(max(0.0, min(5.0, float(params.get("settle_ms") if params.get("settle_ms") is not None else 900) / 1000.0)))
    exec_tool("get_window_state", {**base, "include_accessibility_tree": False, "include_screenshot": True})

    def call(tool: str, extra: dict[str, Any]) -> dict[str, Any]:
        r = exec_tool(tool, {**base, **extra})
        steps_done.append(f"{tool}:{'ok' if not r.get('isError') else 'error'}")
        return r

    expect = os.path.expanduser(str(params.get("expect_file") or (path if mode == "save" else "")))

    def file_sig() -> tuple[int, int] | None:
        try:
            st = os.stat(expect)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    before_sig = file_sig() if expect else None  # a pre-existing file only counts if the dialog changed it
    strategy = str(params.get("strategy") or "direct").lower()
    known_ids = set(windows())
    typed_err: dict[str, Any] | None = None
    if strategy == "name_first":
        # For file dialogs whose path completer opens a popup as soon as a '/' leads the text (the popup then refuses all
        # further input): the file name goes in first (no completion matches a new name), then the directory is
        # typed in FRONT of it, so no intermediate text ever completes to something. Return is a separate key.
        directory, _, name = path.rpartition("/")
        call("hotkey", {"keys": ["ctrl", "a"]})
        r = call("type_text", {"text": name})
        if not r.get("isError") and directory:
            call("press_key", {"key": "Home"})
            r = call("type_text", {"text": directory + "/"})
        if not r.get("isError"):
            sleep(0.2)
            r = call("press_key", {"key": "Return"})
        typed_err = r if r.get("isError") else None
    else:
        # GTK-style choosers: Ctrl+L focuses a location entry that takes an absolute path. Qt / other toolkits ignore
        # it and keep the focused file-name field, so typing still lands in the right place.
        if params.get("use_location_shortcut", mode != "save"):
            call("hotkey", {"keys": ["ctrl", "l"]})
            sleep(0.15)
        call("hotkey", {"keys": ["ctrl", "a"]})
        # Path and Return go out as ONE typing step so that a completion popup opening mid-way cannot swallow the key.
        r = call("type_text", {"text": path + "\n"})
        typed_err = r if r.get("isError") else None
    if typed_err is not None:
        reason = engine._err_text(typed_err)
        if "primary_target_busy" in reason or "foreground_unavailable" in reason:
            reason += (" (a completion popup of the dialog probably opened and blocks further input; "
                       "on a fresh dialog retry with strategy='name_first')")
        return {"status": "action_error", "completed": False, "reason": reason, "steps": steps_done}

    confirm_deadline = clock() + max(1.0, min(30.0, float(params.get("confirm_timeout_s") or 6.0)))
    gone = False
    pressed_return = strategy == "name_first"  # Return was already sent as its own key
    return_resent = False
    t_typed = clock()
    while clock() < confirm_deadline:
        sleep(0.25)
        now_wins = windows()
        gone = dlg_id not in now_wins
        if gone:
            break
        extra = [w for w in now_wins.values() if w["window_id"] not in known_ids]
        # Still open, nothing new (no overwrite / error dialog) after a good while: the newline was probably swallowed.
        # A slow dialog may still be closing after a delivered Return, so wait long, look again, and send at most one.
        if not pressed_return and not extra and params.get("resend_return", True) and clock() - t_typed >= 2.5:
            fresh = windows()
            if dlg_id in fresh and not [w for w in fresh.values() if w["window_id"] not in known_ids]:
                call("press_key", {"key": "Return"})
                return_resent = True
            pressed_return = True
    file_ok = bool(expect) and file_sig() is not None and file_sig() != before_sig
    if expect and gone and not file_ok:
        # The app writes the file after the dialog closes: give it a moment before calling it missing.
        end = clock() + 5.0
        while clock() < end and not file_ok:
            sleep(0.25)
            file_ok = file_sig() is not None and file_sig() != before_sig
    # Overwrite / confirm sub-dialog: a second chooser-like window means the first Return did not finish the job.
    follow_up: list[dict[str, Any]] = []
    if pid is not None and not gone:
        follow_up = [w for w in windows().values() if w["window_id"] not in known_ids]
    completed = gone and (file_ok if expect else True)
    out: dict[str, Any] = {
        "status": "completed" if completed else ("unconfirmed" if not gone else "unconfirmed_file_missing"),
        "completed": completed,
        "dialog_window_id": dlg_id,
        "dialog_closed": gone,
        "path": path,
        "steps": steps_done,
    }
    if expect:
        out["file_exists"] = file_ok  # True only for a file that is new or changed since before the dialog was confirmed
    if return_resent:
        out["return_resent"] = True
    if follow_up:
        out["other_windows"] = follow_up
    if not completed:
        out["reason"] = (
            "The dialog is still open after Return (a validation, overwrite or second dialog may be showing)."
            if not gone
            else f"The dialog closed but {expect} was not created or changed."
        )
    return out
