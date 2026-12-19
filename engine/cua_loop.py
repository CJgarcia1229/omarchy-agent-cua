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
from typing import Any, Callable

from .config import load_config
from .decision_models import DecisionError, DecisionRouter, _clause_already_satisfied, _parse_serialized_state, _split_goal_clauses
from .perception import (
    extract_markdown_widget_roles,
    extract_png_from_mcp_result,
    format_candidate_line,
    ocr_png_phrases,
    parse_ax_elements,
    parse_browser_refs,
    rank_and_cap,
    state_fingerprint,
    warm_ocr_engine,
)
from .telemetry import record_decision_event

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]

COMBOBOX_ROLES = {"combobox", "combo box", "select", "listbox"}
TEXT_ONLY_ROLES = {"text", "text box", "entry", "password text", "spin button", "searchbox", "textbox"}
CHECK_ROLES = {"check box", "checkbox", "toggle button", "switch", "radio button"}
TAB_ROLES = {"page tab", "tab"}
BUTTON_ROLES = {"push button", "button", "link", "menu item"}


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
        self._ax_degraded_windows: set[tuple[str, int, int]] = set()
        self._win_meta: dict[tuple[str, int, int], tuple[str, str]] = {}
        self._last_ocr_hash: dict[tuple[str, int, int], str] = {}
        warm_ocr_engine()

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

    @classmethod
    def _resolve_text_for_candidate(
        cls,
        cand: dict[str, Any] | None,
        remaining_texts: dict[str, str],
        text_map: dict[str, str],
        goal: str,
        text_key_hint: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Match the best pending text_inputs (key, value) to a target textbox or combobox."""
        label_low = str((cand or {}).get("label") or "").strip().lower()
        label_toks = {w for w in re.findall(r"[a-z0-9]{2,}", label_low)}
        clauses = _split_goal_clauses(goal) if goal else []

        if remaining_texts:
            if len(remaining_texts) == 1:
                k, v = next(iter(remaining_texts.items()))
                return k, v
            best_k: str | None = None
            best_score = -1.0
            for k, v in remaining_texts.items():
                k_low = k.lower().replace("_", " ").replace("-", " ")
                k_toks = {w for w in re.findall(r"[a-z0-9]{2,}", k_low)}
                v_low = v.lower()
                sc = 0.0
                if label_low and (label_low == k_low or k_low in label_low or label_low in k_low):
                    sc += 8.0
                if label_toks and k_toks:
                    sc += len(label_toks & k_toks) * 4.0
                for cl in clauses:
                    cl_low = cl.lower()
                    has_val = (v_low and v_low in cl_low) or (k_low and k_low in cl_low)
                    has_lbl = bool(label_low and label_low in cl_low)
                    if not has_lbl and label_toks:
                        has_lbl = len(label_toks & set(re.findall(r"[a-z0-9]{2,}", cl_low))) >= max(1, len(label_toks))
                    if has_val and has_lbl:
                        sc += 12.0
                        break
                if text_key_hint and k == text_key_hint:
                    sc += 3.5
                if sc > best_score:
                    best_score = sc
                    best_k = k
            if best_k is not None:
                return best_k, remaining_texts[best_k]

        # If no remaining_texts match (e.g. combobox option specified only in goal text), extract from goal clause
        if label_low and clauses:
            for cl in clauses:
                cl_low = cl.lower()
                if label_low in cl_low:
                    for q in cls._quoted_phrases(cl):
                        if q.strip().lower() != label_low:
                            return None, q.strip()
        if text_map and text_key_hint in text_map:
            return text_key_hint, text_map[text_key_hint]
        if text_map:
            k, v = next(iter(text_map.items()))
            return k, v
        return None, None

    @staticmethod
    def _is_non_navigating_step(action_kind: str, cand: dict[str, Any] | None, goal: str) -> bool:
        """Return True when executing this step mutates a control in-place without switching screens/tabs."""
        if action_kind == "type_into_candidate":
            return True
        if action_kind != "click_candidate" or not cand:
            return False
        role = str(cand.get("role") or "").lower()
        if role in COMBOBOX_ROLES or role in CHECK_ROLES or role == "option":
            return True
        if cand.get("source") == "ocr":
            lbl = str(cand.get("label") or "").strip().lower()
            if lbl:
                for cl in _split_goal_clauses(goal):
                    cl_low = cl.strip().lower()
                    if lbl in cl_low and re.match(r"^(?:check|uncheck|toggle|enable|disable|tick|select)\b", cl_low):
                        return True
        return False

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
        skip_ax = win_key in self._ax_degraded_windows and use_ocr != "never"
        title, app_name = self._win_meta.get(win_key, ("", ""))
        degraded = skip_ax
        cands: list[dict[str, Any]] = []
        status_lines: list[str] = []
        md_widget_roles: dict[str, str] = {}

        if not skip_ax:
            t_ax = time.perf_counter()
            res = exec_tool(
                "get_window_state",
                {
                    **route,
                    "pid": int(pid),
                    "window_id": int(window_id),
                    "tree_format": "both",
                    "include_screenshot": False,
                    "max_elements": 250,
                    "timeout_ms": 120,
                },
            )
            if timer is not None and not count_as_settle:
                timer.ax_ms += (time.perf_counter() - t_ax) * 1000.0
                timer.ax_calls += 1
            if res.get("isError"):
                raise DecisionError(f"get_window_state failed: {self._err_text(res)}")
            st = res.get("structuredContent") or {}
            # If a large app truncated at 120ms, retry once with a larger budget
            if st.get("truncated") and st.get("elements_complete") is False:
                t_ax2 = time.perf_counter()
                res2 = exec_tool(
                    "get_window_state",
                    {
                        **route,
                        "pid": int(pid),
                        "window_id": int(window_id),
                        "tree_format": "both",
                        "include_screenshot": False,
                        "max_elements": 250,
                        "timeout_ms": 1500,
                    },
                )
                if timer is not None and not count_as_settle:
                    timer.ax_ms += (time.perf_counter() - t_ax2) * 1000.0
                    timer.ax_calls += 1
                if not res2.get("isError"):
                    st = res2.get("structuredContent") or st
            title = str(st.get("window_title") or title)
            app_name = str(st.get("app_name") or app_name)
            snapshot_id = st.get("snapshot_id")
            self._win_meta[win_key] = (title, app_name)
            degraded = bool(st.get("degraded"))
            cands, status_lines = parse_ax_elements(st)
            md_widget_roles = extract_markdown_widget_roles(st.get("tree_markdown"))
            if degraded or len(cands) == 0:
                self._ax_degraded_windows.add(win_key)

        need_ocr = skip_ax or use_ocr == "always" or (use_ocr == "auto" and (degraded or len(cands) < 2))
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
                                self._last_ocr_hash[win_key] = hashlib.sha1(png2).hexdigest()
                                t_ocr2 = time.perf_counter()
                                ocr_cands, ms2 = ocr_png_phrases(png2, sw, sh, cache_key=win_key)
                                if timer is not None:
                                    timer.ocr_ms += (time.perf_counter() - t_ocr2) * 1000.0
                                    timer.ocr_calls += 1
                                ocr_ms += ms2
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
        }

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
        use_ax = win_key not in self._ax_degraded_windows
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

        # Offscreen Wayland stale-frame guard: if tree_markdown lists a non-actionable widget
        # (e.g. checkbox "Include Metadata") that is NOT yet visible in the captured OCR frame,
        # the compositor hadn't committed the newly painted tab yet — wait 45ms and capture once more.
        if wake_frame and md_widget_roles:
            ocr_blob = " ".join(oc["label"].lower() for oc in ocr_cands)
            missing_expected = any(lbl not in ocr_blob for lbl in md_widget_roles.keys())
            if missing_expected:
                time.sleep(0.045)
                if timer is not None:
                    timer.settle_sleep_ms += 45.0
                t_s3 = time.perf_counter()
                shot_res3 = exec_tool("get_window_state", shot_args)
                if timer is not None:
                    timer.shot_ms += (time.perf_counter() - t_s3) * 1000.0
                    timer.shot_calls += 1
                if not shot_res3.get("isError"):
                    shot_st3 = shot_res3.get("structuredContent") or {}
                    png3 = extract_png_from_mcp_result(shot_res3)
                    if png3:
                        shot_st = shot_st3
                        sw = shot_st3.get("screenshot_width") or sw
                        sh = shot_st3.get("screenshot_height") or sh
                        obs["screenshot_width"] = sw
                        obs["screenshot_height"] = sh
                        obs["capture_id"] = shot_st3.get("capture_id") or obs["capture_id"]
                        if shot_st3.get("snapshot_id"):
                            obs["snapshot_id"] = shot_st3.get("snapshot_id")
                        self._last_ocr_hash[win_key] = hashlib.sha1(png3).hexdigest()
                        t_ocr3 = time.perf_counter()
                        ocr_cands, ms3 = ocr_png_phrases(png3, sw, sh, cache_key=win_key)
                        if timer is not None:
                            timer.ocr_ms += (time.perf_counter() - t_ocr3) * 1000.0
                            timer.ocr_calls += 1
                        ocr_ms += ms3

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
        if route_used in ("ax_set_value", "browser_trusted", "browser_dom_event", "browser_type", "browser_select", "browser_select_option"):
            return None
        if max_ms <= 0:
            return None
        if not (params.get("pid") and params.get("window_id")):
            return None

        win_key = (str(params.get("sandbox") or "main"), int(params["pid"]), int(params["window_id"]))
        if win_key in self._ax_degraded_windows or cand_source == "ocr":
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
        return {"ok": not rs.get("isError"), "route": "ax_combobox_type", "detail": self._err_text(rs)}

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
                    if not res.get("isError"):
                        return {"ok": True, "route": "run_steps_pixel_click", "detail": self._err_text(res)}
                    res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
                    if not res.get("isError"):
                        return {"ok": True, "route": "pixel_click", "detail": self._err_text(res)}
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
                    if not rs.get("isError"):
                        obs_state = ((rs.get("structuredContent") or {}).get("observation") or {}).get("state")
                        return {
                            "ok": True,
                            "route": "run_steps_ax_tab",
                            "detail": self._err_text(rs),
                            "observed_state": obs_state if isinstance(obs_state, dict) else None,
                        }
                res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "element_token": cand["element_token"]})
                if not res.get("isError"):
                    return {"ok": True, "route": "ax_token", "detail": self._err_text(res)}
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
                if not res.get("isError"):
                    return {"ok": True, "route": "run_steps_pixel_click", "detail": self._err_text(res)}
                res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
                return {"ok": not res.get("isError"), "route": "pixel_click", "detail": self._err_text(res)}
            return {"ok": False, "error": "Candidate has neither valid element_token nor pixel coordinates."}

        if action_kind == "click_candidate":
            return do_click_cand(prefer_pixel=False)

        if action_kind == "type_into_candidate":
            if text_to_type is None:
                return {"ok": False, "error": "No text_inputs value available to type."}
            # 1. Direct AT-SPI EditableText set_value (~10ms, zero focus ambiguity!)
            if cand.get("element_token") and cand.get("source") == "ax":
                sv = exec_tool("set_value", {**route, "pid": pid, "element_token": cand["element_token"], "value": text_to_type})
                if not sv.get("isError"):
                    return {"ok": True, "route": "ax_set_value", "detail": self._err_text(sv)}
            # 2. Fallback: single run_steps call with pixel-targeted type_text (avoids 2x post-action AT-SPI walks!)
            pt = self._resolve_candidate_px(exec_tool, params, obs, cand, timer=timer)
            if pt is not None:
                if cand.get("value"):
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
                if not rs.get("isError"):
                    return {"ok": True, "route": "run_steps_type", "detail": self._err_text(rs)}
            else:
                cr = do_click_cand(prefer_pixel=False)
                if not cr["ok"]:
                    return cr
            if cand.get("value"):
                exec_tool("hotkey", {**route, "pid": pid, "window_id": wid, "keys": ["ctrl", "a"]})
                exec_tool("press_key", {**route, "pid": pid, "window_id": wid, "key": "backspace"})
            tr = exec_tool("type_text", {**route, "pid": pid, "window_id": wid, "text": text_to_type})
            return {"ok": not tr.get("isError"), "route": "click_then_type", "detail": self._err_text(tr)}

        return {"ok": False, "error": f"Unsupported action_kind: {action_kind}"}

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
        Execute a multi-step desktop batch using minimal cua-driver run_steps calls.
        Contiguous run_steps-compatible steps are collapsed into ONE run_steps MCP call;
        any direct-only step (like a Tier-1 AT-SPI button click) runs cleanly in order.
        """
        route = self._base_route(params)
        pid = int(params["pid"])
        wid = int(params["window_id"])
        delivery = self._run_steps_delivery(params)
        results: list[dict[str, Any]] = []
        pending_steps: list[dict[str, Any]] = []
        pending_items: list[dict[str, Any]] = []
        pending_meta: list[str] = []

        def flush_pending() -> bool:
            nonlocal pending_steps, pending_items, pending_meta
            if not pending_steps:
                return True
            t_disp = time.perf_counter()
            rs = exec_tool(
                "run_steps",
                {
                    **route,
                    "pid": pid,
                    "window_id": wid,
                    "delivery_mode": delivery,
                    "steps": pending_steps,
                },
            )
            if timer is not None:
                timer.dispatch_ms += (time.perf_counter() - t_disp) * 1000.0
                timer.dispatch_calls += 1
            if not rs.get("isError"):
                detail = self._err_text(rs)
                for rt in pending_meta:
                    results.append({"ok": True, "route": rt, "detail": detail})
                pending_steps = []
                pending_items = []
                pending_meta = []
                return True
            # Graceful fallback: execute steps individually if run_steps is unsupported or refused
            fallback_items = list(pending_items)
            pending_steps = []
            pending_items = []
            pending_meta = []
            for fb_item in fallback_items:
                ex_fb = self._execute_action(
                    exec_tool,
                    params,
                    obs,
                    fb_item["action_kind"],
                    fb_item["cand"],
                    text_to_type=fb_item["text_to_type"],
                    timer=timer,
                )
                results.append(ex_fb)
                if not ex_fb.get("ok"):
                    return False
            return True

        for item in planned:
            rs_items, rt_label = self._build_run_steps_item(
                exec_tool,
                params,
                obs,
                item["action_kind"],
                item["cand"],
                item["text_to_type"],
                timer=timer,
            )
            if rs_items is not None:
                pending_steps.extend(rs_items)
                pending_items.append(item)
                pending_meta.append(rt_label)
            else:
                if not flush_pending():
                    break
                ex_res = self._execute_action(
                    exec_tool,
                    params,
                    obs,
                    item["action_kind"],
                    item["cand"],
                    text_to_type=item["text_to_type"],
                    timer=timer,
                )
                results.append(ex_res)
                if not ex_res.get("ok"):
                    break
        flush_pending()
        return results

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
            f'Goal: Locate "{target}"',
            f'Window: "{obs["title"]}" ({obs["app_name"]})',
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
                    f'Goal: Locate "{target}"',
                    f'Window: "{obs["title"]}" ({obs["app_name"]})',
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
            sl = [f'Window: "{o["title"]}" ({o["app_name"]})']
            if o["status_lines"]:
                sl.append("Status: " + " | ".join(o["status_lines"][:20]))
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
        settle_max_ms = int(params.get("step_delay_ms") or ex_cfg.get("adaptive_settle_max_ms") or 220)
        settle_poll_ms = int(ex_cfg.get("adaptive_settle_poll_ms") or 35)

        raw_texts = params.get("text_inputs")
        text_map: dict[str, str] = {}
        if isinstance(raw_texts, dict):
            text_map = {str(k): str(v) for k, v in raw_texts.items()}
        elif isinstance(raw_texts, list):
            text_map = {f"text_{i}": str(v) for i, v in enumerate(raw_texts)}
        elif isinstance(raw_texts, str) and raw_texts:
            text_map = {"text_0": raw_texts}
        remaining_texts = dict(text_map)
        extra_text = " ".join(list(text_map.keys()) + list(text_map.values()))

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

        def _build_state_and_questions(
            cur_obs: dict[str, Any],
            cur_rem: dict[str, str],
            cur_hist: list[str],
        ) -> tuple[str, dict[str, dict[str, Any]]]:
            cur_cands = cur_obs["candidates"]
            sl = [
                f"Goal: {goal}",
                f'Window: "{cur_obs["title"]}" ({cur_obs["app_name"]})',
            ]
            if cur_rem:
                kv = " ".join(f'{k}="{v}"' for k, v in cur_rem.items())
                sl.append(f"Pending Text Inputs: {kv}")
            if cur_obs["status_lines"]:
                sl.append("Status: " + " | ".join(cur_obs["status_lines"][:20]))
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
                parsed_cur = _parse_serialized_state("\n".join(sl))
                hist_ok_low = " ".join(h.lower() for h in cur_hist if "ok=true" in h.lower())
                for cl in clauses:
                    if _clause_already_satisfied(cl, parsed_cur):
                        continue
                    # Also treat click/check/toggle clauses as done if history already clicked their quoted label cleanly
                    cl_quotes = [q.strip().lower() for q in self._quoted_phrases(cl) if len(q.strip()) >= 2]
                    if cl_quotes and any(f'clicked "{q}"' in hist_ok_low for q in cl_quotes):
                        continue
                    sl.insert(1, f"Current Sub-step: {cl}")
                    break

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
                    tk_used, text_val = self._resolve_text_for_candidate(sel_c, cur_rem, text_map, goal, text_key_hint=tk_hint)
                # Direct click on an HTML <option> consumes matching remaining text key if any
                elif s_role == "option" and sel_c.get("label"):
                    lbl_low = str(sel_c["label"]).strip().lower()
                    for rk, rv in cur_rem.items():
                        if rv.strip().lower() == lbl_low:
                            tk_used, text_val = rk, rv
                            break
                # Promote wasteful "click unfocused textbox" directly into type_into_candidate when pending input matches
                elif action_kind == "click_candidate" and s_role in TEXT_ONLY_ROLES and cur_rem:
                    cand_tk, cand_tv = self._resolve_text_for_candidate(sel_c, cur_rem, text_map, goal, text_key_hint=tk_hint)
                    if cand_tv is not None and str(sel_c.get("value") or "").strip().lower() != cand_tv.strip().lower():
                        action_kind = "type_into_candidate"
                        tk_used, text_val = cand_tk, cand_tv
                elif action_kind == "type_into_candidate":
                    tk_used, text_val = self._resolve_text_for_candidate(sel_c, cur_rem, text_map, goal, text_key_hint=tk_hint)

            return action_kind, ak_conf, sel_c, tk_used, text_val

        eff_mode = (decider_override or self.router.mode).strip().lower()
        max_cands = int(ex_cfg.get("max_candidates") or 28)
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
                step_rec["outcome"] = "completed"
                trace.append(step_rec)
                record_decision_event(
                    mode=self.router.mode,
                    backend=bname,
                    model=str(dec.get("model") or ""),
                    latency_ms=dec_ms,
                    action="done",
                    ok=True,
                    bypassed=bool(dec.get("bypassed")),
                    failover=bool(dec.get("failover")),
                    app_class=obs.get("app_name") or "",
                )
                final_status = "completed"
                stop_reason = f"Goal satisfied (noul={g_noul:.2f}, action={action_kind})."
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
            # Note: on GTK4 after switching to Export tab, Jev may pick text box while CheckButton "Include Metadata"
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

            # 3. Validate candidate
            if action_kind in ("click_candidate", "type_into_candidate"):
                if selected_cand is None or cand_conf < eff_min_conf:
                    step_rec["outcome"] = "escalate_system2"
                    trace.append(step_rec)
                    final_status = "escalate_system2"
                    stop_reason = f"Ambiguous candidate ({cand_choice}, conf={cand_conf:.2f})."
                    break
                step_rec["target_label"] = selected_cand.get("label") or selected_cand.get("role")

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
                }
            ]
            can_extend_batch = (
                eff_mode in ("hybrid", "local-heuristic")
                and bname == "local-heuristic"
                and selected_cand is not None
                and action_kind in ("click_candidate", "type_into_candidate")
                and self._is_non_navigating_step(action_kind, selected_cand, goal)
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
                    s_role = str((sc or {}).get("role") or "").lower()
                    if item["action_kind"] == "type_into_candidate" or s_role in COMBOBOX_ROLES:
                        if item["text_key_used"] and item["text_key_used"] in sim_rem:
                            sim_rem.pop(item["text_key_used"], None)
                        sim_hist.append(f'step {item["step_num"]}: typed "{item["text_to_type"]}" into "{s_lbl}" (ok=True)')
                        if 0 <= item["cand_idx"] < len(sim_cands) and item["text_to_type"] is not None:
                            sim_cands[item["cand_idx"]]["value"] = item["text_to_type"]
                    else:
                        if item["text_key_used"] and item["text_key_used"] in sim_rem:
                            sim_rem.pop(item["text_key_used"], None)
                        sim_hist.append(f'step {item["step_num"]}: clicked "{s_lbl}" via {item["action_kind"]} (ok=True)')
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
                    b_role = str(b_cand.get("role") or "").lower()
                    if b_role in TAB_ROLES:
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
                    }
                    planned_batch.append(b_item)
                    used_indices.add(b_idx)
                    _apply_sim(b_item)
                    # Terminal navigating/submit actions end the batch cleanly
                    if not self._is_non_navigating_step(b_kind, b_cand, goal):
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
            for item, ex_res in zip(planned_batch, batch_results):
                last_ex_res = ex_res
                last_cand = item["cand"]
                s_rec = item["step_rec"]
                s_rec["exec_ok"] = bool(ex_res.get("ok"))
                s_rec["route"] = ex_res.get("route")
                trace.append(s_rec)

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
                    history_lines.append(f'step {item["step_num"]}: typed "{val_desc}" into "{label_desc}" (ok=True)')
                else:
                    if item["text_key_used"] and item["text_key_used"] in remaining_texts and ex_res.get("ok"):
                        remaining_texts.pop(item["text_key_used"], None)
                    history_lines.append(f'step {item["step_num"]}: clicked "{label_desc}" via {item["action_kind"]} (ok={ex_res.get("ok")})')

                if not ex_res.get("ok"):
                    final_status = "action_error"
                    stop_reason = ex_res.get("error") or ex_res.get("detail") or "Action execution failed."
                    batch_failed = True
                    break

            step_num += len(batch_results) - 1
            if batch_failed:
                break

            # 7. Zero-reobserve fast-done check (hybrid / local-heuristic): if EVERY ordered
            #    clause in Goal has now executed cleanly and no pending text inputs remain,
            #    finish immediately instead of burning another screenshot/OCR cycle just to say "done"!
            if eff_mode in ("hybrid", "local-heuristic") and not remaining_texts:
                clauses = _split_goal_clauses(goal)
                if clauses:
                    pseudo_state = f"Goal: {goal}\nStep History:\n" + "\n".join(f"- {h}" for h in history_lines[-8:])
                    parsed_after = _parse_serialized_state(pseudo_state)
                    if all(_clause_already_satisfied(cl, parsed_after) for cl in clauses):
                        # Browser CDP mutations are synchronous; native apps get a brief 20ms commit floor
                        if obs["mode"] == "window":
                            time.sleep(0.02)
                            timer.settle_sleep_ms += 20.0
                            timer.settle_ms += 20.0
                        final_status = "completed"
                        stop_reason = f"All {len(clauses)} goal step(s) executed cleanly (fast-done)."
                        break

            # 8. Reuse observation returned inline by run_steps(observe=...) or adaptive settle!
            inline_obs_state = last_ex_res.get("observed_state")
            if isinstance(inline_obs_state, dict) and obs["mode"] == "window":
                win_key = (str(params.get("sandbox") or "main"), int(params["pid"]), int(params["window_id"]))
                prefetched_obs = self._obs_from_window_state(inline_obs_state, win_key, goal, extra_text, max_cands)
            else:
                prefetched_obs = self._adaptive_wait_for_change(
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

        final_img = self._take_final_screenshot(exec_timed, params, timer=timer) if want_final_shot else None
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
        return summary, final_img
