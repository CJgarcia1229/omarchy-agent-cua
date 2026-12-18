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

import json
import time
from typing import Any, Callable

from .config import load_config
from .decision_models import DecisionError, DecisionRouter
from .perception import (
    extract_png_from_mcp_result,
    format_candidate_line,
    ocr_png_phrases,
    parse_ax_elements,
    parse_browser_refs,
    rank_and_cap,
    state_fingerprint,
)
from .telemetry import record_decision_event

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]


class SystemOneEngine:
    """Executes fast System-1 act / locate / verify loops using any pluggable DecisionRouter."""

    def __init__(self, router: DecisionRouter | None = None):
        self.router = router or DecisionRouter()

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

    def _observe(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        goal: str,
        extra_text: str = "",
        use_ocr: str = "auto",
    ) -> dict[str, Any]:
        cfg = load_config()
        max_cands = int((cfg.get("execution") or {}).get("max_candidates") or 28)
        route = self._base_route(params)
        ocr_ms = 0
        capture_id = None
        sw = sh = None

        # Browser CDP mode
        if params.get("target_id") and params.get("tab_id"):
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
            }

        pid = params.get("pid")
        window_id = params.get("window_id")
        if not pid or not window_id:
            raise DecisionError("Provide either (pid + window_id) or (target_id + tab_id).")

        res = exec_tool(
            "get_window_state",
            {
                **route,
                "pid": int(pid),
                "window_id": int(window_id),
                "tree_format": "elements",
                "include_screenshot": False,
                "max_elements": 250,
            },
        )
        if res.get("isError"):
            raise DecisionError(f"get_window_state failed: {self._err_text(res)}")
        st = res.get("structuredContent") or {}
        title = str(st.get("window_title") or "")
        app_name = str(st.get("app_name") or "")
        degraded = bool(st.get("degraded"))
        cands, status_lines = parse_ax_elements(st)

        need_ocr = use_ocr == "always" or (use_ocr == "auto" and (degraded or len(cands) < 2))
        screenshot_ready = False
        if need_ocr:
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
            if not shot_res.get("isError"):
                shot_st = shot_res.get("structuredContent") or {}
                sw = shot_st.get("screenshot_width")
                sh = shot_st.get("screenshot_height")
                capture_id = shot_st.get("capture_id")
                png = extract_png_from_mcp_result(shot_res)
                if png:
                    screenshot_ready = True
                    ocr_cands, ocr_ms = ocr_png_phrases(png, sw, sh)
                    # Offscreen Wayland first-frame wake: if a freshly launched hidden-workspace
                    # canvas hadn't painted before capture #1, grab 1 settled frame ~80ms later.
                    if not ocr_cands:
                        time.sleep(0.08)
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
                        if not shot_res2.get("isError"):
                            shot_st2 = shot_res2.get("structuredContent") or {}
                            sw = shot_st2.get("screenshot_width") or sw
                            sh = shot_st2.get("screenshot_height") or sh
                            png2 = extract_png_from_mcp_result(shot_res2)
                            if png2:
                                ocr_cands, ms2 = ocr_png_phrases(png2, sw, sh)
                                ocr_ms += ms2
                    seen_labels = {(c["label"].lower(), c.get("role")) for c in cands if c.get("label")}
                    for oc in ocr_cands:
                        if oc["label"] not in status_lines and len(status_lines) < 30:
                            status_lines.append(oc["label"])
                        if (oc["label"].lower(), "push button") not in seen_labels and (oc["label"].lower(), "button") not in seen_labels:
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
        }

    def _ensure_screenshot_context(self, exec_tool: ToolExecutor, params: dict[str, Any], obs: dict[str, Any]) -> None:
        if obs.get("screenshot_ready"):
            return
        route = self._base_route(params)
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
        if not shot_res.get("isError"):
            st = shot_res.get("structuredContent") or {}
            obs["screenshot_ready"] = True
            obs["screenshot_width"] = st.get("screenshot_width")
            obs["screenshot_height"] = st.get("screenshot_height")
            obs["capture_id"] = st.get("capture_id")

    def _take_final_screenshot(self, exec_tool: ToolExecutor, params: dict[str, Any]) -> dict[str, Any] | None:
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
            time.sleep(0.05)
            res = exec_tool("get_window_state", shot_args)
        else:
            return None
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
    ) -> None:
        """
        Micro-latency adaptive settle: for fast AT-SPI/browser windows, return the
        instant the state fingerprint changes instead of sleeping a full fixed delay.
        """
        if max_ms <= 0:
            return
        if not (params.get("pid") and params.get("window_id")):
            time.sleep(min(max_ms, 90) / 1000.0)
            return
        deadline = time.perf_counter() + (max_ms / 1000.0)
        step_sleep = max(0.02, min(poll_ms / 1000.0, 0.06))
        time.sleep(step_sleep)
        while time.perf_counter() < deadline:
            try:
                probe = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr="never")
                if probe["fingerprint"] != prev_fp:
                    return
            except Exception:
                return
            time.sleep(step_sleep)

    def _execute_action(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        obs: dict[str, Any],
        action_kind: str,
        cand: dict[str, Any] | None,
        text_to_type: str | None = None,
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
                self._ensure_screenshot_context(exec_tool, params, obs)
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

        # Browser CDP actions
        if mode == "browser":
            ref = cand["ref"]
            if action_kind == "click_candidate":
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
                        "replace": True,
                    },
                )
                return {"ok": not res.get("isError"), "route": "browser_type", "detail": self._err_text(res)}

        pid = int(params["pid"])
        wid = int(params["window_id"])

        def resolved_px() -> tuple[int, int] | None:
            if cand.get("source") == "ocr" and cand.get("cx") is not None and cand.get("cy") is not None:
                return int(cand["cx"]), int(cand["cy"])
            if cand.get("lx") is not None and cand.get("ly") is not None:
                self._ensure_screenshot_context(exec_tool, params, obs)
                sw = obs.get("screenshot_width")
                ww = cand.get("win_w") or 0
                scale = (float(sw) / float(ww)) if (sw and ww > 0) else 1.0
                return int(round(cand["lx"] * scale)), int(round(cand["ly"] * scale))
            if cand.get("cx") is not None and cand.get("cy") is not None:
                self._ensure_screenshot_context(exec_tool, params, obs)
                return int(cand["cx"]), int(cand["cy"])
            return None

        def do_click_cand(prefer_pixel: bool = False) -> dict[str, Any]:
            if prefer_pixel:
                pt = resolved_px()
                if pt is not None:
                    res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
                    if not res.get("isError"):
                        return {"ok": True, "route": "pixel_click", "detail": self._err_text(res)}
            if cand.get("element_token") and cand.get("source") == "ax":
                res = exec_tool("click", {**route, "pid": pid, "window_id": wid, "element_token": cand["element_token"]})
                if not res.get("isError"):
                    return {"ok": True, "route": "ax_token", "detail": self._err_text(res)}
            pt = resolved_px()
            if pt is not None:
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
            # 2. Fallback: pixel click focus + type_text (Qt6/Electron/XWayland/OCR)
            pt = resolved_px()
            if pt is not None:
                cr = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": pt[0], "y": pt[1]})
                if cr.get("isError"):
                    return {"ok": False, "route": "pixel_focus", "detail": self._err_text(cr)}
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

        def _run_verify_pass(ocr_mode: str):
            o = self._observe(exec_tool, params, goal=condition, use_ocr=ocr_mode)
            sl = [f'Window: "{o["title"]}" ({o["app_name"]})']
            if o["status_lines"]:
                sl.append("Status: " + " | ".join(o["status_lines"][:20]))
            sl.append("Candidates:")
            for i, c in enumerate(o["candidates"]):
                sl.append(format_candidate_line(i, c))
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
            vv = (r.get("results") or {}).get("verified") or {}
            a = bool(vv.get("answer"))
            cf = float(vv.get("confidence") or 0.0)
            nl = float(vv.get("noul") if vv.get("noul") is not None else (vv.get("distribution") or {}).get("yes", cf if a else 1.0 - cf))
            return o, r, a, cf, nl

        obs, res, ans, conf, noul = _run_verify_pass(use_ocr)
        # Auto-OCR self-heal: GTK4/Qt labels are often omitted from AT-SPI interactive elements;
        # if verify returns False or low confidence without OCR, run 1 fast OCR pass before deciding!
        if (not ans or conf < 0.75) and use_ocr == "auto" and obs["mode"] == "window" and obs["ocr_ms"] == 0:
            obs, res, ans, conf, noul = _run_verify_pass("always")
        # Offscreen Wayland frame-clock flush: on hidden Hyprland workspaces, capture #1 wakes up
        # wl_surface.frame so GTK4/Qt commits the newly painted buffer ~40-70ms later.
        if not ans and use_ocr in ("auto", "always") and obs["mode"] == "window":
            time.sleep(0.08)
            obs, res, ans, conf, noul = _run_verify_pass("always")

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

        img = self._take_final_screenshot(exec_tool, params) if want_shot else None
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
        trace: list[dict[str, Any]] = []
        history_lines: list[str] = []
        seen_state_actions: dict[tuple[str, str], int] = {}
        total_decider_ms = 0
        total_ocr_ms = 0
        bypass_hits = 0
        backends_used: list[str] = []
        final_status = "max_steps_reached"
        stop_reason = ""
        force_ocr_next = False

        for step_num in range(1, max_steps + 1):
            eff_ocr = "always" if force_ocr_next else use_ocr
            force_ocr_next = False

            obs = self._observe(exec_tool, params, goal=goal, extra_text=extra_text, use_ocr=eff_ocr)
            total_ocr_ms += obs["ocr_ms"]
            cands = obs["candidates"]

            # Build normalized state string (understood identically by Heuristic, Jev, Ollama, OpenAI-compat!)
            state_lines = [
                f"Goal: {goal}",
                f'Window: "{obs["title"]}" ({obs["app_name"]})',
            ]
            if remaining_texts:
                kv = " ".join(f'{k}="{v}"' for k, v in remaining_texts.items())
                state_lines.append(f"Pending Text Inputs: {kv}")
            if obs["status_lines"]:
                state_lines.append("Status: " + " | ".join(obs["status_lines"][:20]))
            if history_lines:
                state_lines.append("Step History:")
                for h in history_lines[-8:]:
                    state_lines.append(f"- {h}")
            state_lines.append("Candidates:")
            cand_choices: list[str] = []
            cand_criteria: dict[str, str] = {}
            for i, c in enumerate(cands):
                line = format_candidate_line(i, c)
                state_lines.append(line)
                cand_choices.append(str(i))
                cand_criteria[str(i)] = line
            cand_choices.append("NONE")
            cand_criteria["NONE"] = "No candidate applies (goal complete, press_return, scroll, or missing control)"

            action_choices = ["click_candidate", "done", "press_return", "scroll_down", "scroll_up", "need_system2_vision"]
            action_criteria: dict[str, str] = {
                "click_candidate": "Click a button, tab, checkbox, toggle, menu item, link, or UI control",
                "done": "All parts of the Goal are already satisfied in the current UI state",
                "press_return": "Press Enter/Return to submit the focused form or input",
                "scroll_down": "Scroll down to reveal controls not currently visible",
                "scroll_up": "Scroll up to reveal controls above",
                "need_system2_vision": "Required control is missing or needs frontier visual reasoning",
            }
            if remaining_texts:
                action_choices.insert(1, "type_into_candidate")
                action_criteria["type_into_candidate"] = (
                    "Type one of the Pending Text Inputs into a text/entry candidate (if not already filled)"
                )

            questions: dict[str, dict[str, Any]] = {
                "action_kind": {
                    "type": "Choice",
                    "question": "Choose the single best next action to advance the Goal without repeating completed steps.",
                    "choices": action_choices,
                    "criteria": action_criteria,
                },
                "candidate": {
                    "type": "Choice",
                    "question": "If action_kind is click_candidate or type_into_candidate, choose the exact candidate index; otherwise NONE.",
                    "choices": cand_choices,
                    "criteria": cand_criteria,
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
            if len(remaining_texts) > 1:
                tkeys = list(remaining_texts.keys())
                questions["text_key"] = {
                    "type": "Choice",
                    "question": "If typing, which Pending Text Inputs key should be typed?",
                    "choices": tkeys,
                    "criteria": {k: f'Type "{v}" for {k}' for k, v in remaining_texts.items()},
                }

            dec = self.router.evaluate(
                "\n".join(state_lines),
                questions,
                backend_override=decider_override,
                use_cache=False,
            )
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

            # 2. On-demand OCR self-heal if AT-SPI missed a control
            needs_heal = (
                action_kind == "need_system2_vision"
                or ak_conf < min_conf
                or (action_kind in ("click_candidate", "type_into_candidate") and (cand_choice == "NONE" or cand_conf < min_conf))
            )
            if needs_heal and use_ocr == "auto" and obs["mode"] == "window" and obs["ocr_ms"] == 0:
                step_rec["outcome"] = "ocr_self_heal_retry"
                trace.append(step_rec)
                force_ocr_next = True
                continue

            if action_kind == "need_system2_vision" or ak_conf < min_conf:
                step_rec["outcome"] = "escalate_system2"
                trace.append(step_rec)
                final_status = "escalate_system2"
                stop_reason = f"Low confidence or visual handoff requested (action={action_kind}, conf={ak_conf:.2f})."
                break

            # 3. Resolve candidate & text payload
            selected_cand = None
            if action_kind in ("click_candidate", "type_into_candidate"):
                if not cand_choice.isdigit() or int(cand_choice) >= len(cands) or cand_conf < min_conf:
                    step_rec["outcome"] = "escalate_system2"
                    trace.append(step_rec)
                    final_status = "escalate_system2"
                    stop_reason = f"Ambiguous candidate ({cand_choice}, conf={cand_conf:.2f})."
                    break
                selected_cand = cands[int(cand_choice)]
                step_rec["target_label"] = selected_cand.get("label") or selected_cand.get("role")

            text_key_used = None
            text_to_type = None
            if action_kind == "type_into_candidate":
                if len(remaining_texts) == 1:
                    text_key_used, text_to_type = next(iter(remaining_texts.items()))
                elif len(remaining_texts) > 1:
                    tk = (r.get("text_key") or {}).get("answer")
                    if tk in remaining_texts:
                        text_key_used = str(tk)
                        text_to_type = remaining_texts[text_key_used]
                    else:
                        text_key_used, text_to_type = next(iter(remaining_texts.items()))
                elif text_map:
                    text_key_used, text_to_type = next(iter(text_map.items()))

            # 4. Anti-loop guard (same state fingerprint + same action repeated)
            sig = (obs["fingerprint"], f"{action_kind}:{cand_choice}")
            seen_state_actions[sig] = seen_state_actions.get(sig, 0) + 1
            if seen_state_actions[sig] >= 2:
                step_rec["outcome"] = "loop_guard_stop"
                trace.append(step_rec)
                final_status = "escalate_system2"
                stop_reason = "Anti-loop guard halted repeated no-op action on unchanged state."
                break

            # 5. Execute GUI action
            ex_res = self._execute_action(exec_tool, params, obs, action_kind, selected_cand, text_to_type=text_to_type)
            step_rec["exec_ok"] = bool(ex_res.get("ok"))
            step_rec["route"] = ex_res.get("route")
            trace.append(step_rec)

            record_decision_event(
                mode=self.router.mode,
                backend=bname,
                model=str(dec.get("model") or ""),
                latency_ms=dec_ms,
                action=action_kind,
                ok=bool(ex_res.get("ok")),
                bypassed=bool(dec.get("bypassed")),
                failover=bool(dec.get("failover")),
                app_class=obs.get("app_name") or "",
            )

            label_desc = (selected_cand.get("label") or selected_cand.get("role") or cand_choice) if selected_cand else action_kind
            if action_kind == "type_into_candidate" and ex_res.get("ok"):
                if text_key_used and text_key_used in remaining_texts:
                    remaining_texts.pop(text_key_used, None)
                history_lines.append(f'step {step_num}: typed "{text_to_type}" into "{label_desc}" (ok=True)')
            else:
                history_lines.append(f'step {step_num}: clicked "{label_desc}" via {action_kind} (ok={ex_res.get("ok")})')

            if not ex_res.get("ok"):
                final_status = "action_error"
                stop_reason = ex_res.get("error") or ex_res.get("detail") or "Action execution failed."
                break

            # 6. Adaptive UI settle wait (returns instantly when AT-SPI state mutates!)
            self._adaptive_wait_for_change(
                exec_tool,
                params,
                obs["fingerprint"],
                goal=goal,
                extra_text=extra_text,
                max_ms=settle_max_ms,
                poll_ms=settle_poll_ms,
            )

        final_img = self._take_final_screenshot(exec_tool, params) if want_final_shot else None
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
            "trace": trace,
        }
        return summary, final_img
