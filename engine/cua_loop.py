"""
Omega-juiced System-1 execution loop for omarchy-agent-cua.

Combines:
  - Pluggable DecisionRouter (Hybrid <1ms bypass + TypeSafe Jev / Ollama / OpenAI-compat / Local)
  - 3-channel local perception (AT-SPI + Browser CDP + adaptive 2-pass dark-mode OCR)
  - Adaptive UI settle polling (returns immediately when AT-SPI state mutates instead of fixed sleeps)
  - AT-SPI direct set_value first (~10ms), falling back cleanly to pixel click + type_text
  - On-demand OCR self-healing when AT-SPI omits custom widgets (e.g. GTK4 CheckButton)
  - Fail-closed confidence gating + anti-loop protection + privacy-safe telemetry emission
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from typing import Any, Callable

from .config import load_config
from .load import scaled_ms
from .decision_models import (
    DecisionError,
    DecisionRouter,
    _clause_already_satisfied,
    _extract_field_and_value,
    _parse_serialized_state,
    _split_goal_clauses,
    _status_has_unnegated_error,
)
from .perception import (
    extract_markdown_widget_roles,
    extract_png_from_mcp_result,
    escape_field,
    format_candidate_line,
    ocr_png_phrases,
    ocr_png_phrases_enhanced,
    parse_ax_elements,
    parse_browser_refs,
    rank_and_cap,
    state_fingerprint,
    warm_ocr_engine,
)
from .telemetry import record_decision_event
from . import realwork

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]

COMBOBOX_ROLES = {"combobox", "combo box", "select", "listbox"}
TEXT_ONLY_ROLES = {"text", "text box", "entry", "password text", "spin button", "searchbox", "textbox"}
CHECK_ROLES = {"check box", "checkbox", "toggle button", "switch", "radio button"}
TAB_ROLES = {"page tab", "tab"}
BUTTON_ROLES = {"push button", "button", "link", "menu item"}

# Roles whose labels may carry visible error / validation text after an action.
_MESSAGE_ROLES = {"alert", "status", "status bar", "label", "static", "heading", "paragraph", "banner", "note", "message", "document"}
# Fields whose value a page does not echo back (masked), so an empty read-back proves nothing.
_MASKED_FIELD_RE = re.compile(r"\b(?:pass(?:word|code|phrase)?|secret|pin|token|otp|cvv|cvc|security\s+code)\b", re.IGNORECASE)
# Labels of typed fields that usually open autocomplete popups / re-layout while typing.
_AUTOCOMPLETE_LABEL_RE = re.compile(r"\b(search|find|filter|address|url|location|autocomplete|suggest|lookup|combo)\b", re.IGNORECASE)

# Upper bound for per-window / per-session bookkeeping kept by the engine.
_WINDOW_STATE_MAX = 128
# A window whose AX tree reads empty/degraded this many times in a row is treated as AX-less; it is
# still re-probed every _AX_REPROBE_EVERY observations so one bad read is never permanent.
_AX_EMPTY_STREAK_TO_DEGRADE = 3
_AX_REPROBE_EVERY = 4


class _BoundedMap(OrderedDict):
    """Insertion/recency bounded dict (LRU) for per-window engine state."""

    def __init__(self, max_entries: int = _WINDOW_STATE_MAX) -> None:
        super().__init__()
        self._max = max_entries

    def __setitem__(self, key: Any, value: Any) -> None:
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        while len(self) > self._max:
            self.popitem(last=False)


# Driver step phases / codes that mean the step was refused BEFORE anything was delivered to the app.
_PRE_EXEC_PHASES = frozenset({"validate", "validation", "resolve", "resolution", "find", "target", "precheck", "lookup"})
_PRE_EXEC_CODES = frozenset({"invalid_batch", "stale_element_token", "element_token_stale", "stale_snapshot", "screenshot_context_missing", "element_not_found", "blocked"})
# Driver refusals that name why NOTHING was delivered (a stale token / snapshot / geometry, a missing, hidden or
# occluded target, an unavailable route). Matched on the failing step's own code and message, never on app text.
_PRE_EXEC_STEP_MARKERS = (
    "stale", "not_found", "not found", "occluded", "unavailable", "mismatch", "outside", "target_changed",
    "not_visible", "not visible", "no current snapshot", "has not been read", "bounds_unavailable", "invalid", "blocked",
    "screenshot_context_missing", "no such",
)
_PRE_EXEC_TEXT = ("blocked", "unknown tool", "no such tool", "invalid", "stale", "not found", "no such", "does not match", "has not been read", "refresh list_windows")


def use_ocr_rescue(ocr_cands: list[dict[str, Any]], wanted: list[str]) -> bool:
    """True when at least one target the goal names has no reading in the normal OCR pass (fuzzy, alphanumeric)."""
    labels = [re.sub(r"[^a-z0-9]+", "", str(c.get("label") or "").lower()) for c in ocr_cands]
    blob = "".join(labels)
    for q in wanted:
        qa = re.sub(r"[^a-z0-9]+", "", q.lower())
        if not qa:
            continue
        if len(qa) >= 3:
            if qa not in blob:
                return True
        elif qa not in labels:  # a one- or two-glyph key must be read as a phrase of its own, not found inside another
            return True
    return False


class _PhaseTimer:
    """Compact per-phase timing accumulator for System-1 act/verify/locate calls."""

    def __init__(self) -> None:
        self.ax_ms: float = 0.0
        self.ax_calls: int = 0
        self.shot_ms: float = 0.0
        self.shot_calls: int = 0
        self.ocr_ms: float = 0.0
        self.ocr_calls: int = 0
        self.decide_ms: float = 0.0
        self.decide_calls: int = 0
        self.dispatch_ms: float = 0.0
        self.dispatch_calls: int = 0
        self.settle_ms: float = 0.0
        self.settle_polls: int = 0
        self.settle_sleep_ms: float = 0.0
        self.final_shot_ms: float = 0.0
        self.mcp_ms: float = 0.0
        self.mcp_calls: int = 0

    def wrap_exec(self, exec_tool: ToolExecutor) -> ToolExecutor:
        def _wrapped(name: str, args: dict[str, Any]) -> dict[str, Any]:
            t0 = time.perf_counter()
            try:
                return exec_tool(name, args)
            finally:
                self.mcp_ms += (time.perf_counter() - t0) * 1000.0
                self.mcp_calls += 1

        return _wrapped

    def to_dict(self) -> dict[str, Any]:
        return {
            "ax_ms": round(self.ax_ms, 1),
            "ax_calls": self.ax_calls,
            "shot_ms": round(self.shot_ms, 1),
            "shot_calls": self.shot_calls,
            "ocr_ms": round(self.ocr_ms, 1),
            "ocr_calls": self.ocr_calls,
            "decide_ms": round(self.decide_ms, 1),
            "decide_calls": self.decide_calls,
            "dispatch_ms": round(self.dispatch_ms, 1),
            "dispatch_calls": self.dispatch_calls,
            "settle_ms": round(self.settle_ms, 1),
            "settle_polls": self.settle_polls,
            "settle_sleep_ms": round(self.settle_sleep_ms, 1),
            "final_shot_ms": round(self.final_shot_ms, 1),
            "mcp_ms": round(self.mcp_ms, 1),
            "mcp_calls": self.mcp_calls,
        }


class SystemOneEngine:
    """Executes fast System-1 act / locate / verify loops using any pluggable DecisionRouter."""

    def __init__(self, router: DecisionRouter | None = None):
        self.router = router or DecisionRouter()
        # All per-window state is LRU-bounded and can be dropped with forget_window/forget_sandbox.
        self._ax_state: _BoundedMap = _BoundedMap()
        self._win_meta: _BoundedMap = _BoundedMap()
        self._last_ocr_hash: _BoundedMap = _BoundedMap()
        warm_ocr_engine()

    # -- per-window state helpers -------------------------------------------------
    def forget_window(self, sandbox: str, pid: int, window_id: int) -> None:
        key = (str(sandbox or "main"), int(pid), int(window_id))
        for m in (self._ax_state, self._win_meta, self._last_ocr_hash):
            m.pop(key, None)

    def forget_sandbox(self, sandbox: str) -> None:
        sb = str(sandbox or "main")
        for m in (self._ax_state, self._win_meta, self._last_ocr_hash):
            for k in [k for k in m if k[0] == sb]:
                m.pop(k, None)

    def _rescue_ocr(
        self,
        goal: str,
        png: bytes,
        sw: Any,
        sh: Any,
        ocr_cands: list[dict[str, Any]],
        timer: _PhaseTimer | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """
        Rescue read: a control the goal names that the normal pass could not read (small, low-contrast, light-on-colour or
        single-glyph labels on custom-drawn UIs) gets one upscaled, multi-contrast, multi-segmentation pass over the same frame.
        """
        typed_vals = {str(_extract_field_and_value(cl)[1] or "").strip().lower() for cl in _split_goal_clauses(goal)}
        wanted = [q for q in self._quoted_phrases(goal) if q.strip() and q.strip().lower() not in typed_vals]
        wanted += [t for t in self._goal_click_targets(goal) if t not in wanted]
        if not wanted or not use_ocr_rescue(ocr_cands, wanted):
            return ocr_cands, False
        t_enh = time.perf_counter()
        try:
            more = self._enhanced_ocr_cached(png, sw, sh)
        except Exception:  # a rescue pass is best effort: an unreadable frame must not fail the action
            return ocr_cands, False
        if timer is not None:
            timer.ocr_ms += (time.perf_counter() - t_enh) * 1000.0
            timer.ocr_calls += 1
        have = {oc["label"].strip().lower() for oc in ocr_cands}
        added = [
            m for m in more
            if m["label"].strip().lower() not in have
            and not any(abs(m["cx"] - oc["cx"]) < 14 and abs(m["cy"] - oc["cy"]) < 10 for oc in ocr_cands)
        ]
        return (list(ocr_cands) + added, True) if added else (ocr_cands, False)

    def _enhanced_ocr_cached(self, png: bytes, sw: Any, sh: Any) -> list[dict[str, Any]]:
        key = (hashlib.sha1(png).hexdigest(), int(sw or 0), int(sh or 0))
        cache = self.__dict__.setdefault("_enh_cache", OrderedDict())
        if key in cache:
            cache.move_to_end(key)
            return [dict(p) for p in cache[key]]
        phrases, _ms = ocr_png_phrases_enhanced(png, sw, sh, scale=2.0, thorough=False)
        cache[key] = [dict(p) for p in phrases]
        while len(cache) > 8:
            cache.popitem(last=False)
        return phrases

    def _ax_meta(self, win_key: tuple[str, int, int]) -> dict[str, Any]:
        meta = self._ax_state.get(win_key)
        if meta is None:
            meta = {"seen": False, "empty": 0, "skips": 0, "degraded": False}
            self._ax_state[win_key] = meta
        return meta

    @staticmethod
    def _err_text(res: dict[str, Any]) -> str:
        parts: list[str] = []
        for c in res.get("content") or []:
            if c.get("type") == "text" and c.get("text"):
                parts.append(str(c["text"]))
        return " | ".join(parts)[:300]

    @staticmethod
    def _base_route(params: dict[str, Any]) -> dict[str, Any]:
        route: dict[str, Any] = {}
        for k in ("sandbox", "backend", "session"):
            if params.get(k):
                route[k] = params[k]
        return route

    @staticmethod
    def _quoted_phrases(text: str) -> list[str]:
        return [
            m.group(1) or m.group(2)
            for m in re.finditer(r'"([^"]+)"|\'([^\']+)\'', text or "")
            if (m.group(1) or m.group(2))
        ]

    @staticmethod
    def _toks(text: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]{2,}", (text or "").lower().replace("_", " ").replace("-", " ")))

    _GOAL_TYPE_VERB_RE = re.compile(r"^\W*(?:(?:and|then|also|next)\s+)?(?:type|enter|write|input|fill\s+in)\b", re.IGNORECASE)

    @classmethod
    def _goal_text_inputs(cls, goal: str, existing: dict[str, str]) -> dict[str, str]:
        """
        Values the goal itself states for a named field: ``Type "X" into "Field"``. The clause pairs the value
        with the field label, which is the same affinity evidence a text_inputs key gives, so no separate
        text_inputs entry is needed. A value the caller already passed explicitly is never duplicated.
        """
        out: dict[str, str] = {}
        have_vals = {str(v) for v in existing.values()}
        for cl in _split_goal_clauses(goal):
            if not cls._GOAL_TYPE_VERB_RE.search(cl):
                continue
            fld, val = _extract_field_and_value(cl)
            if not fld or val is None or str(val) in have_vals:
                continue
            fld = re.split(r"\b(?:and|then)\b|[,;.]", fld, maxsplit=1)[0].strip()
            key = fld.lower()
            if len(key) < 2 or key in existing or key in out:
                continue
            out[key] = str(val)
        return out

    @classmethod
    def _typing_precedes_click(
        cls,
        goal: str,
        cands: list[dict[str, Any]],
        remaining: dict[str, str],
        text_map: dict[str, str],
        sel: dict[str, Any],
    ) -> tuple[int, dict[str, Any], str, str] | None:
        """The (index, candidate, key, value) to type first when the goal names a pending value BEFORE the control about to be clicked."""
        role = str(sel.get("role") or "").lower()
        if role in TEXT_ONLY_ROLES or role in COMBOBOX_ROLES or role in CHECK_ROLES or role in TAB_ROLES or role == "option":
            return None
        lbl = str(sel.get("label") or "").strip().lower()
        if not lbl:
            return None
        g = goal.lower()
        m = re.search(rf"(?<![a-z0-9]){re.escape(lbl)}(?![a-z0-9])", g)
        if not m:
            return None
        order: list[tuple[int, str, str]] = []
        for key, val in remaining.items():
            vpos = g.find(str(val).lower()) if str(val) else -1
            if 0 <= vpos < m.start():
                order.append((vpos, key, val))
        for _pos, key, val in sorted(order):
            for idx, c in enumerate(cands):
                if c is sel or str(c.get("role") or "").lower() not in (TEXT_ONLY_ROLES | COMBOBOX_ROLES):
                    continue
                if str(c.get("value") or "").strip().lower() == str(val).strip().lower():
                    continue
                k, v = cls._resolve_text_for_candidate(c, {key: val}, text_map, goal, all_cands=cands)
                if k == key and v is not None:
                    return idx, c, key, val
        return None

    _CLICK_TARGET_RE = re.compile(
        r"^\W*(?:(?:and|then|also|next)\s+)?(?:double[- ]?click|right[- ]?click|click|press|tap|hit|push|select|choose|open|check|uncheck|toggle)\s+(?:on\s+)?(?:the\s+)?(.+?)"
        r"(?:\s+(?:button|key|icon|tab|menu|item|link|checkbox|toggle|field|entry|option))?\s*$",
        re.IGNORECASE,
    )

    @classmethod
    def _goal_click_targets(cls, goal: str) -> list[str]:
        """Names the goal gives to the things it wants clicked: quoted phrases, else the words after a click verb."""
        out: list[str] = []
        for cl in _split_goal_clauses(goal):
            quotes = [q.strip() for q in cls._quoted_phrases(cl) if q.strip()]
            fld, val = _extract_field_and_value(cl)
            if fld is not None and val is not None and re.match(r"\s*(?:type|enter|fill|input|write|set|put)\b", cl, re.I):
                continue  # a value-entry clause names a field to fill, not something to click
            if quotes:
                out.extend(quotes)
                continue
            m = cls._CLICK_TARGET_RE.match(cl)
            if m and 0 < len(m.group(1).strip()) <= 40:
                out.append(m.group(1).strip())
        return out

    @classmethod
    def _ocr_click_has_affinity(cls, goal: str, cand: dict[str, Any]) -> bool:
        targets = cls._goal_click_targets(goal)
        if not targets:
            return True  # the goal names nothing concrete: leave it to the decider
        import difflib

        label = re.sub(r"[^a-z0-9]+", "", str(cand.get("label") or "").lower())
        if not label:
            return False
        for t in targets:
            ta = re.sub(r"[^a-z0-9]+", "", t.lower())
            if not ta:
                continue
            if label == ta or (len(ta) >= 3 and ta in label) or (len(label) >= 3 and label in ta):
                return True
            if cls._toks(t) & cls._toks(str(cand.get("label") or "")):
                return True
            if difflib.SequenceMatcher(None, label, ta).ratio() >= 0.72:
                return True
        return False

    @classmethod
    def _key_label_score(cls, label_low: str, key: str, value: Any, clauses: list[str]) -> float:
        """Affinity of one pending text key to one control label. Exact beats containment; extra words cost."""
        label_toks = cls._toks(label_low)
        k_low = key.lower().replace("_", " ").replace("-", " ")
        k_toks = cls._toks(k_low)
        v_low = str(value).lower()
        sc = 0.0
        if label_low and len(label_low) >= 2 and len(k_low) >= 2:
            if label_low == k_low:
                sc += 20.0
            elif k_low in label_low or label_low in k_low:
                sc += max(2.0, 8.0 - 3.0 * len(label_toks ^ k_toks))
        if label_toks and k_toks:
            sc += len(label_toks & k_toks) * 4.0
        for cl in clauses:
            cl_low = cl.lower()
            cl_toks = cls._toks(cl_low)
            has_val = bool(v_low and v_low in cl_low) or bool(k_low and k_low in cl_low)
            has_lbl = bool(re.search(rf"(?<![a-z0-9]){re.escape(label_low)}(?![a-z0-9])", cl_low))
            if not has_lbl and label_toks:
                has_lbl = label_toks <= cl_toks
            if has_val and has_lbl:
                sc += 12.0
                break
        return sc

    @classmethod
    def _resolve_text_for_candidate(
        cls,
        cand: dict[str, Any] | None,
        remaining_texts: dict[str, str],
        text_map: dict[str, str],
        goal: str,
        text_key_hint: str | None = None,
        all_cands: list[dict[str, Any]] | None = None,
    ) -> tuple[str | None, str | None]:
        """
        Match a pending text_inputs (key, value) to a target textbox or combobox, but ONLY on
        positive evidence: the control's label matches the key, or a goal clause pairs the
        value/key with this control's label, or (for a control with no accessible name at all)
        a clause names a field that no labelled control carries and this is the one nameless
        text control. There is no "only one left" shortcut and no fallback to already-used text.
        Returns (None, None) when nothing has affinity.
        """
        label_low = str((cand or {}).get("label") or "").strip().lower()
        clauses = _split_goal_clauses(goal) if goal else []

        scored: list[tuple[float, str]] = []
        for k in remaining_texts:
            if label_low:
                sc = cls._key_label_score(label_low, k, remaining_texts[k], clauses)
            elif cand is not None and cls._nameless_field_matches(
                cand, k, cls._toks(k.lower().replace("_", " ").replace("-", " ")), str(remaining_texts[k]).lower(), clauses, all_cands, multi=len(remaining_texts) > 1
            ):
                sc = 5.0
            else:
                sc = 0.0
            if sc > 0 and text_key_hint and k == text_key_hint:
                sc += 3.5
            if sc > 0:
                scored.append((sc, k))
        scored.sort(key=lambda t: -t[0])
        # A key belongs to the control it matches best: if another labelled text/select control in the window
        # answers to this key clearly better ("Password" vs "Confirm password"), it is not typed here.
        rivals = [
            c for c in (all_cands or [])
            if c is not cand
            and str(c.get("role") or "").lower() in (TEXT_ONLY_ROLES | COMBOBOX_ROLES)
            and str(c.get("label") or "").strip()
            and str(c.get("label") or "").strip().lower() != label_low
        ]
        for sc, k in scored:
            if label_low and any(
                cls._key_label_score(str(r.get("label")).strip().lower(), k, remaining_texts[k], clauses) > sc + 0.5 for r in rivals
            ):
                continue
            return k, remaining_texts[k]

        # A combobox option stated only in the goal ("Select \"X\" in \"Label\""): the clause must name this label
        # AND carry a selection/input verb so an unrelated quote in a navigation clause is never typed.
        if label_low and clauses:
            for cl in clauses:
                cl_low = cl.lower()
                if not re.search(r"\b(?:select|choose|pick|set|type|enter|fill|write|input|change)\b", cl_low):
                    continue
                if re.search(rf"(?<![a-z0-9]){re.escape(label_low)}(?![a-z0-9])", cl_low):
                    for q in cls._quoted_phrases(cl):
                        if q.strip().lower() != label_low:
                            return None, q.strip()
        return None, None

    @classmethod
    def _nameless_field_matches(
        cls,
        cand: dict[str, Any],
        key: str,
        key_toks: set[str],
        value_low: str,
        clauses: list[str],
        all_cands: list[dict[str, Any]] | None,
        *,
        multi: bool,
    ) -> bool:
        """Affinity for a text control with no accessible name: unique nameless text control + a clause naming a field nobody else carries."""
        role = str(cand.get("role") or "").lower()
        if role not in TEXT_ONLY_ROLES or not all_cands:
            return False
        nameless = [c for c in all_cands if str(c.get("role") or "").lower() in TEXT_ONLY_ROLES and not str(c.get("label") or "").strip()]
        if len(nameless) != 1 or nameless[0] is not cand:
            return False
        labels = [str(c.get("label") or "").strip().lower() for c in all_cands if str(c.get("label") or "").strip()]
        for cl in clauses:
            cl_low = cl.lower()
            if not re.search(r"\b(?:type|enter|fill|write|input|set|put)\b", cl_low):
                continue
            fld, val = _extract_field_and_value(cl)
            if not fld:
                continue
            if not (value_low and value_low in cl_low) and not (key_toks and key_toks <= cls._toks(cl_low)):
                continue
            fld_low = fld.strip().lower()
            fld_toks = cls._toks(fld_low)
            if any(lb == fld_low or (len(lb) >= 2 and (lb in fld_low or fld_low in lb)) for lb in labels):
                continue  # a labelled control already answers to that field name
            if multi and not (key_toks & fld_toks):
                continue
            return True
        return False

    @staticmethod
    def _typing_is_layout_stable(cand: dict[str, Any] | None) -> bool:
        """True when typing into this control cannot plausibly re-layout the window or pop a suggestion list."""
        if not cand or cand.get("source") != "ax" or not cand.get("element_token"):
            return False
        role = str(cand.get("role") or "").lower()
        if role not in TEXT_ONLY_ROLES or role in ("searchbox",):
            return False
        return not _AUTOCOMPLETE_LABEL_RE.search(str(cand.get("label") or ""))

    @classmethod
    def _current_substep(cls, clauses: list[str], parsed: dict[str, Any]) -> str | None:
        """
        First unfinished clause of an ordered goal. History entries are consumed in clause order, so a
        label that appears in several clauses ("Next" ... "Next") is only satisfied once per matching
        history entry instead of everywhere after its first click.
        """
        hist = [str(h) for h in (parsed.get("history") or [])]
        consumed = 0
        for cl in clauses:
            quotes = [q.strip().lower() for q in cls._quoted_phrases(cl) if len(q.strip()) >= 2]
            view = dict(parsed)
            view["history"] = hist[consumed:]
            satisfied = _clause_already_satisfied(cl, view)
            hit = -1
            for i in range(consumed, len(hist)):
                hl = hist[i].lower()
                if "ok=false" in hl:
                    continue
                if any(f'"{q}"' in hl for q in quotes):
                    hit = i
                    break
            if satisfied or (hit >= 0 and any(f'clicked "{q}"' in hist[hit].lower() for q in quotes)):
                if hit >= 0:
                    consumed = hit + 1
                continue
            return cl
        return None

    def _obs_from_window_state(
        self,
        st: dict[str, Any],
        win_key: tuple[str, int, int],
        goal: str,
        extra_text: str,
        max_cands: int,
    ) -> dict[str, Any]:
        prev_title, prev_app = self._win_meta.get(win_key, ("", ""))
        title = str(st.get("window_title") or prev_title)
        app_name = str(st.get("app_name") or prev_app)
        self._win_meta[win_key] = (title, app_name)
        cands, status_lines = parse_ax_elements(st)
        cands = rank_and_cap(cands, goal, extra_text, limit=max_cands)
        return {
            "mode": "window",
            "title": title,
            "app_name": app_name,
            "candidates": cands,
            "status_lines": status_lines,
            "fingerprint": state_fingerprint(title, cands, status_lines),
            "ocr_ms": 0,
            "screenshot_ready": False,
            "screenshot_width": st.get("screenshot_width"),
            "screenshot_height": st.get("screenshot_height"),
            "capture_id": st.get("capture_id"),
            "snapshot_id": st.get("snapshot_id"),
            "md_widget_roles": extract_markdown_widget_roles(st.get("tree_markdown")),
            "ax_incomplete": self._ax_truncated(st),
        }

    def _observe(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        goal: str,
        extra_text: str = "",
        use_ocr: str = "auto",
        *,
        timer: _PhaseTimer | None = None,
        count_as_settle: bool = False,
    ) -> dict[str, Any]:
        cfg = load_config()
        max_cands = int((cfg.get("execution") or {}).get("max_candidates") or 28)
        route = self._base_route(params)
        ocr_ms = 0
        capture_id = None
        snapshot_id = None
        sw = sh = None

        # Browser CDP mode
        if params.get("target_id") and params.get("tab_id"):
            t_ax = time.perf_counter()
            res = exec_tool(
                "get_browser_state",
                {
                    **route,
                    "target_id": params["target_id"],
                    "tab_id": params["tab_id"],
                    "snapshot_format": "semantic_v2",
                    "include_screenshot": False,
                },
            )
            if timer is not None and not count_as_settle:
                timer.ax_ms += (time.perf_counter() - t_ax) * 1000.0
                timer.ax_calls += 1
            if res.get("isError"):
                raise DecisionError(f"get_browser_state failed: {self._err_text(res)}")
            st = res.get("structuredContent") or {}
            cands, status_lines = parse_browser_refs(st)
            cands = rank_and_cap(cands, goal, extra_text, limit=max_cands)
            title = str(st.get("title") or st.get("url") or "Browser Tab")
            return {
                "mode": "browser",
                "title": title,
                "app_name": "browser",
                "candidates": cands,
                "status_lines": status_lines,
                "fingerprint": state_fingerprint(title, cands, status_lines),
                "ocr_ms": 0,
                "screenshot_ready": False,
                "screenshot_width": None,
                "screenshot_height": None,
                "capture_id": None,
                "snapshot_id": None,
            }

        pid = params.get("pid")
        window_id = params.get("window_id")
        if not pid or not window_id:
            raise DecisionError("Provide either (pid + window_id) or (target_id + tab_id).")

        win_key = (str(params.get("sandbox") or "main"), int(pid), int(window_id))
        meta = self._ax_meta(win_key)
        skip_ax = False
        if meta["degraded"] and use_ocr != "never":
            # Never a permanent downgrade: skip AX for a few observations, then re-probe it.
            meta["skips"] += 1
            if meta["skips"] % _AX_REPROBE_EVERY != 0:
                skip_ax = True
        title, app_name = self._win_meta.get(win_key, ("", ""))
        degraded = skip_ax
        ax_incomplete = False
        cands: list[dict[str, Any]] = []
        status_lines: list[str] = []
        md_widget_roles: dict[str, str] = {}

        if not skip_ax:
            first_read = not meta["seen"]
            t_ax = time.perf_counter()
            ax_args: dict[str, Any] = {
                **route,
                "pid": int(pid),
                "window_id": int(window_id),
                "tree_format": "both",
                "include_screenshot": False,
                "max_elements": 250,
            }
            if not first_read:
                # An explicit timeout_ms switches off the driver's cold-start budget, so only
                # already-seen windows get the short budget; the first read keeps the default.
                ax_args["timeout_ms"] = 120  # a truncated read is retried below with a bigger budget, which is what adapts to load
            res = exec_tool("get_window_state", ax_args)
            if timer is not None and not count_as_settle:
                timer.ax_ms += (time.perf_counter() - t_ax) * 1000.0
                timer.ax_calls += 1
            if res.get("isError"):
                raise DecisionError(f"get_window_state failed: {self._err_text(res)}")
            st = res.get("structuredContent") or {}
            meta["seen"] = True
            if self._ax_truncated(st) and not first_read:
                # Short budget truncated: retry once with a larger budget.
                t_ax2 = time.perf_counter()
                res2 = exec_tool("get_window_state", {**ax_args, "timeout_ms": 1500})
                if timer is not None and not count_as_settle:
                    timer.ax_ms += (time.perf_counter() - t_ax2) * 1000.0
                    timer.ax_calls += 1
                if not res2.get("isError"):
                    st = res2.get("structuredContent") or st
            ax_incomplete = self._ax_truncated(st)
            title = str(st.get("window_title") or title)
            app_name = str(st.get("app_name") or app_name)
            snapshot_id = st.get("snapshot_id")
            self._win_meta[win_key] = (title, app_name)
            degraded = bool(st.get("degraded"))
            cands, status_lines = parse_ax_elements(st)
            md_widget_roles = extract_markdown_widget_roles(st.get("tree_markdown"))
            if not count_as_settle:
                if degraded or (len(cands) == 0 and not ax_incomplete):
                    meta["empty"] += 1
                    if meta["empty"] >= _AX_EMPTY_STREAK_TO_DEGRADE:
                        meta["degraded"] = True
                elif len(cands) > 0:
                    meta["empty"] = 0
                    meta["degraded"] = False
                    meta["skips"] = 0

        last_png = b""
        need_ocr = skip_ax or use_ocr == "always" or (use_ocr == "auto" and (degraded or ax_incomplete or len(cands) < 2))
        screenshot_ready = False
        if need_ocr:
            t_shot = time.perf_counter()
            shot_res = exec_tool(
                "get_window_state",
                {
                    **route,
                    "pid": int(pid),
                    "window_id": int(window_id),
                    "include_accessibility_tree": False,
                    "include_screenshot": True,
                },
            )
            if timer is not None:
                timer.shot_ms += (time.perf_counter() - t_shot) * 1000.0
                timer.shot_calls += 1
            if not shot_res.get("isError"):
                shot_st = shot_res.get("structuredContent") or {}
                sw = shot_st.get("screenshot_width")
                sh = shot_st.get("screenshot_height")
                capture_id = shot_st.get("capture_id")
                png = extract_png_from_mcp_result(shot_res)
                if png:
                    screenshot_ready = True
                    last_png = png
                    self._last_ocr_hash[win_key] = hashlib.sha1(png).hexdigest()
                    t_ocr = time.perf_counter()
                    ocr_cands, ocr_ms = ocr_png_phrases(png, sw, sh, cache_key=win_key)
                    if timer is not None:
                        timer.ocr_ms += (time.perf_counter() - t_ocr) * 1000.0
                        timer.ocr_calls += 1
                    # Offscreen Wayland first-frame wake: if a freshly launched hidden-workspace
                    # canvas hadn't painted before capture #1, grab 1 settled frame ~35ms later.
                    if len(ocr_cands) <= 1:
                        time.sleep(0.035)
                        if timer is not None:
                            timer.settle_sleep_ms += 35.0
                        t_shot2 = time.perf_counter()
                        shot_res2 = exec_tool(
                            "get_window_state",
                            {
                                **route,
                                "pid": int(pid),
                                "window_id": int(window_id),
                                "include_accessibility_tree": False,
                                "include_screenshot": True,
                            },
                        )
                        if timer is not None:
                            timer.shot_ms += (time.perf_counter() - t_shot2) * 1000.0
                            timer.shot_calls += 1
                        if not shot_res2.get("isError"):
                            shot_st2 = shot_res2.get("structuredContent") or {}
                            sw = shot_st2.get("screenshot_width") or sw
                            sh = shot_st2.get("screenshot_height") or sh
                            png2 = extract_png_from_mcp_result(shot_res2)
                            if png2:
                                last_png = png2
                                self._last_ocr_hash[win_key] = hashlib.sha1(png2).hexdigest()
                                t_ocr2 = time.perf_counter()
                                ocr_cands, ms2 = ocr_png_phrases(png2, sw, sh, cache_key=win_key)
                                if timer is not None:
                                    timer.ocr_ms += (time.perf_counter() - t_ocr2) * 1000.0
                                    timer.ocr_calls += 1
                                ocr_ms += ms2
                    ocr_cands, _rescued = self._rescue_ocr(goal, last_png, sw, sh, ocr_cands, timer)
                    seen_labels = {c["label"].strip().lower() for c in cands if c.get("label")}
                    for oc in ocr_cands:
                        if oc["label"] not in status_lines and len(status_lines) < 30:
                            status_lines.append(oc["label"])
                        oc_low = oc["label"].strip().lower()
                        if oc_low in seen_labels:
                            continue
                        if oc_low in md_widget_roles:
                            oc = dict(oc)
                            oc["role"] = md_widget_roles[oc_low]
                        cands.append(oc)

        cands = rank_and_cap(cands, goal, extra_text, limit=max_cands)
        return {
            "mode": "window",
            "title": title,
            "app_name": app_name,
            "candidates": cands,
            "status_lines": status_lines,
            "fingerprint": state_fingerprint(title, cands, status_lines),
            "ocr_ms": ocr_ms,
            "screenshot_ready": screenshot_ready,
            "screenshot_width": sw,
            "screenshot_height": sh,
            "capture_id": capture_id,
            "snapshot_id": snapshot_id,
            "md_widget_roles": md_widget_roles,
            "ax_incomplete": ax_incomplete,
        }

    @staticmethod
    def _ax_truncated(st: dict[str, Any]) -> bool:
        return bool(st.get("truncated")) and st.get("elements_complete") is not True

    def _enrich_obs_with_ocr(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        goal: str,
        extra_text: str = "",
        *,
        timer: _PhaseTimer | None = None,
        wake_frame: bool = True,
    ) -> int:
        """
        Enrich an existing window observation with fast in-process OCR AND refreshed
        post-layout AT-SPI elements in a single combined get_window_state call.
        """
        if obs.get("mode") != "window":
            return 0
        route = self._base_route(params)
        pid = int(params["pid"])
        window_id = int(params["window_id"])
        win_key = (str(params.get("sandbox") or "main"), pid, window_id)

        if wake_frame:
            # Fast thumbnail wake (~50ms) to tick offscreen Wayland wl_surface.frame before full capture!
            t_s1 = time.perf_counter()
            exec_tool(
                "get_window_state",
                {
                    **route,
                    "pid": pid,
                    "window_id": window_id,
                    "include_accessibility_tree": False,
                    "include_screenshot": True,
                    "max_image_dimension": 200,
                },
            )
            if timer is not None:
                timer.shot_ms += (time.perf_counter() - t_s1) * 1000.0
                timer.shot_calls += 1
            time.sleep(0.035)
            if timer is not None:
                timer.settle_sleep_ms += 35.0

        # Single combined capture: gets freshly painted screenshot + post-layout AT-SPI tokens
        use_ax = not self._ax_meta(win_key)["degraded"]
        t_s2 = time.perf_counter()
        shot_args: dict[str, Any] = {
            **route,
            "pid": pid,
            "window_id": window_id,
            "include_screenshot": True,
        }
        if use_ax:
            shot_args["tree_format"] = "both"
            shot_args["max_elements"] = 250
            shot_args["timeout_ms"] = 250
        else:
            shot_args["include_accessibility_tree"] = False
        shot_res = exec_tool("get_window_state", shot_args)
        if timer is not None:
            timer.shot_ms += (time.perf_counter() - t_s2) * 1000.0
            timer.shot_calls += 1
        if shot_res.get("isError"):
            return 0
        shot_st = shot_res.get("structuredContent") or {}
        if use_ax and self._ax_truncated(shot_st):
            # Truncated tree: retry once with a bigger budget, otherwise flag the read as incomplete.
            shot_args["timeout_ms"] = 1500
            t_s2b = time.perf_counter()
            shot_res_b = exec_tool("get_window_state", shot_args)
            if timer is not None:
                timer.shot_ms += (time.perf_counter() - t_s2b) * 1000.0
                timer.shot_calls += 1
            if not shot_res_b.get("isError"):
                shot_res = shot_res_b
                shot_st = shot_res.get("structuredContent") or shot_st
            shot_args["timeout_ms"] = 250
        obs["ax_incomplete"] = bool(use_ax and self._ax_truncated(shot_st))
        sw = shot_st.get("screenshot_width")
        sh = shot_st.get("screenshot_height")
        png = extract_png_from_mcp_result(shot_res)
        if not png:
            return 0

        self._last_ocr_hash[win_key] = hashlib.sha1(png).hexdigest()
        obs["screenshot_ready"] = True
        obs["screenshot_width"] = sw
        obs["screenshot_height"] = sh
        obs["capture_id"] = shot_st.get("capture_id")
        if shot_st.get("snapshot_id"):
            obs["snapshot_id"] = shot_st.get("snapshot_id")

        t_ocr = time.perf_counter()
        ocr_cands, ocr_ms = ocr_png_phrases(png, sw, sh, cache_key=win_key)
        if timer is not None:
            timer.ocr_ms += (time.perf_counter() - t_ocr) * 1000.0
            timer.ocr_calls += 1

        md_widget_roles = extract_markdown_widget_roles(shot_st.get("tree_markdown")) or dict(obs.get("md_widget_roles") or {})

        # Offscreen Wayland stale-frame guard: if tree_markdown lists a non-actionable widget (say a checkbox)
        # that is NOT yet visible in the captured OCR frame, the compositor may not have committed the newly
        # painted view yet. Poll for a changed frame (short steps, hard cap) instead of one fixed sleep; stop
        # as soon as the frame is stable, because then the widget is simply not OCR-readable.
        if wake_frame and md_widget_roles:
            prev_hash = hashlib.sha1(png).hexdigest()
            for _attempt in range(3):
                ocr_blob = " ".join(oc["label"].lower() for oc in ocr_cands)
                if not any(lbl not in ocr_blob for lbl in md_widget_roles.keys()):
                    break
                time.sleep(0.02)
                if timer is not None:
                    timer.settle_sleep_ms += 20.0
                t_s3 = time.perf_counter()
                shot_res3 = exec_tool("get_window_state", shot_args)
                if timer is not None:
                    timer.shot_ms += (time.perf_counter() - t_s3) * 1000.0
                    timer.shot_calls += 1
                if shot_res3.get("isError"):
                    break
                shot_st3 = shot_res3.get("structuredContent") or {}
                png3 = extract_png_from_mcp_result(shot_res3)
                if not png3:
                    break
                h3 = hashlib.sha1(png3).hexdigest()
                png = png3
                frame_changed = h3 != prev_hash
                prev_hash = h3
                shot_st = shot_st3
                sw = shot_st3.get("screenshot_width") or sw
                sh = shot_st3.get("screenshot_height") or sh
                obs["screenshot_width"] = sw
                obs["screenshot_height"] = sh
                obs["capture_id"] = shot_st3.get("capture_id") or obs["capture_id"]
                if shot_st3.get("snapshot_id"):
                    obs["snapshot_id"] = shot_st3.get("snapshot_id")
                self._last_ocr_hash[win_key] = h3
                t_ocr3 = time.perf_counter()
                ocr_cands, ms3 = ocr_png_phrases(png3, sw, sh, cache_key=win_key)
                if timer is not None:
                    timer.ocr_ms += (time.perf_counter() - t_ocr3) * 1000.0
                    timer.ocr_calls += 1
                ocr_ms += ms3
                if not frame_changed:
                    break

        # Rescue read: a control the goal names that the normal pass could not read (small, low-contrast or
        # light-on-colour text on custom-drawn UIs) gets one upscaled, multi-contrast pass over the same frame.
        ocr_cands, rescued = self._rescue_ocr(goal, png, sw, sh, ocr_cands, timer)
        if rescued:
            obs["enhanced_ocr"] = True
        obs["ocr_ms"] = int(obs.get("ocr_ms") or 0) + ocr_ms
        obs["md_widget_roles"] = md_widget_roles

        if use_ax and (shot_st.get("elements") or shot_st.get("tree_markdown")):
            ax_cands, ax_status = parse_ax_elements(shot_st)
            cands = list(ax_cands)
            status_lines = list(ax_status)
        else:
            cands = [c for c in obs["candidates"] if c.get("source") != "ocr"]
            status_lines = list(obs["status_lines"])

        seen_labels = {c["label"].strip().lower() for c in cands if c.get("label")}
        for oc in ocr_cands:
            if oc["label"] not in status_lines and len(status_lines) < 30:
                status_lines.append(oc["label"])
            oc_low = oc["label"].strip().lower()
            if oc_low in seen_labels:
                continue
            if oc_low in md_widget_roles:
                oc = dict(oc)
                oc["role"] = md_widget_roles[oc_low]
            cands.append(oc)
        max_cands = int((load_config().get("execution") or {}).get("max_candidates") or 28)
        obs["candidates"] = rank_and_cap(cands, goal, extra_text, limit=max_cands)
        obs["status_lines"] = status_lines
        obs["fingerprint"] = state_fingerprint(obs["title"], obs["candidates"], status_lines)
        return ocr_ms

    def _ensure_screenshot_context(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        *,
        timer: _PhaseTimer | None = None,
    ) -> None:
        if obs.get("screenshot_ready"):
            return
        route = self._base_route(params)
        t_shot = time.perf_counter()
        shot_res = exec_tool(
            "get_window_state",
            {
                **route,
                "pid": int(params["pid"]),
                "window_id": int(params["window_id"]),
                "include_accessibility_tree": False,
                "include_screenshot": True,
            },
        )
        if timer is not None:
            timer.shot_ms += (time.perf_counter() - t_shot) * 1000.0
            timer.shot_calls += 1
        if not shot_res.get("isError"):
            st = shot_res.get("structuredContent") or {}
            obs["screenshot_ready"] = True
            obs["screenshot_width"] = st.get("screenshot_width")
            obs["screenshot_height"] = st.get("screenshot_height")
            obs["capture_id"] = st.get("capture_id")

    def _take_final_screenshot(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        *,
        timer: _PhaseTimer | None = None,
    ) -> dict[str, Any] | None:
        t0 = time.perf_counter()
        route = self._base_route(params)
        if params.get("target_id") and params.get("tab_id"):
            res = exec_tool(
                "get_browser_state",
                {**route, "target_id": params["target_id"], "tab_id": params["tab_id"], "include_screenshot": True},
            )
        elif params.get("pid") and params.get("window_id"):
            # Flush offscreen Wayland frame clock (capture #1 wakes wl_surface.frame, #2 grabs painted buffer)
            shot_args = {
                **route,
                "pid": int(params["pid"]),
                "window_id": int(params["window_id"]),
                "include_accessibility_tree": False,
                "include_screenshot": True,
            }
            exec_tool("get_window_state", shot_args)
            time.sleep(0.035)
            res = exec_tool("get_window_state", shot_args)
        else:
            return None
        if timer is not None:
            timer.final_shot_ms += (time.perf_counter() - t0) * 1000.0
        for c in res.get("content") or []:
            if c.get("type") == "image" and c.get("data"):
                return c
        return None

    def _adaptive_wait_for_change(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        prev_fp: str,
        goal: str,
        extra_text: str,
        max_ms: int,
        poll_ms: int,
        *,
        route_used: str = "",
        cand_source: str = "",
        timer: _PhaseTimer | None = None,
    ) -> dict[str, Any] | None:
        """
        Micro-latency adaptive settle:
          - ax_set_value & browser CDP mutations are synchronous -> 0ms wait!
          - OCR/degraded-AX windows skip AT-SPI polling -> brief 25ms paint settle.
          - Healthy AT-SPI windows poll every 15-20ms up to max_ms and return the fresh obs
            so the next loop iteration reuses it with ZERO redundant MCP roundtrip!
        """
        t_settle = time.perf_counter()
        if route_used in ("ax_set_value", "browser_type", "browser_select", "browser_select_option"):
            return None
        if route_used in ("browser_trusted", "browser_dom_event"):
            # A browser click can navigate or fetch asynchronously: poll the page state until its
            # fingerprint changes or a short deadline passes, then hand that observation to the loop.
            if max_ms <= 0 or not (params.get("target_id") and params.get("tab_id")):
                return None
            deadline_b = time.perf_counter() + min(max_ms, 300) / 1000.0
            probe_b: dict[str, Any] | None = None
            try:
                while True:
                    if timer is not None:
                        timer.settle_polls += 1
                    probe_b = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr="never", timer=timer, count_as_settle=True)
                    if probe_b["fingerprint"] != prev_fp or time.perf_counter() >= deadline_b:
                        return probe_b
                    t_sl = time.perf_counter()
                    time.sleep(0.02)
                    if timer is not None:
                        timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
            except Exception:
                return probe_b
            finally:
                if timer is not None:
                    timer.settle_ms += (time.perf_counter() - t_settle) * 1000.0
        if max_ms <= 0:
            return None
        if not (params.get("pid") and params.get("window_id")):
            return None

        win_key = (str(params.get("sandbox") or "main"), int(params["pid"]), int(params["window_id"]))
        if self._ax_meta(win_key)["degraded"] or cand_source == "ocr":
            time.sleep(0.025)
            if timer is not None:
                dt = (time.perf_counter() - t_settle) * 1000.0
                timer.settle_ms += dt
                timer.settle_sleep_ms += dt
            return None

        deadline = time.perf_counter() + (max_ms / 1000.0)
        step_sleep = max(0.012, min(poll_ms / 1000.0, 0.025))
        t_sl = time.perf_counter()
        time.sleep(step_sleep)
        if timer is not None:
            timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
        last_probe = None
        try:
            while time.perf_counter() < deadline:
                try:
                    if timer is not None:
                        timer.settle_polls += 1
                    probe = self._observe(
                        exec_tool,
                        params,
                        goal=goal,
                        extra_text=extra_text,
                        use_ocr="never",
                        timer=timer,
                        count_as_settle=True,
                    )
                    last_probe = probe
                    if probe["fingerprint"] != prev_fp:
                        return probe
                except Exception:
                    return None
                t_sl = time.perf_counter()
                time.sleep(step_sleep)
                if timer is not None:
                    timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
            return last_probe
        finally:
            if timer is not None:
                timer.settle_ms += (time.perf_counter() - t_settle) * 1000.0

    def _resolve_candidate_px(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        cand: dict[str, Any],
        *,
        timer: _PhaseTimer | None = None,
    ) -> tuple[int, int] | None:
        if cand.get("source") == "ocr" and cand.get("cx") is not None and cand.get("cy") is not None:
            return int(cand["cx"]), int(cand["cy"])
        if cand.get("lx") is not None and cand.get("ly") is not None:
            self._ensure_screenshot_context(exec_tool, params, obs, timer=timer)
            sw = obs.get("screenshot_width")
            ww = cand.get("win_w") or 0
            scale = (float(sw) / float(ww)) if (sw and ww > 0) else 1.0
            return int(round(cand["lx"] * scale)), int(round(cand["ly"] * scale))
        if cand.get("cx") is not None and cand.get("cy") is not None:
            self._ensure_screenshot_context(exec_tool, params, obs, timer=timer)
            return int(cand["cx"]), int(cand["cy"])
        return None

    def _run_steps_delivery(self, params: dict[str, Any]) -> str:
        return "foreground" if params.get("sandbox") else "background"

    @classmethod
    def _rs_outcome(cls, res: dict[str, Any], expected_count: int | None = None) -> dict[str, Any]:
        """
        Read what a run_steps call actually did, from the driver's per-step report.

        Keys: `ok` (every step reported ok), `steps` (per-step ok flags in order),
        `structured` (a per-step report was present), `rejected_before_run` (nothing ran, safe to
        retry another route), `first_step_failed` (step 0 failed before taking effect, i.e. nothing
        was applied), `failed_index`, `message`.
        """
        sc = res.get("structuredContent") if isinstance(res.get("structuredContent"), dict) else {}
        raw_steps = sc.get("steps") if isinstance(sc.get("steps"), list) else None
        flags = [bool(st.get("ok")) for st in raw_steps if isinstance(st, dict)] if raw_steps is not None else []
        structured = raw_steps is not None
        err = bool(res.get("isError")) or sc.get("ok") is False
        text = cls._err_text(res)
        failed_index = sc.get("failed_step") if isinstance(sc.get("failed_step"), int) else None
        if failed_index is None and flags and False in flags:
            failed_index = flags.index(False)
        missing_steps = structured and expected_count is not None and len(flags) < expected_count
        if failed_index is None and missing_steps:
            failed_index = len(flags)
        low = text.lower()
        executed = sc.get("executed") if isinstance(sc.get("executed"), int) else None
        rejected = err and (
            sc.get("code") == "invalid_batch"
            or (structured and executed == 0)
            or low.startswith("run_steps rejected before running anything")
            or low.startswith("blocked ")
            or "unknown tool" in low
            or "no such tool" in low
        ) or (err and not structured and ('"error": "blocked' in low or "blocked `" in low))
        step_msgs = [str(st.get("message") or "") for st in (raw_steps or []) if isinstance(st, dict) and not st.get("ok")]
        first = raw_steps[0] if (raw_steps and isinstance(raw_steps[0], dict)) else {}
        first_phase = str(first.get("phase") or "").lower()
        first_code = str(first.get("code") or "").lower()
        # Step 0 counts as "nothing applied" only when the driver says so explicitly: an explicit pre-execution
        # phase or code, or executed==0. A bare failure of step 0 may have happened AFTER the action took effect.
        explicit_unapplied = bool(
            err
            and structured
            and failed_index == 0
            and (
                executed == 0
                or first_phase in _PRE_EXEC_PHASES
                or first_code in _PRE_EXEC_CODES
                or any(m in first_code for m in _PRE_EXEC_STEP_MARKERS)
                or any(m in str(first.get("message") or "").lower() for m in _PRE_EXEC_STEP_MARKERS)
            )
        )
        # A reply with no per-step report confirms nothing: never count it as ok (unless there was nothing to run).
        no_report = (not structured) and not err and expected_count != 0
        ok = (not err) and not no_report and (all(flags) and not missing_steps if structured else True)
        fallback_msg = text or ("run_steps returned incomplete per-step report" if missing_steps else "")
        if no_report and not fallback_msg:
            fallback_msg = "run_steps returned no per-step report; outcome unconfirmed"
        return {
            "ok": ok,
            "steps": flags,
            "structured": structured,
            "rejected_before_run": bool(rejected),
            "first_step_failed": explicit_unapplied,
            "failed_index": failed_index,
            "message": (step_msgs[0] if step_msgs else fallback_msg)[:300],
        }

    def _nothing_applied(self, oc: dict[str, Any]) -> bool:
        """True when it is provably safe to try another route for the same action."""
        return bool(oc["rejected_before_run"] or oc["first_step_failed"])

    def _direct_rejected(self, res: dict[str, Any]) -> bool:
        """
        True only when a failed direct tool call is a recognised PRE-execution rejection (blocked, unknown
        tool, invalid/stale token or arguments). Any other isError may have been raised after the action was
        delivered, so the caller must not try another route for the same action.
        """
        if not res.get("isError"):
            return False
        sc = res.get("structuredContent") if isinstance(res.get("structuredContent"), dict) else {}
        if str(sc.get("code") or "").lower() in _PRE_EXEC_CODES:
            return True
        low = self._err_text(res).lower()
        return any(m in low for m in _PRE_EXEC_TEXT)

    def _select_native_combobox(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        cand: dict[str, Any],
        option_text: str,
        *,
        timer: _PhaseTimer | None = None,
    ) -> dict[str, Any]:
        """Select an option in a native AT-SPI combobox: set_value -> popup menu click -> type+Return."""
        route = self._base_route(params)
        pid = int(params["pid"])
        wid = int(params["window_id"])

        # 1. Try direct AT-SPI set_value first (works on editable comboboxes)
        if cand.get("element_token") and cand.get("source") == "ax":
            sv = exec_tool("set_value", {**route, "pid": pid, "element_token": cand["element_token"], "value": option_text})
            if not sv.get("isError"):
                return {"ok": True, "route": "ax_combobox_set_value", "detail": self._err_text(sv)}

        # 2. Click combobox to open popup menu
        click_res = None
        if cand.get("element_token") and cand.get("source") == "ax":
            click_res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "element_token": cand["element_token"]})
        if click_res is None or click_res.get("isError"):
            pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
            if pt is not None:
                click_res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
        if click_res is None or click_res.get("isError"):
            return {"ok": False, "route": "ax_combobox_open", "detail": self._err_text(click_res or {})}

        # 3. Inspect popup window (either named in click result or via omitted window_id)
        click_st = click_res.get("structuredContent") or {}
        popup_info = click_st.get("popup") if isinstance(click_st.get("popup"), dict) else {}
        popup_wid = popup_info.get("window_id")
        popup_args: dict[str, Any] = {
            **route,
            "pid": pid,
            "tree_format": "elements",
            "include_screenshot": False,
            "max_elements": 120,
            "timeout_ms": 250,
        }
        if popup_wid is not None:
            popup_args["window_id"] = int(popup_wid)
        time.sleep(0.025)
        pop_res = exec_tool("get_window_state", popup_args)
        if not pop_res.get("isError"):
            pop_st = pop_res.get("structuredContent") or {}
            pop_cands, _ = parse_ax_elements(pop_st)
            target_low = option_text.strip().lower()
            exact = [c for c in pop_cands if c.get("element_token") and c.get("label", "").strip().lower() == target_low]
            partial = [c for c in pop_cands if c.get("element_token") and target_low in c.get("label", "").strip().lower()]
            pick = (exact or partial or [None])[0]
            if pick is not None:
                c_args: dict[str, Any] = {**route, "pid": pid, "element_token": pick["element_token"]}
                if popup_wid is not None:
                    c_args["window_id"] = int(popup_wid)
                sel = exec_tool("click", c_args)
                if not sel.get("isError"):
                    return {"ok": True, "route": "ax_combobox_popup", "detail": self._err_text(sel)}

        # 4. Fallback: type option prefix + Return to select in focused combobox
        rs = exec_tool(
            "run_steps",
            {
                **route,
                "pid": pid,
                "window_id": wid,
                "delivery_mode": self._run_steps_delivery(params),
                "steps": [
                    {"tool": "type_text", "args": {"text": option_text}},
                    {"tool": "press_key", "args": {"key": "Return"}},
                ],
            },
        )
        oc = self._rs_outcome(rs, expected_count=2)
        return {"ok": oc["ok"], "route": "ax_combobox_type", "detail": oc["message"] if not oc["ok"] else self._err_text(rs)}

    def _execute_action(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        action_kind: str,
        cand: dict[str, Any] | None,
        text_to_type: str | None = None,
        *,
        timer: _PhaseTimer | None = None,
        observe_after_tab: bool = True,
    ) -> dict[str, Any]:
        t_disp = time.perf_counter()
        shot_before = timer.shot_ms if timer is not None else 0.0
        try:
            return self._execute_action_inner(
                exec_tool,
                params,
                obs,
                action_kind,
                cand,
                text_to_type=text_to_type,
                timer=timer,
                observe_after_tab=observe_after_tab,
            )
        finally:
            if timer is not None:
                shot_delta = timer.shot_ms - shot_before
                timer.dispatch_ms += max(0.0, (time.perf_counter() - t_disp) * 1000.0 - shot_delta)
                timer.dispatch_calls += 1

    def _execute_action_inner(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        action_kind: str,
        cand: dict[str, Any] | None,
        text_to_type: str | None = None,
        *,
        timer: _PhaseTimer | None = None,
        observe_after_tab: bool = True,
    ) -> dict[str, Any]:
        route = self._base_route(params)
        mode = obs["mode"]

        if action_kind in ("press_return", "press_enter"):
            if mode == "browser":
                res = exec_tool("press_key", {**route, "key": "Return"})
            else:
                res = exec_tool(
                    "press_key",
                    {**route, "pid": int(params["pid"]), "window_id": int(params["window_id"]), "key": "Return"},
                )
            return {"ok": not res.get("isError"), "route": "press_return", "detail": self._err_text(res)}

        if action_kind == "press_escape":
            if mode == "browser":
                res = exec_tool("press_key", {**route, "key": "Escape"})
            else:
                res = exec_tool(
                    "press_key",
                    {**route, "pid": int(params["pid"]), "window_id": int(params["window_id"]), "key": "Escape"},
                )
            return {"ok": not res.get("isError"), "route": "press_escape", "detail": self._err_text(res)}

        if action_kind in ("scroll_down", "scroll_up"):
            direction = "down" if action_kind == "scroll_down" else "up"
            if mode == "browser":
                res = exec_tool("scroll", {**route, "direction": direction, "amount": 4})
            else:
                self._ensure_screenshot_context(exec_tool, params, obs, timer=timer)
                sw = obs.get("screenshot_width") or 800
                sh = obs.get("screenshot_height") or 600
                res = exec_tool(
                    "scroll",
                    {
                        **route,
                        "pid": int(params["pid"]),
                        "window_id": int(params["window_id"]),
                        "x": (cand.get("cx") if cand and cand.get("cx") else sw // 2),
                        "y": (cand.get("cy") if cand and cand.get("cy") else sh // 2),
                        "direction": direction,
                        "amount": 4,
                    },
                )
            return {"ok": not res.get("isError"), "route": action_kind, "detail": self._err_text(res)}

        if not cand:
            return {"ok": False, "error": f"No candidate selected for {action_kind}"}

        role_low = str(cand.get("role") or "").lower()

        # Browser CDP actions — dispatch on candidate role/tag first (combobox/select/option), NOT just action_kind!
        if mode == "browser":
            ref = cand["ref"]
            if role_low in COMBOBOX_ROLES and text_to_type is not None:
                sel = exec_tool(
                    "browser_select",
                    {
                        **route,
                        "target_id": params["target_id"],
                        "tab_id": params["tab_id"],
                        "ref": ref,
                        "label": text_to_type,
                    },
                )
                if sel.get("isError"):
                    sel = exec_tool(
                        "browser_select",
                        {
                            **route,
                            "target_id": params["target_id"],
                            "tab_id": params["tab_id"],
                            "ref": ref,
                            "value": text_to_type,
                        },
                    )
                if not sel.get("isError"):
                    return {"ok": True, "route": "browser_select", "detail": self._err_text(sel)}
                # Fall through to browser_type only if action_kind was type_into_candidate
                if action_kind != "type_into_candidate":
                    return {"ok": False, "route": "browser_select", "detail": self._err_text(sel)}

            if role_low == "option" and cand.get("label"):
                select_ref = cand.get("parent_select_ref")
                if not select_ref:
                    for c2 in obs.get("candidates") or []:
                        if str(c2.get("role") or "").lower() in COMBOBOX_ROLES and c2.get("ref"):
                            select_ref = c2["ref"]
                            break
                if select_ref:
                    opt_label = str(cand["label"]).strip()
                    sel = exec_tool(
                        "browser_select",
                        {
                            **route,
                            "target_id": params["target_id"],
                            "tab_id": params["tab_id"],
                            "ref": select_ref,
                            "label": opt_label,
                        },
                    )
                    if sel.get("isError"):
                        sel = exec_tool(
                            "browser_select",
                            {
                                **route,
                                "target_id": params["target_id"],
                                "tab_id": params["tab_id"],
                                "ref": select_ref,
                                "value": opt_label,
                            },
                        )
                    if not sel.get("isError"):
                        return {"ok": True, "route": "browser_select_option", "detail": self._err_text(sel)}

            if action_kind == "click_candidate":
                # In isolated Tier-2 sandboxes, trusted input avoids dom_event's ~430ms readback stall
                # while remaining 100% isolated from the user's host desktop.
                if params.get("sandbox"):
                    click_args: dict[str, Any] = {
                        **route,
                        "target_id": params["target_id"],
                        "tab_id": params["tab_id"],
                        "ref": ref,
                        "input_route": "trusted",
                        "delivery_mode": "foreground",
                    }
                    res = exec_tool("browser_click", click_args)
                    if not res.get("isError"):
                        return {"ok": True, "route": "browser_trusted", "detail": self._err_text(res)}
                res = exec_tool(
                    "browser_click",
                    {
                        **route,
                        "target_id": params["target_id"],
                        "tab_id": params["tab_id"],
                        "ref": ref,
                        "input_route": "dom_event",
                    },
                )
                return {"ok": not res.get("isError"), "route": "browser_dom_event", "detail": self._err_text(res)}

            if action_kind == "type_into_candidate":
                if text_to_type is None:
                    return {"ok": False, "error": "No text_inputs value available to type."}
                res = exec_tool(
                    "browser_type",
                    {
                        **route,
                        "target_id": params["target_id"],
                        "tab_id": params["tab_id"],
                        "ref": ref,
                        "text": text_to_type,
                        "replace": bool(cand.get("value")),
                    },
                )
                return {"ok": not res.get("isError"), "route": "browser_type", "detail": self._err_text(res)}

        pid = int(params["pid"])
        wid = int(params["window_id"])
        delivery = self._run_steps_delivery(params)

        # Native AT-SPI combobox selection — dispatch on role regardless of click vs type!
        if role_low in COMBOBOX_ROLES and text_to_type is not None:
            return self._select_native_combobox(exec_tool, params, obs, cand, text_to_type, timer=timer)

        def do_click_cand(prefer_pixel: bool = False) -> dict[str, Any]:
            if prefer_pixel or cand.get("source") == "ocr":
                pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
                if pt is not None:
                    self._hover_before_click(exec_tool, params, cand, pt)
                    # Use run_steps without observe to avoid cua-driver's 450-700ms post-action AT-SPI walk!
                    res = exec_tool(
                        "run_steps",
                        {
                            **route,
                            "pid": pid,
                            "window_id": wid,
                            "delivery_mode": delivery,
                            "steps": [{"tool": "click", "args": {"x": pt[0], "y": pt[1]}}],
                        },
                    )
                    oc = self._rs_outcome(res, expected_count=1)
                    if oc["ok"]:
                        return {"ok": True, "route": "run_steps_pixel_click", "detail": self._err_text(res)}
                    if not self._nothing_applied(oc):
                        return {"ok": False, "route": "run_steps_pixel_click", "error": oc["message"], "uncertain": not oc["structured"]}
                    res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
                    if not res.get("isError"):
                        return {"ok": True, "route": "pixel_click", "detail": self._err_text(res)}
                    if not self._direct_rejected(res):
                        # The click may have been delivered: never click the same spot again by another route.
                        return {"ok": False, "route": "pixel_click", "error": self._err_text(res), "uncertain": True}
            if cand.get("element_token") and cand.get("source") == "ax":
                # AT-SPI tabs: run_steps + observe returns post-switch tree in one ~40ms round-trip!
                if role_low in TAB_ROLES and observe_after_tab:
                    rs = exec_tool(
                        "run_steps",
                        {
                            **route,
                            "pid": pid,
                            "window_id": wid,
                            "delivery_mode": delivery,
                            "steps": [{"tool": "click", "args": {"element_token": cand["element_token"]}}],
                            "observe": {"tree_format": "both", "include_screenshot": False, "since": None},
                        },
                    )
                    oc_tab = self._rs_outcome(rs, expected_count=1)
                    if oc_tab["ok"]:
                        obs_state = ((rs.get("structuredContent") or {}).get("observation") or {}).get("state")
                        return {
                            "ok": True,
                            "route": "run_steps_ax_tab",
                            "detail": self._err_text(rs),
                            "observed_state": obs_state if isinstance(obs_state, dict) else None,
                        }
                    if not self._nothing_applied(oc_tab):
                        return {"ok": False, "route": "run_steps_ax_tab", "error": oc_tab["message"], "uncertain": not oc_tab["structured"]}
                res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "element_token": cand["element_token"]})
                if not res.get("isError"):
                    return {"ok": True, "route": "ax_token", "detail": self._err_text(res)}
                if not self._direct_rejected(res):
                    return {"ok": False, "route": "ax_token", "error": self._err_text(res), "uncertain": True}
            pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
            if pt is not None:
                res = exec_tool(
                    "run_steps",
                    {
                        **route,
                        "pid": pid,
                        "window_id": wid,
                        "delivery_mode": delivery,
                        "steps": [{"tool": "click", "args": {"x": pt[0], "y": pt[1]}}],
                    },
                )
                oc = self._rs_outcome(res, expected_count=1)
                if oc["ok"]:
                    return {"ok": True, "route": "run_steps_pixel_click", "detail": self._err_text(res)}
                if not self._nothing_applied(oc):
                    return {"ok": False, "route": "run_steps_pixel_click", "error": oc["message"], "uncertain": not oc["structured"]}
                res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
                if res.get("isError"):
                    return {"ok": False, "route": "pixel_click", "error": self._err_text(res), "uncertain": not self._direct_rejected(res)}
                return {"ok": True, "route": "pixel_click", "detail": self._err_text(res)}
            return {"ok": False, "error": "Candidate has neither valid element_token nor pixel coordinates."}

        if action_kind == "click_candidate":
            return do_click_cand(prefer_pixel=False)

        if action_kind == "type_into_candidate":
            if text_to_type is None:
                return {"ok": False, "error": "No text_inputs value available to type."}
            # 1. Direct AT-SPI EditableText set_value (~10ms, zero focus ambiguity!)
            force_clear = False
            if cand.get("element_token") and cand.get("source") == "ax":
                for _attempt in range(2):  # set_value is idempotent: one more try if the read-back disagrees
                    sv = exec_tool("set_value", {**route, "pid": pid, "element_token": cand["element_token"], "value": text_to_type})
                    if sv.get("isError"):
                        # set_value may have written before reporting the error: clear before any retype.
                        force_clear = True
                        break
                    if not self._readback_mismatch(self._err_text(sv), text_to_type):
                        return {"ok": True, "route": "ax_set_value", "detail": self._err_text(sv)}
                    force_clear = True
            # 2. Fallback: single run_steps call with pixel-targeted type_text (avoids 2x post-action AT-SPI walks!)
            pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
            if pt is not None:
                if cand.get("value") or force_clear:
                    steps = [
                        {"tool": "click", "args": {"x": pt[0], "y": pt[1]}},
                        {"tool": "hotkey", "args": {"keys": ["ctrl", "a"]}},
                        {"tool": "press_key", "args": {"key": "backspace"}},
                        {"tool": "type_text", "args": {"text": text_to_type}},
                    ]
                else:
                    steps = [{"tool": "type_text", "args": {"x": pt[0], "y": pt[1], "text": text_to_type}}]
                rs = exec_tool(
                    "run_steps",
                    {
                        **route,
                        "pid": pid,
                        "window_id": wid,
                        "delivery_mode": delivery,
                        "steps": steps,
                    },
                )
                oc_t = self._rs_outcome(rs, expected_count=len(steps))
                if oc_t["ok"]:
                    return {"ok": True, "route": "run_steps_type", "detail": self._err_text(rs)}
                if not self._nothing_applied(oc_t):
                    # Part of the typing may already have landed: never type it again.
                    return {"ok": False, "route": "run_steps_type", "error": oc_t["message"], "uncertain": not oc_t["structured"]}
            # Nothing was applied by the batch (or there is no pixel target): focus the field with a click that
            # reports ok BEFORE any keystroke. Hotkeys/typing are never sent to an unfocused widget.
            cr = do_click_cand(prefer_pixel=False)
            if not cr.get("ok"):
                return cr
            if cand.get("value") or force_clear:
                exec_tool("hotkey", {**route, "pid": pid, "window_id": wid, "keys": ["ctrl", "a"]})
                exec_tool("press_key", {**route, "pid": pid, "window_id": wid, "key": "backspace"})
            tr = exec_tool("type_text", {**route, "pid": pid, "window_id": wid, "text": text_to_type})
            return {"ok": not tr.get("isError"), "route": "click_then_type", "detail": self._err_text(tr)}

        return {"ok": False, "error": f"Unsupported action_kind: {action_kind}"}

    def _hover_before_click(self, exec_tool: ToolExecutor, params: dict[str, Any], cand: dict[str, Any], pt: tuple[int, int]) -> bool:
        """
        Some toolkits (immediate-mode / GL UIs) only activate a widget the pointer has already been seen over, so a
        click that arrives together with the pointer merely hovers. In a private sandbox the pointer is the sandbox's own,
        so an OCR / pixel target is hovered first. Never on the user's desktop (``hover_before_click`` is ignored there).
        """
        mode = params.get("hover_before_click", "auto")
        if not params.get("sandbox") or mode in (False, "false", "off", "never"):
            return False
        if mode == "auto" and cand.get("source") != "ocr":
            return False
        route = self._base_route(params)
        try:
            lw = exec_tool("list_windows", dict(route))
            bx = by = None
            for w in (lw.get("structuredContent") or {}).get("windows") or []:
                if int(w.get("window_id") or -1) == int(params["window_id"]):
                    b = w.get("bounds") or w
                    bx, by = float(b.get("x") or 0), float(b.get("y") or 0)
                    break
            if bx is None:
                return False
            res = exec_tool("move_cursor", {**route, "scope": "desktop", "x": bx + pt[0], "y": by + pt[1]})
            if res.get("isError"):
                return False
            time.sleep(0.12)
            return True
        except Exception:
            return False

    def _build_run_steps_item(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        action_kind: str,
        cand: dict[str, Any],
        text_to_type: str | None,
        *,
        timer: _PhaseTimer | None = None,
    ) -> tuple[list[dict[str, Any]] | None, str]:
        """
        Convert a desktop step into cua-driver run_steps step(s), or return (None, reason)
        if this step should be dispatched directly (e.g., Tier-1 AT-SPI button click or native combobox).

        Note: no per-step `expect` is attached to value-setting steps. On the real driver an `expect`
        takes a fresh read of the window, which retires the snapshot the next step's element_token
        belongs to ("element_token is stale"); the batching rules in `_execute_desktop_batch` are what
        keep later steps valid instead.
        """
        role_low = str(cand.get("role") or "").lower()
        if role_low in COMBOBOX_ROLES:
            return None, "combobox"
        if action_kind == "click_candidate":
            if cand.get("source") == "ocr":
                pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
                if pt is not None:
                    return [{"tool": "click", "args": {"x": pt[0], "y": pt[1]}}], "run_steps_batch_pixel"
                return None, "no_px"
            # Tier-1 AT-SPI push buttons on hidden GTK4 workspaces work most reliably via direct click(element_token)
            if cand.get("element_token") and cand.get("source") == "ax":
                if not params.get("sandbox") and role_low in BUTTON_ROLES:
                    return None, "direct_ax_button"
                return [{"tool": "click", "args": {"element_token": cand["element_token"]}}], "run_steps_batch_ax"
            pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
            if pt is not None:
                return [{"tool": "click", "args": {"x": pt[0], "y": pt[1]}}], "run_steps_batch_pixel"
            return None, "no_target"

        if action_kind == "type_into_candidate" and text_to_type is not None:
            if cand.get("element_token") and cand.get("source") == "ax":
                return [{"tool": "set_value", "args": {"element_token": cand["element_token"], "value": text_to_type}}], "run_steps_batch_set_value"
            pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
            if pt is not None:
                if cand.get("value"):
                    return [
                        {"tool": "click", "args": {"x": pt[0], "y": pt[1]}},
                        {"tool": "hotkey", "args": {"keys": ["ctrl", "a"]}},
                        {"tool": "press_key", "args": {"key": "backspace"}},
                        {"tool": "type_text", "args": {"text": text_to_type}},
                    ], "run_steps_batch_type"
                return [{"tool": "type_text", "args": {"x": pt[0], "y": pt[1], "text": text_to_type}}], "run_steps_batch_type"
            return None, "no_target"

        return None, "unsupported"

    def _item_is_layout_stable(self, item: dict[str, Any]) -> bool:
        """A planned item after which later batched steps may still use the same snapshot."""
        return item["action_kind"] == "type_into_candidate" and self._typing_is_layout_stable(item.get("cand"))

    def _execute_desktop_batch(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        planned: list[dict[str, Any]],
        *,
        timer: _PhaseTimer | None = None,
    ) -> list[dict[str, Any]]:
        """
        Execute a batch of planned desktop steps using cua-driver run_steps.

        Contract (invariants a, b, c):
          * An item is reported ok only if the driver reported every one of its steps ok.
          * On a failure the failing item is reported not ok and NO later item is executed, and
            nothing that already ran is replayed. Items after the failure are simply absent from
            the returned list so the caller can re-observe and re-plan them.
          * The only replay is per-item and only when the driver proves nothing ran (batch
            rejected up front, or the very first step failed) - never after an unknown outcome.
          * A batch continues past an item only if that item cannot re-layout the window
            (typing into a plain AX text entry); later items must be element-token targeted.
        """
        route = self._base_route(params)
        pid = int(params["pid"])
        wid = int(params["window_id"])
        delivery = self._run_steps_delivery(params)
        results: list[dict[str, Any]] = []
        pending_steps: list[dict[str, Any]] = []
        pending_items: list[dict[str, Any]] = []
        pending_counts: list[int] = []
        pending_meta: list[str] = []

        def _record_partial_failure(
            slice_items: list[dict[str, Any]],
            slice_counts: list[int],
            slice_metas: list[str],
            oc_fail: dict[str, Any],
        ) -> None:
            if not oc_fail["structured"]:
                results.append(
                    {"ok": False, "route": slice_metas[0], "error": f"run_steps outcome unknown: {oc_fail['message']}", "uncertain": True}
                )
                return
            cursor = 0
            for _it, n, rt in zip(slice_items, slice_counts, slice_metas):
                seg = oc_fail["steps"][cursor : cursor + n]
                cursor += n
                if len(seg) == n and all(seg):
                    results.append({"ok": True, "route": rt, "detail": ""})
                    continue
                results.append({"ok": False, "route": rt, "error": oc_fail["message"] or "run_steps step failed", "known_state": True})
                return

        def flush_pending() -> bool:
            nonlocal pending_steps, pending_items, pending_counts, pending_meta
            if not pending_steps:
                return True
            steps, items, counts, metas = pending_steps, pending_items, pending_counts, pending_meta
            pending_steps, pending_items, pending_counts, pending_meta = [], [], [], []
            # Gate the submit on the typing: when set_value steps are followed by other steps, run the typing
            # first and check the driver's read-back BEFORE the next step (a click that submits the form) runs.
            lead = 0
            while lead < len(items) and metas[lead] == "run_steps_batch_set_value":
                lead += 1
            if 0 < lead < len(items):
                n_lead = sum(counts[:lead])
                verified = rejected = False
                last_msgs: list[str] = []
                for attempt in range(2):  # set_value is idempotent: retype once if the read-back disagrees
                    t_disp = time.perf_counter()
                    rs_a = exec_tool("run_steps", {**route, "pid": pid, "window_id": wid, "delivery_mode": delivery, "steps": steps[:n_lead]})
                    if timer is not None:
                        timer.dispatch_ms += (time.perf_counter() - t_disp) * 1000.0
                        timer.dispatch_calls += 1
                    oc_a = self._rs_outcome(rs_a, expected_count=n_lead)
                    if not oc_a["ok"]:
                        if attempt == 0 and self._nothing_applied(oc_a):
                            rejected = True  # nothing ran: the normal path below handles it (per-item fallback)
                            break
                        _record_partial_failure(items[:lead], counts[:lead], metas[:lead], oc_a)
                        return False
                    last_msgs = [str(st.get("message") or "") for st in ((rs_a.get("structuredContent") or {}).get("steps") or []) if isinstance(st, dict)]
                    if not any(i < len(last_msgs) and self._readback_mismatch(last_msgs[i], it["text_to_type"]) for i, it in enumerate(items[:lead])):
                        verified = True
                        break
                if verified:
                    results.extend({"ok": True, "route": rt, "detail": ""} for rt in metas[:lead])
                    steps, items, counts, metas = steps[n_lead:], items[lead:], counts[lead:], metas[lead:]
                elif not rejected:
                    for i, (it, rt) in enumerate(zip(items[:lead], metas[:lead])):
                        if i < len(last_msgs) and self._readback_mismatch(last_msgs[i], it["text_to_type"]):
                            results.append({"ok": False, "route": rt, "error": "typed text did not read back correctly; not submitting", "known_state": True})
                            return False
                        results.append({"ok": True, "route": rt, "detail": ""})
                    results.append({"ok": False, "route": metas[0], "error": "typed text did not read back correctly; not submitting", "known_state": True})
                    return False
            t_disp = time.perf_counter()
            rs = exec_tool(
                "run_steps",
                {**route, "pid": pid, "window_id": wid, "delivery_mode": delivery, "steps": steps},
            )
            if timer is not None:
                timer.dispatch_ms += (time.perf_counter() - t_disp) * 1000.0
                timer.dispatch_calls += 1
            oc = self._rs_outcome(rs, expected_count=len(steps))
            if oc["ok"]:
                detail = self._err_text(rs)
                for rt in metas:
                    results.append({"ok": True, "route": rt, "detail": detail})
                return True
            if self._nothing_applied(oc):
                # Provably nothing ran (rejected up front, or the very first step failed): per-item execution is safe.
                for fb_item in items:
                    ex_fb = self._execute_action(
                        exec_tool, params, obs, fb_item["action_kind"], fb_item["cand"],
                        text_to_type=fb_item["text_to_type"], timer=timer,
                    )
                    results.append(ex_fb)
                    if not ex_fb.get("ok"):
                        return False
                return True
            _record_partial_failure(items, counts, metas, oc)
            return False

        for pos, item in enumerate(planned):
            if pos > 0:
                if not self._item_is_layout_stable(planned[pos - 1]):
                    break  # the previous step may have changed the window: re-observe first
                nc = item.get("cand") or {}
                if nc.get("source") != "ax" or not nc.get("element_token"):
                    break  # pixel / OCR targets are only valid on a fresh snapshot
            rs_items, rt_label = self._build_run_steps_item(
                exec_tool, params, obs, item["action_kind"], item["cand"], item["text_to_type"],
                timer=timer,
            )
            if rs_items is not None:
                pending_steps.extend(rs_items)
                pending_items.append(item)
                pending_counts.append(len(rs_items))
                pending_meta.append(rt_label)
            else:
                if not flush_pending():
                    return results
                ex_res = self._execute_action(
                    exec_tool, params, obs, item["action_kind"], item["cand"],
                    text_to_type=item["text_to_type"], timer=timer,
                )
                results.append(ex_res)
                if not ex_res.get("ok"):
                    return results
        flush_pending()
        return results

    # ------------------------------------------------------------------
    # Completion honesty (invariant d)
    # ------------------------------------------------------------------

    @staticmethod
    def _error_signals(obs: dict[str, Any], typed_values: list[str] | None = None) -> set[str]:
        """Lower-cased message-like lines of an observation that read as an error/validation failure."""
        masks = [str(v).strip().lower() for v in (typed_values or []) if str(v).strip()]
        out: set[str] = set()

        def consider(text: Any) -> None:
            t = str(text or "").strip().lower()
            if not t:
                return
            for m in masks:
                t = t.replace(m, " ")
            if _status_has_unnegated_error(t):
                out.add(str(text).strip().lower())

        for line in obs.get("status_lines") or []:
            consider(line)
        for c in obs.get("candidates") or []:
            if str(c.get("role") or "").lower() in _MESSAGE_ROLES:
                consider(c.get("label"))
        return out

    @staticmethod
    def _validation_signals(obs: dict[str, Any], typed_values: list[str] | None = None) -> set[str]:
        """Lower-cased message lines that read like form validation text ('must be at least', 'do not match', ...)."""
        masks = [str(v).strip().lower() for v in (typed_values or []) if str(v).strip()]
        out: set[str] = set()

        def consider(text: Any) -> None:
            t = str(text or "").strip().lower()
            if not t:
                return
            for m in masks:
                t = t.replace(m, " ")
            if realwork.validation_message(t):
                out.add(str(text).strip().lower())

        for line in obs.get("status_lines") or []:
            consider(line)
        for c in obs.get("candidates") or []:
            if str(c.get("role") or "").lower() in _MESSAGE_ROLES:
                consider(c.get("label"))
        return out

    @staticmethod
    def _form_still_visible(obs: dict[str, Any], acted_labels: list[str]) -> bool:
        """True when a control the last action touched is still on screen (the page did not move on)."""
        want = {str(x).strip().lower() for x in acted_labels if str(x or "").strip()}
        if not want:
            return False
        have = {str(c.get("label") or "").strip().lower() for c in obs.get("candidates") or []}
        return bool(want & have)

    def _judge_post_state(self, obs: dict[str, Any], goal: str, st: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        """Judge ONE post-action observation: (status, reason, evidence)."""
        new_errors = sorted(self._error_signals(obs, st.get("texts")) - set(st.get("baseline") or ()))
        if not new_errors and self._form_still_visible(obs, list(st.get("acted_labels") or [])):
            # Natural validation wording only counts while the form the action touched is still showing (a
            # wizard that moved on may legitimately carry help text such as "must be at least 8 characters").
            known = set(st.get("baseline") or ()) | set(st.get("pre_validation") or ())
            new_errors = sorted(self._validation_signals(obs, st.get("texts")) - known)
        evidence: dict[str, Any] = {"fingerprint_changed": obs["fingerprint"] != st.get("pre_fp"), "new_errors": new_errors[:3]}
        if new_errors:
            return "error_indicated", f"The UI shows an error after the final action: {new_errors[0][:120]!r}.", evidence
        for lbl, text in st.get("typed") or []:
            if not lbl:
                continue
            for c in obs.get("candidates") or []:
                if str(c.get("role") or "").lower() in TEXT_ONLY_ROLES and str(c.get("label") or "").strip().lower() == lbl.strip().lower():
                    shown = str(c.get("value") or "").strip()
                    if shown and text.strip().lower() not in shown.lower():
                        evidence["field_mismatch"] = lbl
                        return "unconfirmed", f"Field {lbl!r} shows {shown[:60]!r}, not the text that was typed.", evidence
                    if (
                        not shown
                        and text.strip()
                        and c.get("source") == "browser"
                        and not _MASKED_FIELD_RE.search(lbl)
                        and not _MASKED_FIELD_RE.search(str(c.get("role") or ""))
                    ):
                        # A page field reports its value; one that is still empty after typing did not take the text.
                        evidence["field_mismatch"] = lbl
                        return "unconfirmed", f"Field {lbl!r} is still empty after typing into it.", evidence
        if evidence["fingerprint_changed"]:
            return "completed", "", evidence
        clauses = _split_goal_clauses(goal)
        if clauses:
            ui_lines = [f"Goal: {goal}", f'Window: "{escape_field(obs["title"])}"']
            if obs["status_lines"]:
                ui_lines.append("Status: " + " | ".join(escape_field(x) for x in obs["status_lines"][:20]))
            ui_lines.append("Candidates:")
            ui_lines.extend(format_candidate_line(i, c) for i, c in enumerate(obs["candidates"]))
            parsed_ui = _parse_serialized_state("\n".join(ui_lines))  # no history: UI evidence only
            if _clause_already_satisfied(clauses[-1], parsed_ui):
                evidence["ui_confirms_final_clause"] = True
                return "completed", "", evidence
        return "unconfirmed", "The final action was dispatched but no change in the UI was observed that confirms the goal.", evidence

    # ------------------------------------------------------------------
    # Typed-text verification (pixel / foreground keystroke delivery)
    # ------------------------------------------------------------------

    _KEYSTROKE_TYPE_ROUTES = ("run_steps_type", "click_then_type")
    _READBACK_RE = re.compile(r"read back '(.*)'", re.S)

    @classmethod
    def _readback_mismatch(cls, message: Any, expected: Any) -> bool:
        """True when the driver's set_value step read the field back and it differs from what we set.

        The driver reports e.g. "Set value of element [4] to 'x' (path=ax); read back 'x'." A message
        without a read-back is "unknown", not a mismatch.
        """
        m = cls._READBACK_RE.search(str(message or ""))
        return bool(m) and m.group(1).strip() != str(expected if expected is not None else "").strip()

    @staticmethod
    def _alnum(text: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())

    def _typed_text_visible(self, obs: dict[str, Any], text: str) -> bool | None:
        """Is `text` visible in the observation? None when the observation cannot tell (nothing readable)."""
        want = self._alnum(text)[:60]
        if not want:
            return True
        hay: list[str] = []
        for c in obs.get("candidates") or []:
            for key in ("value", "label"):
                if c.get(key):
                    hay.append(self._alnum(c.get(key)))
        hay.extend(self._alnum(x) for x in obs.get("status_lines") or [])
        hay = [h for h in hay if h]
        if not hay:
            return None
        if any(want in h for h in hay):
            return True
        if len(want) >= 5:
            from difflib import SequenceMatcher

            for h in hay:
                if abs(len(h) - len(want)) <= 3 and SequenceMatcher(None, want, h).ratio() >= 0.85:
                    return True  # tolerate an OCR misread of the typed text
        return False

    def _verify_typed_text(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs_before: dict[str, Any],
        obs_after: dict[str, Any] | None,
        item: dict[str, Any],
        *,
        goal: str,
        extra_text: str,
        use_ocr: str,
        timer: _PhaseTimer | None,
    ) -> tuple[dict[str, Any] | None, int]:
        """
        After text was typed by keystroke delivery (pixel click + type_text), confirm it landed before
        the loop goes on to submit it. A keystroke can be lost when the app was not yet focused or ready
        (heavy load, first frame still painting). If the text is not visible after a load-scaled grace,
        clear the field and type it once more (select-all first, so it can never double up).
        Returns the observation to continue with and how many retypes were done.
        """
        text = str(item.get("text_to_type") or "")
        cand = item.get("cand") or {}
        label_l = str(cand.get("label") or "").lower()
        if (
            not text
            or str(cand.get("role") or "").lower() in ("password text",)
            or any(w in label_l for w in ("password", "secret", "passcode", "pin"))
        ):
            return obs_after, 0
        if obs_after is None:
            # No settle observation was taken (degraded/OCR window): take the one the loop would take next anyway.
            obs_after = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr=use_ocr, timer=timer)
        seen = self._typed_text_visible(obs_after, text)
        if seen is None or seen:
            return obs_after, 0
        # Maybe the frame just has not painted yet: look again once after a load-scaled grace.
        t_sl = time.perf_counter()
        time.sleep(scaled_ms(80, cap_ms=400) / 1000.0)
        if timer is not None:
            timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
        obs2 = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr=use_ocr, timer=timer)
        if self._typed_text_visible(obs2, text) is not False:
            return obs2, 0
        retry_cand = dict(cand)
        retry_cand["value"] = retry_cand.get("value") or " "  # forces the clear-then-type route (idempotent)
        res = self._execute_action(exec_tool, params, obs_before, "type_into_candidate", retry_cand, text_to_type=text, timer=timer)
        if not res.get("ok"):
            return obs2, 1
        t_sl = time.perf_counter()
        time.sleep(scaled_ms(60, cap_ms=300) / 1000.0)
        if timer is not None:
            timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
        obs3 = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr=use_ocr, timer=timer)
        return obs3, 1

    def _confirm_completion(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        goal: str,
        extra_text: str,
        use_ocr: str,
        obs: dict[str, Any],
        st: dict[str, Any],
        wait_ms: int,
        timer: _PhaseTimer | None,
    ) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
        """Poll fresh observations (smart wait, bounded) until the post-state is confirmed or contradicted."""
        deadline = time.perf_counter() + wait_ms / 1000.0
        cur = obs
        polls = 0
        while True:
            verdict, reason, evidence = self._judge_post_state(cur, goal, st)
            if verdict != "unconfirmed" or "field_mismatch" in evidence or time.perf_counter() >= deadline:
                evidence["confirm_polls"] = polls
                return verdict, reason, evidence, cur
            t_sl = time.perf_counter()
            time.sleep(0.03)
            if timer is not None:
                timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
                timer.settle_ms += (time.perf_counter() - t_sl) * 1000.0
            polls += 1
            cur = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr=use_ocr, timer=timer)

    # ------------------------------------------------------------------
    # Public System-1 primitives: locate, verify, act
    # ------------------------------------------------------------------

    def locate(self, exec_tool: ToolExecutor, params: dict[str, Any]) -> dict[str, Any]:
        target = str(params.get("target") or params.get("query") or "").strip()
        if not target:
            raise DecisionError("`target` description is required.")
        use_ocr = str(params.get("use_ocr") or "auto")
        decider_override = params.get("decider")
        t0 = time.perf_counter()

        obs = self._observe(exec_tool, params, goal=target, use_ocr=use_ocr)
        cands = obs["candidates"]
        if not cands and use_ocr == "auto":
            obs = self._observe(exec_tool, params, goal=target, use_ocr="always")
            cands = obs["candidates"]

        if not cands:
            return {"found": False, "reason": "No interactive or OCR candidates found.", "ocr_ms": obs["ocr_ms"]}

        state_lines = [
            f'Goal: Locate "{escape_field(target)}"',
            f'Window: "{escape_field(obs["title"])}" ({escape_field(obs["app_name"])})',
            "Candidates:",
        ]
        criteria: dict[str, str] = {}
        choices: list[str] = []
        for i, c in enumerate(cands):
            line = format_candidate_line(i, c)
            state_lines.append(line)
            choices.append(str(i))
            criteria[str(i)] = line
        choices.append("NONE")
        criteria["NONE"] = "None of the candidates match the target control."

        res = self.router.evaluate(
            "\n".join(state_lines),
            {
                "match": {
                    "type": "Choice",
                    "question": f'Select the candidate index matching "{target}", or NONE if absent.',
                    "choices": choices,
                    "criteria": criteria,
                }
            },
            backend_override=decider_override,
            use_cache=False,
        )
        pick = (res.get("results") or {}).get("match") or {}
        ans = str(pick.get("answer") or "NONE")
        conf = float(pick.get("confidence") or 0.0)

        # On-demand OCR self-heal if AT-SPI missed a control
        if (ans == "NONE" or conf < 0.62) and use_ocr == "auto" and obs["mode"] == "window" and obs["ocr_ms"] == 0:
            obs2 = self._observe(exec_tool, params, goal=target, use_ocr="always")
            if len(obs2["candidates"]) > len(cands):
                obs = obs2
                cands = obs["candidates"]
                state_lines = [
                    f'Goal: Locate "{escape_field(target)}"',
                    f'Window: "{escape_field(obs["title"])}" ({escape_field(obs["app_name"])})',
                    "Candidates:",
                ]
                criteria = {}
                choices = []
                for i, c in enumerate(cands):
                    line = format_candidate_line(i, c)
                    state_lines.append(line)
                    choices.append(str(i))
                    criteria[str(i)] = line
                choices.append("NONE")
                criteria["NONE"] = "None of the candidates match the target control."
                res = self.router.evaluate(
                    "\n".join(state_lines),
                    {
                        "match": {
                            "type": "Choice",
                            "question": f'Select the candidate index matching "{target}", or NONE if absent.',
                            "choices": choices,
                            "criteria": criteria,
                        }
                    },
                    backend_override=decider_override,
                    use_cache=False,
                )
                pick = (res.get("results") or {}).get("match") or {}
                ans = str(pick.get("answer") or "NONE")
                conf = float(pick.get("confidence") or 0.0)

        record_decision_event(
            mode=self.router.mode,
            backend=str(res.get("backend") or "unknown"),
            model=str(res.get("model") or ""),
            latency_ms=int(res.get("latency_ms") or 0),
            action="locate",
            ok=(ans != "NONE" and conf >= 0.5),
            bypassed=bool(res.get("bypassed")),
            failover=bool(res.get("failover")),
            app_class=obs.get("app_name") or "",
        )

        if ans == "NONE" or not ans.isdigit() or int(ans) >= len(cands):
            return {
                "found": False,
                "confidence": conf,
                "backend": res.get("backend"),
                "model": res.get("model"),
                "decider_ms": res.get("latency_ms"),
                "ocr_ms": obs["ocr_ms"],
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            }

        chosen = cands[int(ans)]
        return {
            "found": True,
            "confidence": conf,
            "backend": res.get("backend"),
            "model": res.get("model"),
            "bypassed": bool(res.get("bypassed")),
            "decider_ms": res.get("latency_ms"),
            "ocr_ms": obs["ocr_ms"],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "candidate": {
                "source": chosen.get("source"),
                "role": chosen.get("role"),
                "label": chosen.get("label"),
                "value": chosen.get("value"),
                "element_token": chosen.get("element_token"),
                "ref": chosen.get("ref"),
                "cx": chosen.get("cx"),
                "cy": chosen.get("cy"),
            },
        }

    def verify(self, exec_tool: ToolExecutor, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        condition = str(params.get("condition") or "").strip()
        if not condition and isinstance(params.get("assertions"), dict):
            condition = " AND ".join(f"{k}: {v}" for k, v in params["assertions"].items())
        if not condition:
            raise DecisionError("`condition` is required.")
        use_ocr = str(params.get("use_ocr") or "auto")
        decider_override = params.get("decider")
        want_shot = bool(params.get("return_screenshot", False))
        t0 = time.perf_counter()
        timer = _PhaseTimer()
        exec_timed = timer.wrap_exec(exec_tool)

        def _eval_verify_obs(o: dict[str, Any]):
            sl = [f'Window: "{escape_field(o["title"])}" ({escape_field(o["app_name"])})']
            if o["status_lines"]:
                sl.append("Status: " + " | ".join(escape_field(x) for x in o["status_lines"][:20]))
            sl.append("Candidates:")
            for i, c in enumerate(o["candidates"]):
                sl.append(format_candidate_line(i, c))
            t_dec = time.perf_counter()
            r = self.router.evaluate(
                "\n".join(sl),
                {
                    "verified": {
                        "type": "Noul",
                        "question": condition,
                        "criteria": {
                            "true": f"UI state confirms: {condition}",
                            "false": f"UI state does NOT confirm: {condition}",
                        },
                    }
                },
                backend_override=decider_override,
                use_cache=False,
            )
            timer.decide_ms += (time.perf_counter() - t_dec) * 1000.0
            timer.decide_calls += 1
            vv = (r.get("results") or {}).get("verified") or {}
            a = bool(vv.get("answer"))
            cf = float(vv.get("confidence") or 0.0)
            nl = float(vv.get("noul") if vv.get("noul") is not None else (vv.get("distribution") or {}).get("yes", cf if a else 1.0 - cf))
            return r, a, cf, nl

        obs = self._observe(exec_timed, params, goal=condition, use_ocr=use_ocr, timer=timer)
        res, ans, conf, noul = _eval_verify_obs(obs)
        # Auto-OCR self-heal in-place (zero redundant AT-SPI refetch!)
        if (not ans or conf < 0.75) and use_ocr == "auto" and obs["mode"] == "window" and obs["ocr_ms"] == 0:
            self._enrich_obs_with_ocr(exec_timed, params, obs, goal=condition, timer=timer, wake_frame=True)
            res, ans, conf, noul = _eval_verify_obs(obs)
        # Browser pages update asynchronously (fetch, navigation): poll a fresh page state for a short deadline
        # instead of judging a single snapshot taken the instant after the action.
        if not ans and obs["mode"] == "browser":
            poll_deadline = time.perf_counter() + float(params.get("verify_wait_ms") or 600) / 1000.0
            last_fp = obs["fingerprint"]
            while not ans and time.perf_counter() < poll_deadline:
                t_sl = time.perf_counter()
                time.sleep(0.04)
                timer.settle_sleep_ms += (time.perf_counter() - t_sl) * 1000.0
                timer.settle_ms += (time.perf_counter() - t_sl) * 1000.0
                obs = self._observe(exec_timed, params, goal=condition, use_ocr=use_ocr, timer=timer)
                if obs["fingerprint"] != last_fp:
                    last_fp = obs["fingerprint"]
                    res, ans, conf, noul = _eval_verify_obs(obs)
        # Offscreen Wayland frame-clock flush: if still not confirmed, wait 30ms and take 1 fresh OCR screenshot (no AT-SPI refetch)
        if not ans and use_ocr in ("auto", "always") and obs["mode"] == "window":
            time.sleep(0.03)
            timer.settle_sleep_ms += 30.0
            timer.settle_ms += 30.0
            self._enrich_obs_with_ocr(exec_timed, params, obs, goal=condition, timer=timer, wake_frame=False)
            res, ans, conf, noul = _eval_verify_obs(obs)

        record_decision_event(
            mode=self.router.mode,
            backend=str(res.get("backend") or "unknown"),
            model=str(res.get("model") or ""),
            latency_ms=int(res.get("latency_ms") or 0),
            action="verify",
            ok=ans,
            bypassed=bool(res.get("bypassed")),
            failover=bool(res.get("failover")),
            app_class=obs.get("app_name") or "",
        )

        img = self._take_final_screenshot(exec_timed, params, timer=timer) if want_shot else None
        summary = {
            "verified": ans,
            "confidence": round(conf, 4),
            "noul": round(noul, 4),
            "backend": res.get("backend"),
            "model": res.get("model"),
            "bypassed": bool(res.get("bypassed")),
            "decider_ms": res.get("latency_ms"),
            "ocr_ms": obs["ocr_ms"],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "status_lines": obs["status_lines"][:12],
            "timings": timer.to_dict(),
        }
        return summary, img

    def act(self, exec_tool: ToolExecutor, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        goal = str(params.get("goal") or "").strip()
        if not goal:
            raise DecisionError("`goal` is required.")

        cfg = load_config()
        ex_cfg = cfg.get("execution") or {}
        max_steps = max(1, min(20, int(params.get("max_steps") or 8)))
        min_conf = float(params.get("min_confidence") if params.get("min_confidence") is not None else 0.50)
        done_noul = float(params.get("done_threshold") if params.get("done_threshold") is not None else 0.84)
        use_ocr = str(params.get("use_ocr") or "auto")
        decider_override = params.get("decider")
        want_final_shot = bool(params.get("return_final_screenshot", True))
        settle_max_ms = int(params.get("step_delay_ms") or scaled_ms(ex_cfg.get("adaptive_settle_max_ms") or 220, cap_ms=900))
        settle_poll_ms = int(ex_cfg.get("adaptive_settle_poll_ms") or 35)

        raw_texts = params.get("text_inputs")
        text_map: dict[str, str] = {}
        if isinstance(raw_texts, dict):
            text_map = {str(k): str(v) for k, v in raw_texts.items()}
        elif isinstance(raw_texts, list):
            text_map = {f"text_{i}": str(v) for i, v in enumerate(raw_texts)}
        elif isinstance(raw_texts, str) and raw_texts:
            text_map = {"text_0": raw_texts}
        implicit_texts = self._goal_text_inputs(goal, text_map)
        text_map.update(implicit_texts)
        remaining_texts = dict(text_map)
        extra_text = " ".join(list(text_map.keys()) + list(text_map.values()))
        watch_dirs = [str(d) for d in (params.get("watch_dir") if isinstance(params.get("watch_dir"), list) else [params.get("watch_dir")]) if d]
        files_before: dict[str, dict[str, tuple[int, int]]] = {}
        files_error: str | None = None
        for wd in watch_dirs:
            try:
                files_before[wd] = realwork.snapshot_dir(wd)
            except (ValueError, OSError) as exc:
                files_error = f"{wd}: {exc}"

        t_start = time.perf_counter()
        timer = _PhaseTimer()
        exec_timed = timer.wrap_exec(exec_tool)
        trace: list[dict[str, Any]] = []
        history_lines: list[str] = []
        seen_state_actions: dict[tuple[str, str], int] = {}
        total_decider_ms = 0
        total_ocr_ms = 0
        bypass_hits = 0
        backends_used: list[str] = []
        final_status = "max_steps_reached"
        stop_reason = ""
        prefetched_obs: dict[str, Any] | None = None
        # Completion bookkeeping (invariant d): what was done, and what the UI looked like before the last action.
        effects_ok = 0
        last_effect_pre_fp = ""
        last_effect_typed: list[tuple[str, str]] = []
        first_dispatch_pre_fp: str | None = None  # set once any action was dispatched (ok, failed or uncertain)
        baseline_errors: set[str] | None = None
        last_effect_pre_val: set[str] = set()
        last_effect_labels: list[str] = []
        batch_recoveries = 0
        typed_retries = 0
        completion_note: dict[str, Any] | None = None
        overlays_dismissed: list[dict[str, Any]] = []
        click_streak: tuple[str, int] = ("", 0)
        fr_obs: dict[str, Any] | None = None
        fr_results: dict[str, Any] | None = None
        win_route = self._base_route(params)
        track_windows = bool(params.get("pid")) and not params.get("target_id") and params.get("track_windows", True) is not False
        windows_before: dict[int, dict[str, Any]] = {}
        if track_windows:
            try:
                windows_before = realwork.list_pid_windows(exec_timed, win_route, int(params["pid"]))
            except Exception:
                track_windows = False

        def _build_state_and_questions(
            cur_obs: dict[str, Any],
            cur_rem: dict[str, str],
            cur_hist: list[str],
        ) -> tuple[str, dict[str, dict[str, Any]]]:
            cur_cands = cur_obs["candidates"]
            goal_one_line = re.sub(r"\s+", " ", goal).strip()
            sl = [
                f"Goal: {goal_one_line}",
                f'Window: "{escape_field(cur_obs["title"])}" ({escape_field(cur_obs["app_name"])})',
            ]
            if cur_rem:
                kv = " ".join(f'{k}="{escape_field(v)}"' for k, v in cur_rem.items())
                sl.append(f"Pending Text Inputs: {kv}")
            if cur_obs.get("ax_incomplete"):
                sl.append("Note: accessibility tree was truncated, the candidate list may be incomplete")
            if cur_obs["status_lines"]:
                sl.append("Status: " + " | ".join(escape_field(x) for x in cur_obs["status_lines"][:20]))
            if cur_hist:
                sl.append("Step History:")
                for h in cur_hist[-8:]:
                    sl.append(f"- {h}")
            sl.append("Candidates:")
            c_choices: list[str] = []
            c_criteria: dict[str, str] = {}
            for idx_c, c_item in enumerate(cur_cands):
                cline = format_candidate_line(idx_c, c_item)
                sl.append(cline)
                c_choices.append(str(idx_c))
                c_criteria[str(idx_c)] = cline
            c_choices.append("NONE")
            c_criteria["NONE"] = "No candidate applies (goal complete, press_return, scroll, or missing control)"

            # For multi-step ordered goals, annotate the active unfinished sub-step so parallel
            # Choice/Noul deciders (e.g. TypeSafe Jev) do not split probability across later steps.
            clauses = _split_goal_clauses(goal)
            if len(clauses) > 1:
                cur_sub = self._current_substep(clauses, _parse_serialized_state("\n".join(sl)))
                if cur_sub:
                    sl.insert(1, f"Current Sub-step: {re.sub(chr(10), ' ', cur_sub)}")

            a_choices = ["click_candidate", "done", "press_return", "scroll_down", "scroll_up", "need_system2_vision"]
            a_criteria: dict[str, str] = {
                "click_candidate": "Click a button, tab, checkbox, toggle, menu item, or link (do NOT click a text box or dropdown just to focus it before typing)",
                "done": "All parts of the Goal are already satisfied in the current UI state",
                "press_return": "Press Enter/Return to submit the focused form or input",
                "scroll_down": "Scroll down to reveal controls not currently visible",
                "scroll_up": "Scroll up to reveal controls above",
                "need_system2_vision": "Required control is missing or needs frontier visual reasoning",
            }
            if cur_rem:
                a_choices.insert(1, "type_into_candidate")
                a_criteria["type_into_candidate"] = (
                    "Focus and type/select a Pending Text Input directly into a text field, entry, or dropdown/combobox (handles focusing automatically)"
                )

            qs: dict[str, dict[str, Any]] = {
                "action_kind": {
                    "type": "Choice",
                    "question": "Choose the single best next action to advance the Goal without repeating completed steps.",
                    "choices": a_choices,
                    "criteria": a_criteria,
                },
                "candidate": {
                    "type": "Choice",
                    "question": "If action_kind is click_candidate or type_into_candidate, choose the exact candidate index; otherwise NONE.",
                    "choices": c_choices,
                    "criteria": c_criteria,
                },
                "goal_complete": {
                    "type": "Noul",
                    "question": f"Are ALL parts of the Goal already satisfied? Goal: {goal}",
                    "criteria": {
                        "true": "Every required change/click/input in the Goal is already done",
                        "false": "One or more steps of the Goal still remain",
                    },
                },
            }
            if len(cur_rem) > 1:
                tkeys = list(cur_rem.keys())
                qs["text_key"] = {
                    "type": "Choice",
                    "question": "If typing or selecting, which Pending Text Inputs key applies?",
                    "choices": tkeys,
                    "criteria": {k: f'Use "{v}" for {k}' for k, v in cur_rem.items()},
                }
            return "\n".join(sl), qs

        def _disambiguate_and_resolve(
            action_kind: str,
            ak: dict[str, Any],
            ak_conf: float,
            cand_choice: str,
            cand_conf: float,
            r_dict: dict[str, Any],
            cur_cands: list[dict[str, Any]],
            cur_rem: dict[str, str],
            eff_min: float,
        ) -> tuple[str, float, dict[str, Any] | None, str | None, str | None]:
            # Recover from click-vs-type probability split on the same confident candidate
            if (
                action_kind in ("click_candidate", "type_into_candidate")
                and ak_conf < eff_min
                and cand_choice.isdigit()
                and int(cand_choice) < len(cur_cands)
                and cand_conf >= eff_min
            ):
                ak_dist = ak.get("distribution") or {}
                combined = float(ak_dist.get("click_candidate") or 0.0) + float(ak_dist.get("type_into_candidate") or 0.0)
                if combined >= max(eff_min, 0.72):
                    target_c = cur_cands[int(cand_choice)]
                    t_role = str(target_c.get("role") or "").lower()
                    if (t_role in TEXT_ONLY_ROLES or t_role in COMBOBOX_ROLES) and cur_rem:
                        action_kind = "type_into_candidate"
                    else:
                        action_kind = "click_candidate"
                    ak_conf = combined

            sel_c = None
            if action_kind in ("click_candidate", "type_into_candidate") and cand_choice.isdigit() and int(cand_choice) < len(cur_cands):
                sel_c = cur_cands[int(cand_choice)]

            tk_hint = (r_dict.get("text_key") or {}).get("answer")
            tk_hint = str(tk_hint) if tk_hint is not None else None
            tk_used: str | None = None
            text_val: str | None = None

            if sel_c is not None:
                s_role = str(sel_c.get("role") or "").lower()
                # Role-based dispatch for combobox/select regardless of whether decider said click or type
                if s_role in COMBOBOX_ROLES:
                    tk_used, text_val = self._resolve_text_for_candidate(sel_c, cur_rem, text_map, goal, text_key_hint=tk_hint, all_cands=cur_cands)
                # Direct click on an HTML <option> consumes matching remaining text key if any
                elif s_role == "option" and sel_c.get("label"):
                    lbl_low = str(sel_c["label"]).strip().lower()
                    for rk, rv in cur_rem.items():
                        if rv.strip().lower() == lbl_low:
                            tk_used, text_val = rk, rv
                            break
                # Promote wasteful "click unfocused textbox" directly into type_into_candidate when pending input matches
                elif action_kind == "click_candidate" and s_role in TEXT_ONLY_ROLES and cur_rem:
                    cand_tk, cand_tv = self._resolve_text_for_candidate(sel_c, cur_rem, text_map, goal, text_key_hint=tk_hint, all_cands=cur_cands)
                    if cand_tv is not None and str(sel_c.get("value") or "").strip().lower() != cand_tv.strip().lower():
                        action_kind = "type_into_candidate"
                        tk_used, text_val = cand_tk, cand_tv
                elif action_kind == "type_into_candidate":
                    tk_used, text_val = self._resolve_text_for_candidate(sel_c, cur_rem, text_map, goal, text_key_hint=tk_hint, all_cands=cur_cands)

            return action_kind, ak_conf, sel_c, tk_used, text_val

        eff_mode = (decider_override or self.router.mode).strip().lower()
        max_cands = int(ex_cfg.get("max_candidates") or 28)
        if params.get("dismiss_overlays"):
            # Opt-in: clear one consent / promo banner before the goal starts, only when it is unambiguous.
            for _ in range(2):
                try:
                    o0 = self._observe(
                        exec_timed, params, goal=goal, extra_text=extra_text + " close dismiss no thanks not now reject got it", use_ocr=use_ocr, timer=timer
                    )
                except DecisionError:
                    break
                tgt = realwork.find_overlay_dismiss(o0["candidates"], o0["status_lines"], goal, self._quoted_phrases(goal))
                if tgt is None:
                    prefetched_obs = o0 if not overlays_dismissed else None
                    break
                r0 = self._execute_action(exec_timed, params, o0, "click_candidate", tgt, timer=timer)
                overlays_dismissed.append({"label": tgt.get("label"), "ok": bool(r0.get("ok"))})
                if not r0.get("ok"):
                    break
                time.sleep(min(0.4, settle_max_ms / 1000.0 + 0.15))
        step_num = 0
        while step_num < max_steps:
            step_num += 1
            if prefetched_obs is not None:
                obs = prefetched_obs
                prefetched_obs = None
            else:
                obs = self._observe(exec_timed, params, goal=goal, extra_text=extra_text, use_ocr=use_ocr, timer=timer)
                total_ocr_ms += obs["ocr_ms"]
            cands = obs["candidates"]
            if baseline_errors is None:
                baseline_errors = self._error_signals(obs, list(text_map.values())) | self._validation_signals(obs, list(text_map.values()))

            state_text, questions = _build_state_and_questions(obs, remaining_texts, history_lines)
            t_dec = time.perf_counter()
            dec = self.router.evaluate(
                state_text,
                questions,
                backend_override=decider_override,
                use_cache=False,
            )
            timer.decide_ms += (time.perf_counter() - t_dec) * 1000.0
            timer.decide_calls += 1
            dec_ms = int(dec.get("latency_ms") or 0)
            total_decider_ms += dec_ms
            bname = str(dec.get("backend") or "unknown")
            if bname not in backends_used:
                backends_used.append(bname)
            if dec.get("bypassed"):
                bypass_hits += 1

            r = dec.get("results") or {}
            ak = r.get("action_kind") or {}
            action_kind = str(ak.get("answer") or "need_system2_vision")
            ak_conf = float(ak.get("confidence") or 0.0)
            cc = r.get("candidate") or {}
            cand_choice = str(cc.get("answer") or "NONE")
            cand_conf = float(cc.get("confidence") or 0.0)
            gc = r.get("goal_complete") or {}
            g_noul = float(gc.get("noul") if gc.get("noul") is not None else (gc.get("distribution") or {}).get("yes", 0.0))
            fr_obs, fr_results = obs, r

            step_rec: dict[str, Any] = {
                "step": step_num,
                "backend": bname,
                "model": dec.get("model"),
                "bypassed": bool(dec.get("bypassed")),
                "decider_ms": dec_ms,
                "action_kind": action_kind,
                "action_conf": round(ak_conf, 3),
                "candidate": cand_choice,
                "candidate_conf": round(cand_conf, 3),
                "goal_complete_noul": round(g_noul, 3),
            }

            # 1. Goal satisfied check
            if g_noul >= done_noul or (action_kind == "done" and ak_conf >= min_conf):
                verdict, verdict_reason, completion_note = ("completed", "", None)
                if effects_ok > 0 or first_dispatch_pre_fp is not None:
                    # The decider believes the goal is done. Only an observation taken AFTER the final action
                    # may confirm it: the expected change must be visible and no new error may be showing.
                    verdict, verdict_reason, completion_note, obs = self._confirm_completion(
                        exec_timed,
                        params,
                        goal,
                        extra_text,
                        use_ocr,
                        obs,
                        {
                            "baseline": baseline_errors or set(),
                            "pre_fp": last_effect_pre_fp or first_dispatch_pre_fp or "",
                            "typed": list(last_effect_typed),
                            "texts": list(text_map.values()),
                            "pre_validation": set(last_effect_pre_val),
                            "acted_labels": list(last_effect_labels),
                        },
                        max(settle_max_ms, scaled_ms(300, cap_ms=1200)),
                        timer,
                    )
                step_rec["outcome"] = verdict
                trace.append(step_rec)
                record_decision_event(
                    mode=self.router.mode,
                    backend=bname,
                    model=str(dec.get("model") or ""),
                    latency_ms=dec_ms,
                    action="done",
                    ok=verdict == "completed",
                    bypassed=bool(dec.get("bypassed")),
                    failover=bool(dec.get("failover")),
                    app_class=obs.get("app_name") or "",
                )
                final_status = verdict
                stop_reason = (
                    f"Goal satisfied (noul={g_noul:.2f}, action={action_kind})." if verdict == "completed" else verdict_reason
                )
                break

            # Pre-check click-vs-type split before deciding whether OCR self-heal is needed!
            ak_dist0 = ak.get("distribution") or {}
            split_recoverable = (
                action_kind in ("click_candidate", "type_into_candidate")
                and ak_conf < min_conf
                and cand_choice.isdigit()
                and int(cand_choice) < len(cands)
                and cand_conf >= min_conf
                and (float(ak_dist0.get("click_candidate") or 0.0) + float(ak_dist0.get("type_into_candidate") or 0.0)) >= max(min_conf, 0.72)
            )
            # Note: after switching views, a decider may pick a text box while a CheckButton named in the goal
            # is missing from AT-SPI elements (it appears in status_lines from tree_markdown!). Check if a goal quote
            # appears in status_lines but NOT in actionable candidates — if so, heal with OCR before acting!
            missing_widget_hint = False
            if use_ocr == "auto" and obs["mode"] == "window" and obs["ocr_ms"] == 0 and obs["status_lines"]:
                cand_labels_low = " ".join(str(c.get("label") or "").lower() for c in cands)
                status_low = " ".join(obs["status_lines"]).lower()
                hist_low = " ".join(history_lines).lower()
                for cl in _split_goal_clauses(goal):
                    cl_low = cl.lower()
                    if re.match(r"^(?:check|uncheck|toggle|enable|disable|tick)\b", cl_low):
                        for q in self._quoted_phrases(cl):
                            ql = q.lower()
                            if ql in status_low and ql not in cand_labels_low and ql not in hist_low:
                                missing_widget_hint = True
                                break
                    if missing_widget_hint:
                        break

            # 2. Inline on-demand OCR self-heal if AT-SPI missed a control (zero wasted loop roundtrip!)
            needs_heal = (
                missing_widget_hint
                or action_kind == "need_system2_vision"
                or (ak_conf < min_conf and not split_recoverable)
                or (action_kind in ("click_candidate", "type_into_candidate") and (cand_choice == "NONE" or cand_conf < min_conf))
            )
            if needs_heal and use_ocr == "auto" and obs["mode"] == "window" and obs["ocr_ms"] == 0:
                added_ms = self._enrich_obs_with_ocr(exec_timed, params, obs, goal=goal, extra_text=extra_text, timer=timer)
                total_ocr_ms += added_ms
                cands = obs["candidates"]
                state_text, questions = _build_state_and_questions(obs, remaining_texts, history_lines)
                t_dec2 = time.perf_counter()
                dec = self.router.evaluate(
                    state_text,
                    questions,
                    backend_override=decider_override,
                    use_cache=False,
                )
                timer.decide_ms += (time.perf_counter() - t_dec2) * 1000.0
                timer.decide_calls += 1
                dec_ms2 = int(dec.get("latency_ms") or 0)
                total_decider_ms += dec_ms2
                bname = str(dec.get("backend") or "unknown")
                if bname not in backends_used:
                    backends_used.append(bname)
                if dec.get("bypassed"):
                    bypass_hits += 1
                r = dec.get("results") or {}
                ak = r.get("action_kind") or {}
                action_kind = str(ak.get("answer") or "need_system2_vision")
                ak_conf = float(ak.get("confidence") or 0.0)
                cc = r.get("candidate") or {}
                cand_choice = str(cc.get("answer") or "NONE")
                cand_conf = float(cc.get("confidence") or 0.0)
                gc = r.get("goal_complete") or {}
                g_noul = float(gc.get("noul") if gc.get("noul") is not None else (gc.get("distribution") or {}).get("yes", 0.0))
                fr_obs, fr_results = obs, r
                step_rec.update(
                    {
                        "backend": bname,
                        "model": dec.get("model"),
                        "bypassed": bool(dec.get("bypassed")),
                        "decider_ms": dec_ms + dec_ms2,
                        "action_kind": action_kind,
                        "action_conf": round(ak_conf, 3),
                        "candidate": cand_choice,
                        "candidate_conf": round(cand_conf, 3),
                        "goal_complete_noul": round(g_noul, 3),
                        "inline_ocr_heal": True,
                    }
                )

            eff_min_conf = 0.45 if step_rec.get("inline_ocr_heal") else min_conf
            action_kind, ak_conf, selected_cand, text_key_used, text_to_type = _disambiguate_and_resolve(
                action_kind,
                ak,
                ak_conf,
                cand_choice,
                cand_conf,
                r,
                cands,
                remaining_texts,
                eff_min_conf,
            )
            step_rec["action_kind"] = action_kind
            step_rec["action_conf"] = round(ak_conf, 3)

            if action_kind == "need_system2_vision" or ak_conf < eff_min_conf:
                step_rec["outcome"] = "escalate_system2"
                trace.append(step_rec)
                final_status = "escalate_system2"
                stop_reason = f"Low confidence or visual handoff requested (action={action_kind}, conf={ak_conf:.2f})."
                break

            # 2b. Order inside a goal is part of its meaning: a click named AFTER a value that is still waiting to be
            #     typed must not run first (a form submitted before its last field is filled).
            if action_kind == "click_candidate" and selected_cand is not None and remaining_texts:
                redirect = self._typing_precedes_click(goal, cands, remaining_texts, text_map, selected_cand)
                if redirect is not None:
                    r_idx, r_cand, r_key, r_val = redirect
                    step_rec["redirected_from"] = f"click {selected_cand.get('label')!r}"
                    action_kind, selected_cand, cand_choice, cand_conf = "type_into_candidate", r_cand, str(r_idx), max(cand_conf, 0.9)
                    text_key_used, text_to_type = r_key, r_val
                    step_rec["action_kind"] = action_kind
                    step_rec["candidate"] = cand_choice

            # 2c. A pixel click on a text the OCR read must be on something the goal actually names: a misread or
            #     unrelated label ("Click AC" landing on "4") is refused instead of executed and then called done.
            if (
                action_kind == "click_candidate"
                and selected_cand is not None
                and selected_cand.get("source") == "ocr"
                and not self._ocr_click_has_affinity(goal, selected_cand)
            ):
                step_rec["outcome"] = "escalate_system2"
                trace.append(step_rec)
                final_status = "escalate_system2"
                stop_reason = (
                    f"The best readable control ({selected_cand.get('label')!r}, read by OCR) does not match any target the goal names "
                    f"({', '.join(repr(t) for t in self._goal_click_targets(goal)[:3])}); not clicking it. The target may be unreadable by OCR "
                    "(try cua_read_text on a region, or click it by coordinates)."
                )
                break

            # 3. Validate candidate
            if action_kind in ("click_candidate", "type_into_candidate"):
                if action_kind == "type_into_candidate" and selected_cand is not None and text_to_type is None:
                    step_rec["outcome"] = "escalate_system2"
                    trace.append(step_rec)
                    final_status = "escalate_system2"
                    stop_reason = (
                        f"No pending text input has label/key/clause affinity with {selected_cand.get('label') or selected_cand.get('role')!r}; "
                        "refusing to type into a field by elimination."
                    )
                    break
                if selected_cand is None or cand_conf < eff_min_conf:
                    step_rec["outcome"] = "escalate_system2"
                    trace.append(step_rec)
                    final_status = "escalate_system2"
                    stop_reason = f"Ambiguous candidate ({cand_choice}, conf={cand_conf:.2f})."
                    break
                step_rec["target_label"] = selected_cand.get("label") or selected_cand.get("role")

            # 3b. No-progress guard: the same control chosen a third time in a row is never a plan, even when the
            #     window keeps changing underneath (focus rings, suggestion lists, animations).
            streak_key = f"{action_kind}:{str((selected_cand or {}).get('label') or cand_choice).strip().lower()}"
            click_streak = (streak_key, click_streak[1] + 1) if click_streak[0] == streak_key else (streak_key, 1)
            if click_streak[1] >= 3 and action_kind in ("click_candidate", "type_into_candidate"):
                step_rec["outcome"] = "no_progress_stop"
                trace.append(step_rec)
                final_status = "escalate_system2"
                hint = ""
                if action_kind == "click_candidate" and str((selected_cand or {}).get("role") or "").lower() in TEXT_ONLY_ROLES:
                    hint = " The control is a text field: pass the text in text_inputs (or write it as Type \"...\" into \"<field label>\")."
                stop_reason = f"The same control ({streak_key.split(':', 1)[1]!r}) was chosen {click_streak[1]} times in a row without progress.{hint}"
                break

            # 4. Anti-loop guard (same state fingerprint + same action repeated)
            cand_sig = (
                selected_cand.get("ref")
                or selected_cand.get("element_token")
                or selected_cand.get("label")
                or cand_choice
                if selected_cand
                else cand_choice
            )
            sig = (obs["fingerprint"], f"{action_kind}:{cand_sig}")
            seen_state_actions[sig] = seen_state_actions.get(sig, 0) + 1
            if seen_state_actions[sig] >= 2:
                step_rec["outcome"] = "loop_guard_stop"
                trace.append(step_rec)
                final_status = "escalate_system2"
                stop_reason = "Anti-loop guard halted repeated no-op action on unchanged state."
                break

            # 5. Plan speculative multi-action batch when next targets are already visible!
            #    Only runs in hybrid/local-heuristic mode when step 1 used fast local-heuristic (<1ms).
            planned_batch: list[dict[str, Any]] = [
                {
                    "step_num": step_num,
                    "step_rec": step_rec,
                    "action_kind": action_kind,
                    "cand": selected_cand,
                    "cand_idx": int(cand_choice) if cand_choice.isdigit() else -1,
                    "text_key_used": text_key_used,
                    "text_to_type": text_to_type,
                    "bname": bname,
                    "dec": dec,
                    "dec_ms": dec_ms,
                    "pre_fp": obs["fingerprint"],
                }
            ]
            can_extend_batch = (
                eff_mode in ("hybrid", "local-heuristic")
                and bname == "local-heuristic"
                and obs["mode"] == "window"
                and selected_cand is not None
                and action_kind == "type_into_candidate"
                and text_to_type is not None
                # Only a step that cannot re-layout the window may be followed by further steps that
                # reuse this snapshot (plain AX text entry, no autocomplete). Toggles, selections,
                # tabs, popups and OCR/pixel targets always end the batch.
                and self._typing_is_layout_stable(selected_cand)
                and step_num < max_steps
            )
            if can_extend_batch:
                sim_rem = dict(remaining_texts)
                sim_hist = list(history_lines)
                sim_cands = [dict(c) for c in cands]
                used_indices = {planned_batch[0]["cand_idx"]}

                def _apply_sim(item: dict[str, Any]) -> None:
                    sc = item["cand"]
                    s_lbl = (sc.get("label") or sc.get("role") or str(item["cand_idx"])) if sc else item["action_kind"]
                    s_lbl_esc = escape_field(s_lbl)
                    s_role = str((sc or {}).get("role") or "").lower()
                    if item["action_kind"] == "type_into_candidate" or s_role in COMBOBOX_ROLES:
                        if item["text_key_used"] and item["text_key_used"] in sim_rem:
                            sim_rem.pop(item["text_key_used"], None)
                        sim_hist.append(f'step {item["step_num"]}: typed "{escape_field(item["text_to_type"])}" into "{s_lbl_esc}" (ok=True)')
                        if 0 <= item["cand_idx"] < len(sim_cands) and item["text_to_type"] is not None:
                            sim_cands[item["cand_idx"]]["value"] = str(item["text_to_type"]).strip()[:120]
                    else:
                        if item["text_key_used"] and item["text_key_used"] in sim_rem:
                            sim_rem.pop(item["text_key_used"], None)
                        sim_hist.append(f'step {item["step_num"]}: clicked "{s_lbl_esc}" via {item["action_kind"]} (ok=True)')
                        if 0 <= item["cand_idx"] < len(sim_cands) and s_role in CHECK_ROLES:
                            sim_cands[item["cand_idx"]]["checked"] = True

                _apply_sim(planned_batch[0])
                sim_obs = dict(obs)
                sim_obs["candidates"] = sim_cands
                while len(planned_batch) < 6 and (step_num + len(planned_batch) - 1) < max_steps:
                    sim_text, sim_qs = _build_state_and_questions(sim_obs, sim_rem, sim_hist)
                    t_bdec = time.perf_counter()
                    bdec = self.router.evaluate(
                        sim_text,
                        sim_qs,
                        backend_override="local-heuristic",
                        use_cache=False,
                    )
                    timer.decide_ms += (time.perf_counter() - t_bdec) * 1000.0
                    timer.decide_calls += 1
                    br = bdec.get("results") or {}
                    bak = br.get("action_kind") or {}
                    b_kind = str(bak.get("answer") or "")
                    b_ak_conf = float(bak.get("confidence") or 0.0)
                    bcc = br.get("candidate") or {}
                    b_choice = str(bcc.get("answer") or "NONE")
                    b_c_conf = float(bcc.get("confidence") or 0.0)
                    bgc = br.get("goal_complete") or {}
                    b_noul = float(bgc.get("noul") if bgc.get("noul") is not None else (bgc.get("distribution") or {}).get("yes", 0.0))
                    if b_noul >= done_noul or b_kind not in ("click_candidate", "type_into_candidate"):
                        break
                    if b_ak_conf < 0.78 or b_c_conf < 0.78 or not b_choice.isdigit():
                        break
                    b_idx = int(b_choice)
                    if b_idx >= len(cands) or b_idx in used_indices:
                        break
                    b_kind, b_ak_conf, b_cand, b_tk, b_tv = _disambiguate_and_resolve(
                        b_kind, bak, b_ak_conf, b_choice, b_c_conf, br, cands, sim_rem, 0.78
                    )
                    if b_cand is None:
                        break
                    if b_kind == "type_into_candidate" and b_tv is None:
                        break
                    # Later steps must be element-token targeted (never a pixel/OCR point from this snapshot).
                    if b_cand.get("source") != "ax" or not b_cand.get("element_token"):
                        break
                    next_snum = step_num + len(planned_batch)
                    b_dec_ms = int(bdec.get("latency_ms") or 0)
                    total_decider_ms += b_dec_ms
                    if bdec.get("bypassed"):
                        bypass_hits += 1
                    b_rec = {
                        "step": next_snum,
                        "backend": str(bdec.get("backend") or "local-heuristic"),
                        "model": bdec.get("model"),
                        "bypassed": bool(bdec.get("bypassed")),
                        "decider_ms": b_dec_ms,
                        "action_kind": b_kind,
                        "action_conf": round(b_ak_conf, 3),
                        "candidate": b_choice,
                        "candidate_conf": round(b_c_conf, 3),
                        "goal_complete_noul": round(b_noul, 3),
                        "target_label": b_cand.get("label") or b_cand.get("role"),
                        "batched": True,
                    }
                    b_item = {
                        "step_num": next_snum,
                        "step_rec": b_rec,
                        "action_kind": b_kind,
                        "cand": b_cand,
                        "cand_idx": b_idx,
                        "text_key_used": b_tk,
                        "text_to_type": b_tv,
                        "bname": str(bdec.get("backend") or "local-heuristic"),
                        "dec": bdec,
                        "dec_ms": b_dec_ms,
                        # What the window should look like just before THIS step (earlier typing applied):
                        # the final step's own effect is judged against it, not against the pre-batch state.
                        "pre_fp": state_fingerprint(obs["title"], sim_cands, obs["status_lines"]),
                    }
                    planned_batch.append(b_item)
                    used_indices.add(b_idx)
                    _apply_sim(b_item)
                    # Anything that can change the layout is the LAST step of a batch.
                    if not self._item_is_layout_stable(b_item):
                        break

            # 6. Execute GUI action (single or batched)
            if len(planned_batch) > 1 and obs["mode"] == "window":
                batch_results = self._execute_desktop_batch(exec_timed, params, obs, planned_batch, timer=timer)
            else:
                batch_results = []
                for item in planned_batch:
                    ex_r = self._execute_action(
                        exec_timed,
                        params,
                        obs,
                        item["action_kind"],
                        item["cand"],
                        text_to_type=item["text_to_type"],
                        timer=timer,
                    )
                    batch_results.append(ex_r)
                    if not ex_r.get("ok"):
                        break

            last_ex_res: dict[str, Any] = {}
            last_cand: dict[str, Any] | None = selected_cand
            batch_failed = False
            failed_res: dict[str, Any] = {}
            for item, ex_res in zip(planned_batch, batch_results):
                last_ex_res = ex_res
                last_cand = item["cand"]
                s_rec = item["step_rec"]
                s_rec["exec_ok"] = bool(ex_res.get("ok"))
                s_rec["route"] = ex_res.get("route")
                trace.append(s_rec)
                if first_dispatch_pre_fp is None:
                    first_dispatch_pre_fp = str(item.get("pre_fp") or obs["fingerprint"] or "")

                record_decision_event(
                    mode=self.router.mode,
                    backend=item["bname"],
                    model=str(item["dec"].get("model") or ""),
                    latency_ms=item["dec_ms"],
                    action=item["action_kind"],
                    ok=bool(ex_res.get("ok")),
                    bypassed=bool(item["dec"].get("bypassed")),
                    failover=bool(item["dec"].get("failover")),
                    app_class=obs.get("app_name") or "",
                )

                ic = item["cand"]
                label_desc = (ic.get("label") or ic.get("role") or str(item["cand_idx"])) if ic else item["action_kind"]
                label_esc = escape_field(label_desc)
                ic_role = str((ic or {}).get("role") or "").lower()
                is_text_or_select = (
                    item["action_kind"] == "type_into_candidate"
                    or (ic_role in COMBOBOX_ROLES and item["text_to_type"] is not None)
                    or ex_res.get("route") in ("browser_select", "browser_select_option", "ax_combobox_set_value", "ax_combobox_popup", "ax_combobox_type")
                )
                if is_text_or_select and ex_res.get("ok"):
                    if item["text_key_used"] and item["text_key_used"] in remaining_texts:
                        remaining_texts.pop(item["text_key_used"], None)
                    val_desc = item["text_to_type"] if item["text_to_type"] is not None else label_desc
                    history_lines.append(f'step {item["step_num"]}: typed "{escape_field(val_desc)}" into "{label_esc}" (ok=True)')
                    effects_ok += 1
                    last_effect_pre_fp = item.get("pre_fp") or obs["fingerprint"]
                    last_effect_pre_val = self._validation_signals(obs, list(text_map.values()))
                    last_effect_labels = [str((ic or {}).get("label") or "")]
                    if item["text_to_type"] is not None and ic is not None:
                        last_effect_typed.append((str(ic.get("label") or ""), str(item["text_to_type"])))
                else:
                    if item["text_key_used"] and item["text_key_used"] in remaining_texts and ex_res.get("ok"):
                        remaining_texts.pop(item["text_key_used"], None)
                    history_lines.append(f'step {item["step_num"]}: clicked "{label_esc}" via {item["action_kind"]} (ok={ex_res.get("ok")})')
                    if ex_res.get("ok") and item["action_kind"] in ("click_candidate", "press_return", "press_enter", "press_escape", "scroll_down", "scroll_up"):
                        effects_ok += 1
                        last_effect_pre_fp = item.get("pre_fp") or obs["fingerprint"]
                        last_effect_pre_val = self._validation_signals(obs, list(text_map.values()))
                        last_effect_labels = [str((ic or {}).get("label") or "")] + [lbl for lbl, _t in last_effect_typed]
                        last_effect_typed = []

                if not ex_res.get("ok"):
                    final_status = "action_error"
                    stop_reason = ex_res.get("error") or ex_res.get("detail") or "Action execution failed."
                    batch_failed = True
                    failed_res = ex_res
                    break

            step_num += max(0, len(batch_results) - 1)
            if batch_failed:
                # A batch that failed part-way with a known per-step outcome: everything before the failing step
                # is done and is NOT replayed; the failing step and the not-yet-executed ones are re-planned from a
                # fresh observation, once. Unknown outcomes (timeouts) and repeated failures stop honestly.
                if len(planned_batch) > 1 and failed_res.get("known_state") and not failed_res.get("uncertain") and batch_recoveries < 1:
                    batch_recoveries += 1
                    final_status = "max_steps_reached"
                    stop_reason = ""
                    prefetched_obs = None
                    continue
                break

            # 8. Reuse observation returned inline by run_steps(observe=...) or adaptive settle!
            inline_obs_state = last_ex_res.get("observed_state")
            if isinstance(inline_obs_state, dict) and obs["mode"] == "window" and use_ocr != "always":
                win_key = (str(params.get("sandbox") or "main"), int(params["pid"]), int(params["window_id"]))
                prefetched_obs = self._obs_from_window_state(inline_obs_state, win_key, goal, extra_text, max_cands)
            else:
                settle_obs = self._adaptive_wait_for_change(
                    exec_timed,
                    params,
                    obs["fingerprint"],
                    goal=goal,
                    extra_text=extra_text,
                    max_ms=settle_max_ms,
                    poll_ms=settle_poll_ms,
                    route_used=str(last_ex_res.get("route") or ""),
                    cand_source=str((last_cand or {}).get("source") or ""),
                    timer=timer,
                )
                # Adaptive settle polls with use_ocr="never": do not drop OCR on the next step when use_ocr="always".
                prefetched_obs = None if (use_ocr == "always" and obs["mode"] == "window") else settle_obs
            last_item = planned_batch[min(len(batch_results), len(planned_batch)) - 1] if batch_results else None
            if (
                last_item is not None
                and last_item["action_kind"] == "type_into_candidate"
                and str(last_ex_res.get("route") or "") in self._KEYSTROKE_TYPE_ROUTES
                and typed_retries < 3
            ):
                prefetched_obs, n_retyped = self._verify_typed_text(
                    exec_timed, params, obs, prefetched_obs, last_item,
                    goal=goal, extra_text=extra_text, use_ocr=use_ocr, timer=timer,
                )
                if n_retyped:
                    typed_retries += n_retyped
                    last_item["step_rec"]["typed_retry"] = True

        shot_img = self._take_final_screenshot(exec_timed, params, timer=timer) if (want_final_shot or final_status != "completed") else None
        final_img = shot_img if want_final_shot else None
        summary = {
            "status": final_status,
            "reason": stop_reason,
            "steps_executed": len(trace),
            "decider_mode": decider_override or self.router.mode,
            "backends_used": backends_used,
            "bypass_hits": bypass_hits,
            "total_decider_ms": total_decider_ms,
            "total_ocr_ms": total_ocr_ms,
            "elapsed_ms": round((time.perf_counter() - t_start) * 1000),
            "timings": timer.to_dict(),
            "trace": trace,
        }
        if completion_note:
            summary["completion"] = completion_note
        if typed_retries:
            summary["typed_retries"] = typed_retries
        if implicit_texts:
            summary["implicit_text_inputs"] = sorted(implicit_texts)
        if overlays_dismissed:
            summary["overlays_dismissed"] = overlays_dismissed
        opened: list[dict[str, Any]] = []
        if track_windows:
            try:
                opened, closed = realwork.diff_windows(windows_before, realwork.list_pid_windows(exec_timed, win_route, int(params["pid"])))
                if opened:
                    summary["windows_opened"] = opened
                if closed:
                    summary["windows_closed"] = closed
            except Exception:
                pass
        if files_before:
            reports: list[dict[str, Any]] = []
            for wd, snap in files_before.items():
                try:
                    reports.append(realwork.files_report(wd, snap))
                except (ValueError, OSError) as exc:
                    files_error = f"{wd}: {exc}"
            if reports:
                summary["files_changed"] = reports[0] if len(reports) == 1 else reports
        if files_error:
            summary["files_changed_error"] = files_error
        if final_status != "completed":
            try:
                expected_clause = None
                if fr_obs is not None:
                    st_text, _q = _build_state_and_questions(fr_obs, remaining_texts, history_lines)
                    expected_clause = self._current_substep(_split_goal_clauses(goal), _parse_serialized_state(st_text))
                summary["failure_report"] = realwork.build_failure_report(
                    status=final_status,
                    reason=stop_reason,
                    goal=goal,
                    trace=trace,
                    obs=fr_obs,
                    results=fr_results,
                    expected_clause=expected_clause,
                    new_errors=list((completion_note or {}).get("new_errors") or []),
                    screenshot_path=realwork.save_failure_screenshot(shot_img),
                    pending_texts=remaining_texts,
                    windows_opened=opened,
                )
            except Exception as exc:  # the report is advice; it must never turn a result into a crash
                summary["failure_report"] = {"outcome": final_status, "reason": stop_reason, "note": f"report unavailable: {exc}"}
        return summary, final_img
