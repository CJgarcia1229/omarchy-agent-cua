"""Unit & mock integration tests for muscle memory (engine/trace_memory.py & mcp_bridge.py)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.config import DEFAULT_CONFIG, deep_merge, save_config
from engine.cua_loop import SystemOneEngine
from engine.decision_models import DecisionRouter
from engine.mcp_bridge import BridgeServer, DEFAULT_MEMORY_MODE, _build_custom_tool_schemas
from engine.telemetry import read_telemetry
from engine.trace_memory import (
    MemoryStore,
    MuscleMemoryController,
    build_browser_identity,
    build_desktop_identity,
    detect_destructive_goal,
    normalize_browser_url,
    parameterize_goal,
)


def _ok_result(structured: dict[str, Any], *, image_b64: str | None = None) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(structured)}]
    if image_b64:
        content.append({"type": "image", "data": image_b64, "mimeType": "image/png"})
    return {"content": content, "isError": False, "structuredContent": structured}


def _err_result(msg: str, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    res: dict[str, Any] = {"content": [{"type": "text", "text": msg}], "isError": True}
    if structured is not None:
        res["structuredContent"] = structured
    return res


class _FakeDesktopApp:
    """
    Stateful fake cua-driver backend for a multi-step desktop Export dialog.
    Supports get_window_state, click, set_value, type_text, hotkey, press_key,
    and batched run_steps with semantic role/name resolution & expect checks.
    """

    def __init__(
        self,
        *,
        app_id: str = "demo-studio",
        window_title: str = "Confidential_Q4_Board_Deck.pptx - Demo Studio",
        rename_run_button: str | None = None,
        support_run_steps: bool = True,
    ):
        self.app_id = app_id
        self.window_title = window_title
        self.rename_run_button = rename_run_button
        self.support_run_steps = support_run_steps
        self.snap_seq = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reset_ui()

    def reset_ui(self) -> None:
        self.active_tab = "General"
        self.include_metadata = False
        self.filename_value = ""
        self.exported = False
        self.status_text = "Ready"
        self._last_tokens: dict[str, dict[str, Any]] = {}

    def _build_elements(self) -> list[dict[str, Any]]:
        self.snap_seq += 1
        sid = f"s{self.snap_seq:04d}"
        run_label = self.rename_run_button or "Run Export"
        elems: list[dict[str, Any]] = [
            {
                "element_index": 0,
                "role": "frame",
                "label": self.window_title,
                "parent_index": None,
            },
            {
                "element_index": 1,
                "role": "panel",
                "label": "Main Tabs",
                "parent_index": 0,
            },
            {
                "element_index": 2,
                "element_token": f"{sid}:2",
                "role": "page tab",
                "label": "General",
                "selected": self.active_tab == "General",
                "enabled": True,
                "actions": ["click"],
                "parent_index": 1,
                "frame": {"x": 10, "y": 10, "w": 80, "h": 28},
            },
            {
                "element_index": 3,
                "element_token": f"{sid}:3",
                "role": "page tab",
                "label": "Export",
                "selected": self.active_tab == "Export",
                "enabled": True,
                "actions": ["click"],
                "parent_index": 1,
                "frame": {"x": 100, "y": 10, "w": 80, "h": 28},
            },
            {
                "element_index": 4,
                "role": "label",
                "label": self.status_text,
                "parent_index": 0,
            },
        ]
        if self.active_tab == "Export":
            elems.extend(
                [
                    {
                        "element_index": 5,
                        "role": "panel",
                        "label": "Export Options",
                        "parent_index": 0,
                    },
                    {
                        "element_index": 6,
                        "element_token": f"{sid}:6",
                        "role": "check box",
                        "label": "Include Metadata",
                        "checked": self.include_metadata,
                        "enabled": True,
                        "actions": ["click"],
                        "parent_index": 5,
                        "frame": {"x": 20, "y": 60, "w": 160, "h": 24},
                    },
                    {
                        "element_index": 7,
                        "element_token": f"{sid}:7",
                        "role": "entry",
                        "label": "Filename",
                        "value": self.filename_value,
                        "enabled": True,
                        "actions": ["set_value", "click"],
                        "parent_index": 5,
                        "frame": {"x": 20, "y": 100, "w": 220, "h": 28},
                    },
                    {
                        "element_index": 8,
                        "element_token": f"{sid}:8",
                        "role": "push button",
                        "label": run_label,
                        "enabled": True,
                        "actions": ["click"],
                        "parent_index": 5,
                        "frame": {"x": 20, "y": 145, "w": 110, "h": 30},
                    },
                ]
            )
        self._last_tokens = {e["element_token"]: e for e in elems if e.get("element_token")}
        return elems

    def _apply_click_label(self, label: str) -> bool:
        low = label.strip().lower()
        run_label = (self.rename_run_button or "Run Export").strip().lower()
        if low == "export":
            self.active_tab = "Export"
            return True
        if low == "general":
            self.active_tab = "General"
            return True
        if self.active_tab == "Export" and low == "include metadata":
            self.include_metadata = not self.include_metadata
            return True
        if self.active_tab == "Export" and low == run_label:
            self.exported = True
            self.status_text = f"Exported {self.filename_value or 'output'} OK"
            return True
        return False

    def _apply_set_value(self, label: str, value: str) -> bool:
        if self.active_tab == "Export" and label.strip().lower() == "filename":
            self.filename_value = value
            return True
        return False

    def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, json.loads(json.dumps(args))))
        if name == "get_window_state":
            if args.get("include_accessibility_tree") is False:
                return _ok_result(
                    {"app_id": self.app_id, "app_name": self.app_id, "window_title": self.window_title},
                    image_b64="ZmFrZV9wbmc=" if args.get("include_screenshot") else None,
                )
            elems = self._build_elements()
            return _ok_result(
                {
                    "app_id": self.app_id,
                    "app_name": self.app_id,
                    "window_title": self.window_title,
                    "degraded": False,
                    "elements": elems,
                },
                image_b64="ZmFrZV9wbmc=" if args.get("include_screenshot") else None,
            )

        if name == "click":
            tok = args.get("element_token")
            el = self._last_tokens.get(str(tok)) if tok else None
            if el and self._apply_click_label(el["label"]):
                return _ok_result({"ok": True})
            return _err_result(f"Element not clickable: {tok}")

        if name == "set_value":
            tok = args.get("element_token")
            el = self._last_tokens.get(str(tok)) if tok else None
            if el and self._apply_set_value(el["label"], str(args.get("value") or "")):
                return _ok_result({"ok": True})
            return _err_result(f"Cannot set_value on {tok}")

        if name == "run_steps":
            if not self.support_run_steps:
                return _err_result("unknown tool: run_steps")
            steps = args.get("steps") or []
            results: list[dict[str, Any]] = []
            for idx, st in enumerate(steps):
                tool = st.get("tool")
                sargs = st.get("args") or {}
                tname = str(sargs.get("name") or "")
                ok = False
                if tool == "click":
                    ok = self._apply_click_label(tname)
                elif tool == "set_value":
                    ok = self._apply_set_value(tname, str(sargs.get("value") or ""))
                if not ok:
                    results.append({"ok": False, "phase": "find", "error": f"target not found: {tname}"})
                    return _err_result(
                        f"step {idx} failed",
                        structured={"ok": False, "failed_step": idx, "steps": results, "error": f"target not found: {tname}"},
                    )
                results.append({"ok": True})
            obs = None
            img = None
            if args.get("observe") is not None:
                obs = {
                    "app_id": self.app_id,
                    "app_name": self.app_id,
                    "window_title": self.window_title,
                    "elements": self._build_elements(),
                }
                if (args.get("observe") or {}).get("include_screenshot"):
                    img = "ZmFrZV9wbmc="
            return _ok_result({"ok": True, "steps": results, "observe": obs}, image_b64=img)

        return _ok_result({"ok": True})


class _FakeBrowserApp:
    """Stateful fake cua-driver browser CDP backend with query-string URL and semantic_v2 refs."""

    def __init__(self, url: str = "https://app.example.test/projects/42/issues/new?token=secret123&ref=abc#draft"):
        self.url = url
        self.snap_seq = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reset_ui()

    def reset_ui(self) -> None:
        self.title_val = ""
        self.owner_val = ""
        self.submitted = False
        self._refs: dict[str, dict[str, Any]] = {}

    def _build_state(self) -> dict[str, Any]:
        self.snap_seq += 1
        p = f"p{self.snap_seq}"
        action_refs = [
            {
                "ref": f"{p}:1",
                "role": "textbox",
                "name": "Issue Title",
                "value": self.title_val,
                "selector": '[data-testid="issue-title"]',
                "container_path": ["form:New Issue"],
                "disabled": False,
            },
            {
                "ref": f"{p}:2",
                "role": "textbox",
                "name": "Assignee",
                "value": self.owner_val,
                "selector": '[data-testid="issue-assignee"]',
                "container_path": ["form:New Issue"],
                "disabled": False,
            },
            {
                "ref": f"{p}:3",
                "role": "button",
                "name": "Submit Issue",
                "selector": '[data-testid="submit-issue"]',
                "container_path": ["form:New Issue"],
                "disabled": False,
            },
        ]
        self._refs = {n["ref"]: n for n in action_refs}
        content_refs = [{"text": "Issue Created" if self.submitted else "Fill out the form"}]
        return {
            "url": self.url,
            "title": "Secret Project Board - Issue Tracker",
            "tabs": [{"tab_id": "tab-1", "url": self.url, "active": True}],
            "action_refs": action_refs,
            "content_refs": content_refs,
        }

    def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, json.loads(json.dumps(args))))
        if name == "get_browser_state":
            return _ok_result(
                self._build_state(),
                image_b64="ZmFrZV9wbmc=" if args.get("include_screenshot") else None,
            )
        if name == "browser_type":
            node = self._refs.get(str(args.get("ref") or ""))
            if not node:
                return _err_result("stale ref")
            if node["name"] == "Issue Title":
                self.title_val = str(args.get("text") or "")
                return _ok_result({"ok": True})
            if node["name"] == "Assignee":
                self.owner_val = str(args.get("text") or "")
                return _ok_result({"ok": True})
            return _err_result("unknown field")
        if name == "browser_click":
            node = self._refs.get(str(args.get("ref") or ""))
            if not node:
                return _err_result("stale ref")
            if node["name"] == "Submit Issue":
                self.submitted = True
                return _ok_result({"ok": True})
            return _err_result("unknown button")
        return _ok_result({"ok": True})


def _make_local_engine(td: str) -> tuple[SystemOneEngine, DecisionRouter]:
    cfg_path = Path(td) / "config.json"
    cfg = deep_merge(DEFAULT_CONFIG, {"decider": {"mode": "local-heuristic"}})
    save_config(cfg, cfg_path)
    router = DecisionRouter(config_path=cfg_path)
    return SystemOneEngine(router), router


class TestTraceMemory(unittest.TestCase):
    def test_record_and_exact_batched_replay_with_slot_substitution(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            telem_path = Path(td) / "telemetry.json"
            engine, _ = _make_local_engine(td)
            store = MemoryStore(store_path)
            ctrl = MuscleMemoryController(store, default_mode="auto", telemetry_path=telem_path)
            app = _FakeDesktopApp()

            goal1 = 'Switch to "Export" tab, check "Include Metadata", type "hero.png" into "Filename", and click "Run Export"'
            params1 = {
                "pid": 1001,
                "window_id": 42,
                "goal": goal1,
                "text_inputs": {"filename": "hero.png"},
                "memory": "auto",
            }
            s1, img1 = ctrl.execute_cua_act(app, engine.act, params1, supports_run_steps=True)
            self.assertEqual(s1["status"], "completed")
            self.assertFalse(s1["memory_hit"])
            self.assertTrue(s1["memory"]["recorded"])
            self.assertEqual(s1["steps_replayed"], 0)
            self.assertGreaterEqual(s1["steps_decided"], 4)
            self.assertEqual(app.filename_value, "hero.png")
            self.assertTrue(app.exported)
            self.assertIsNotNone(img1)

            # Reset UI and replay with a DIFFERENT filename ("logo.png") and ZERO decider calls!
            app.reset_ui()
            app.calls.clear()

            def _fail_if_decider_called(_exec, _params):
                raise AssertionError("Normal cua_act / decider must NOT be called on clean replay hit!")

            goal2 = 'Switch to "Export" tab, check "Include Metadata", type "logo.png" into "Filename", and click "Run Export"'
            params2 = {
                "pid": 1001,
                "window_id": 42,
                "goal": goal2,
                "text_inputs": {"filename": "logo.png"},
                "memory": "auto",
            }
            s2, img2 = ctrl.execute_cua_act(app, _fail_if_decider_called, params2, supports_run_steps=True)
            self.assertEqual(s2["status"], "completed")
            self.assertTrue(s2["memory_hit"])
            self.assertEqual(s2["memory"]["match_type"], "exact")
            self.assertEqual(s2["steps_replayed"], 4)
            self.assertEqual(s2["steps_decided"], 0)
            self.assertEqual(s2["total_decider_ms"], 0)
            self.assertEqual(app.filename_value, "logo.png")
            self.assertTrue(app.include_metadata)
            self.assertTrue(app.exported)
            self.assertIsNotNone(img2)

            # Verify zero decider calls and that replay did NOT blindly batch across
            # the mid-batch checkbox ("Include Metadata") whose checked precondition
            # run_steps cannot express.
            tool_names = [c[0] for c in app.calls]
            self.assertNotIn("run_steps", tool_names)
            self.assertIn("set_value", tool_names)

            # Verify single-batch run_steps IS used when the recipe has no mid-batch
            # checkbox preconditions or unverified cross-screen container_path
            flat_ident = build_desktop_identity("flat-app")
            store.record(
                goal='set "Filename" to "batch1.png" and click "Run Export"',
                app_identity=flat_ident,
                steps=[
                    {"action": "set_value", "target": {"source": "ax", "role": "textbox", "name": "Filename"}, "slot": "filename"},
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Run Export"}},
                ],
                post_condition=[{"type": "status_contains", "text": "exported"}],
                text_inputs={"filename": "batch1.png"},
            )
            flat_app = _FakeDesktopApp(app_id="flat-app")
            flat_app.active_tab = "Export"
            s_batch, _ = ctrl.execute_cua_act(
                flat_app,
                _fail_if_decider_called,
                {
                    "pid": 2002,
                    "window_id": 77,
                    "goal": 'set "Filename" to "batch2.png" and click "Run Export"',
                    "text_inputs": {"filename": "batch2.png"},
                    "memory": "auto",
                },
                supports_run_steps=True,
            )
            self.assertTrue(s_batch["memory_hit"])
            self.assertEqual([c[0] for c in flat_app.calls], ["get_window_state", "run_steps"])
            rs_args = flat_app.calls[1][1]
            self.assertEqual(rs_args["pid"], 2002)
            self.assertEqual(rs_args["window_id"], 77)
            self.assertEqual(rs_args["delivery_mode"], "background")
            self.assertFalse(rs_args["foreground_fallback"])
            for sub in rs_args["steps"]:
                self.assertEqual(sub["args"]["pid"], 2002)
                self.assertEqual(sub["args"]["window_id"], 77)
            self.assertEqual(flat_app.filename_value, "batch2.png")
            self.assertTrue(flat_app.exported)

            # Verify telemetry counters updated cleanly without breaking schema
            telem = read_telemetry(telem_path)
            self.assertEqual(telem["schema_version"], 1)
            self.assertGreaterEqual(telem["memory"]["hits"], 1)
            self.assertGreaterEqual(telem["memory"]["replays_ok"], 1)
            self.assertGreaterEqual(telem["memory"]["recipes_recorded"], 1)
            self.assertEqual(telem["recent_events"][0]["backend"], "trace-memory")

    def test_inline_slot_extraction_export_as_hero_and_logo(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ident = build_desktop_identity("image-editor")
            rec = store.record(
                goal="export as hero.png",
                app_identity=ident,
                steps=[
                    {"action": "set_value", "target": {"source": "ax", "role": "textbox", "name": "Filename"}, "slot": "filename"},
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Export"}},
                ],
                post_condition=[{"type": "status_contains", "text": "exported"}],
                observed_typed=[("filename", "hero.png")],
            )
            self.assertEqual(rec["goal_template"], "export as {slot:filename}")
            self.assertEqual(rec["slots"], ["filename"])

            # Match without text_inputs: "export as logo.png" extracts filename="logo.png"
            m = store.match("export as logo.png", ident)
            self.assertIsNotNone(m)
            assert m is not None
            self.assertEqual(m["match_type"], "exact")
            self.assertEqual(m["bound_slots"], {"filename": "logo.png"})

            # Typed values MUST NOT appear on disk
            disk_text = store.path.read_text(encoding="utf-8")
            self.assertNotIn("hero.png", disk_text)
            self.assertNotIn("logo.png", disk_text)

    def test_fuzzy_match_accept_and_conservative_reject(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ident = build_desktop_identity("demo-studio")
            other_app = build_desktop_identity("other-app")

            store.record(
                goal='Switch to "Export" tab, check "Include Metadata", and click "Run Export"',
                app_identity=ident,
                steps=[
                    {"action": "click", "target": {"source": "ax", "role": "tab", "name": "Export"}},
                    {"action": "click", "target": {"source": "ax", "role": "checkbox", "name": "Include Metadata"}},
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Run Export"}},
                ],
                post_condition=[{"type": "status_contains", "text": "exported"}],
            )

            # Accept: minor phrasing/filler variation on the SAME app & same quoted labels
            m_ok = store.match('Please switch to "Export" tab, check "Include Metadata", click "Run Export"', ident)
            self.assertIsNotNone(m_ok)
            assert m_ok is not None
            self.assertEqual(m_ok["match_type"], "fuzzy")
            self.assertGreaterEqual(m_ok["score"], 0.76)

            # Reject: different app identity
            self.assertIsNone(
                store.match('Switch to "Export" tab, check "Include Metadata", and click "Run Export"', other_app)
            )

            # Reject: antonym / polarity conflict ("uncheck" vs "check")
            self.assertIsNone(
                store.match('Switch to "Export" tab, uncheck "Include Metadata", and click "Run Export"', ident)
            )

            # Reject: different quoted UI control label ("Audio" vs "Export")
            self.assertIsNone(
                store.match('Switch to "Audio" tab, check "Include Metadata", and click "Run Export"', ident)
            )

            # Reject: ambiguous near-tie between two closely phrased recipes
            store.record(
                goal="open diagnostics panel and inspect metrics alpha",
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Alpha"}}],
                post_condition=[],
            )
            store.record(
                goal="open diagnostics panel and inspect metrics beta",
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Beta"}}],
                post_condition=[],
            )
            self.assertIsNone(store.match("open diagnostics panel and inspect metrics gamma", ident))

    def test_mid_replay_mismatch_falls_back_from_exact_failed_step(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            engine, _ = _make_local_engine(td)
            store = MemoryStore(store_path, quarantine_threshold=3)
            ctrl = MuscleMemoryController(store, default_mode="auto")

            # Step 1: Record valid 4-step recipe
            app = _FakeDesktopApp()
            goal = 'Switch to "Export" tab, check "Include Metadata", type "v1.png" into "Filename", and click "Run Export"'
            s1, _ = ctrl.execute_cua_act(
                app,
                engine.act,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "v1.png"}, "memory": "auto"},
            )
            self.assertTrue(s1["memory"]["recorded"])
            rid = s1["memory"]["recipe_id"]

            # Step 2: Mutate UI so step 3 ("Run Export") was renamed to "Start Export"!
            # Steps 0 ("Export" tab), 1 ("Include Metadata"), 2 ("Filename"="v2.png") succeed; step 3 fails!
            app_changed = _FakeDesktopApp(rename_run_button="Start Export")
            fallback_received: list[dict[str, Any]] = []

            def _mock_fallback_act(exec_tool, fb_params):
                fallback_received.append(json.loads(json.dumps(fb_params)))
                # Finish only the remaining renamed button click
                st = exec_tool("get_window_state", {"pid": 1001, "window_id": 42, "tree_format": "elements"})
                elems = (st.get("structuredContent") or {}).get("elements") or []
                start_btn = next(e for e in elems if e.get("label") == "Start Export")
                exec_tool("click", {"pid": 1001, "window_id": 42, "element_token": start_btn["element_token"]})
                return (
                    {
                        "status": "completed",
                        "reason": "Fallback clicked Start Export",
                        "steps_executed": 1,
                        "decider_mode": "local-heuristic",
                        "backends_used": ["local-heuristic"],
                        "bypass_hits": 1,
                        "total_decider_ms": 2,
                        "total_ocr_ms": 0,
                        "elapsed_ms": 15,
                        "trace": [{"step": 1, "action_kind": "click_candidate", "target_label": "Start Export", "exec_ok": True}],
                    },
                    None,
                )

            goal2 = 'Switch to "Export" tab, check "Include Metadata", type "v2.png" into "Filename", and click "Run Export"'
            s2, _ = ctrl.execute_cua_act(
                app_changed,
                _mock_fallback_act,
                {"pid": 1001, "window_id": 42, "goal": goal2, "text_inputs": {"filename": "v2.png"}, "memory": "auto"},
            )
            self.assertEqual(s2["status"], "completed")
            self.assertTrue(s2["memory_hit"])
            self.assertTrue(s2["memory"]["fallback"])
            self.assertEqual(s2["steps_replayed"], 3)
            self.assertEqual(s2["steps_decided"], 1)
            self.assertEqual(s2["steps_executed"], 4)
            # Confirm fallback received ONLY the remaining clause and NO already-consumed text_inputs!
            self.assertEqual(len(fallback_received), 1)
            self.assertNotIn("Include Metadata", fallback_received[0]["goal"])
            self.assertNotIn("text_inputs", fallback_received[0])
            self.assertIn("Run Export", fallback_received[0]["goal"])
            # Confirm app state reflects 3 replayed steps + 1 fallback step (no duplicate clicks/toggles!)
            self.assertTrue(app_changed.include_metadata)
            self.assertEqual(app_changed.filename_value, "v2.png")
            self.assertTrue(app_changed.exported)

            # Failure counter incremented once (not quarantined yet)
            rec = store.inspect_recipe(rid)
            assert rec is not None
            self.assertEqual(rec["stats"]["failure_count"], 1)
            self.assertFalse(rec["stats"]["quarantined"])

    def test_quarantine_after_repeated_failures_and_replacement_on_normal_run(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            engine, _ = _make_local_engine(td)
            store = MemoryStore(store_path, quarantine_threshold=2)
            ctrl = MuscleMemoryController(store, default_mode="auto")

            app = _FakeDesktopApp()
            goal = 'Switch to "Export" tab, check "Include Metadata", type "a.png" into "Filename", and click "Run Export"'
            s1, _ = ctrl.execute_cua_act(
                app,
                engine.act,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "a.png"}, "memory": "auto"},
            )
            rid = s1["memory"]["recipe_id"]

            # Trigger 2 consecutive replay failures (button renamed so step 3 fails)
            for _ in range(2):
                broken_app = _FakeDesktopApp(rename_run_button="Different Button")
                ctrl.execute_cua_act(
                    broken_app,
                    lambda _ex, _p: ({"status": "escalate_system2", "steps_executed": 0, "backends_used": [], "trace": []}, None),
                    {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "a.png"}, "memory": "auto"},
                )

            rec_q = store.inspect_recipe(rid)
            assert rec_q is not None
            self.assertTrue(rec_q["stats"]["quarantined"])
            self.assertEqual(rec_q["stats"]["consecutive_failures"], 2)

            # Quarantined recipe MUST NOT match for replay
            self.assertIsNone(store.match(goal, build_desktop_identity("demo-studio"), {"filename": "a.png"}))

            # Subsequent successful normal run replaces and un-quarantines the recipe!
            app.reset_ui()
            s_heal, _ = ctrl.execute_cua_act(
                app,
                engine.act,
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": goal.replace("a.png", "b.png"),
                    "text_inputs": {"filename": "b.png"},
                    "memory": "auto",
                },
            )
            self.assertFalse(s_heal["memory_hit"])
            self.assertTrue(s_heal["memory"]["recorded"])
            rec_healed = store.inspect_recipe(rid)
            assert rec_healed is not None
            self.assertFalse(rec_healed["stats"]["quarantined"])
            self.assertEqual(rec_healed["stats"]["consecutive_failures"], 0)

    def test_lru_eviction(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json", max_recipes=2)
            ident = build_desktop_identity("demo-app")
            r1 = store.record(
                goal='click "One"',
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "One"}}],
                post_condition=[],
            )
            r2 = store.record(
                goal='click "Two"',
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Two"}}],
                post_condition=[],
            )
            # Touch r1 so r2 becomes least-recently-used
            store.mark_replay_success(r1["id"], 10)
            r3 = store.record(
                goal='click "Three"',
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Three"}}],
                post_condition=[],
            )
            listing = store.list_recipes()
            ids = {r["id"] for r in listing["recipes"]}
            self.assertEqual(len(ids), 2)
            self.assertIn(r1["id"], ids)
            self.assertIn(r3["id"], ids)
            self.assertNotIn(r2["id"], ids)

    def test_destructive_goal_refusal_and_opt_in(self):
        for g in (
            'Click "Delete" to delete project',
            'Remove user from workspace',
            'Send invoice to client',
            'Pay balance now',
            'Purchase license',
            'Submit payment for order 99',
            'Format drive sdb1',
            'Overwrite production config',
        ):
            self.assertTrue(detect_destructive_goal(g), f"Expected destructive detection for: {g}")

        for safe in (
            'Export as hero.png',
            'Click "Submit Issue"',
            'Format json in editor',
            'Switch to "Export" tab and click "Run Export"',
        ):
            self.assertFalse(detect_destructive_goal(safe), f"Unexpected destructive flag for safe goal: {safe}")

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ident = build_desktop_identity("demo-studio")
            store.record(
                goal='Click "Export" then delete draft',
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "tab", "name": "Export"}}],
                post_condition=[{"type": "element_state", "role": "tab", "name": "Export", "selected": True}],
            )
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp()
            normal_called = {"n": 0}

            def _normal_act(_ex, _p):
                normal_called["n"] += 1
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local-heuristic"], "trace": []}, None

            # Default: refuses auto-replay
            s_refused, _ = ctrl.execute_cua_act(
                app,
                _normal_act,
                {"pid": 1001, "window_id": 42, "goal": 'Click "Export" then delete draft', "memory": "auto"},
            )
            self.assertFalse(s_refused["memory_hit"])
            self.assertTrue(s_refused["memory"]["destructive_refused"])
            self.assertEqual(normal_called["n"], 1)

            # Explicit opt-in: allows replay
            app.reset_ui()
            s_optin, _ = ctrl.execute_cua_act(
                app,
                lambda _ex, _p: (_ for _ in ()).throw(AssertionError("should replay")),
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": 'Click "Export" then delete draft',
                    "memory": "auto",
                    "allow_destructive_replay": True,
                },
            )
            self.assertTrue(s_optin["memory_hit"])
            self.assertFalse(s_optin["memory"]["destructive_refused"])

    def test_browser_privacy_no_query_strings_or_typed_values_on_disk(self):
        origin, path_pat = normalize_browser_url(
            "https://App.Example.Test:443/projects/98765/items/550e8400-e29b-41d4-a716-446655440000/edit?token=supersecret&q=private#sec"
        )
        self.assertEqual(origin, "https://app.example.test")
        self.assertEqual(path_pat, "/projects/:id/items/:uuid/edit")
        self.assertNotIn("supersecret", path_pat)
        self.assertNotIn("?", path_pat)

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            engine, _ = _make_local_engine(td)
            store = MemoryStore(store_path)
            ctrl = MuscleMemoryController(store, default_mode="auto")
            browser = _FakeBrowserApp()

            goal = 'Type "TopSecretTitle42" into "Issue Title", type "ops-bot" into "Assignee", and click "Submit Issue"'
            s1, _ = ctrl.execute_cua_act(
                browser,
                engine.act,
                {
                    "target_id": "tgt-1",
                    "tab_id": "tab-1",
                    "goal": goal,
                    "text_inputs": {"title": "TopSecretTitle42", "owner": "ops-bot"},
                    "memory": "auto",
                },
            )
            self.assertEqual(s1["status"], "completed")
            self.assertTrue(s1["memory"]["recorded"])

            raw_disk = store_path.read_text(encoding="utf-8")
            # Zero typed values, zero query strings, zero fragments, zero window titles, zero dead refs!
            for forbidden in ("TopSecretTitle42", "ops-bot", "secret123", "ref=abc", "#draft", "Secret Project Board", "p1:1", "p2:1"):
                self.assertNotIn(forbidden, raw_disk, f"Privacy leak on disk: found {forbidden!r}")
            # Confirm normalized path & CDP selector ARE stored
            parsed_disk = json.loads(raw_disk)
            rec = next(iter(parsed_disk["recipes"].values()))
            self.assertEqual(rec["app_identity"]["path_pattern"], "/projects/:id/issues/new")
            self.assertEqual(rec["steps"][0]["target"]["cdp_selector"], '[data-testid="issue-title"]')

            # Replay on a DIFFERENT project ID URL (same origin + path pattern!) with NEW slot values!
            browser2 = _FakeBrowserApp(url="https://app.example.test/projects/999/issues/new?other=1")
            goal2 = 'Type "NewFeature88" into "Issue Title", type "qa-bot" into "Assignee", and click "Submit Issue"'
            s2, _ = ctrl.execute_cua_act(
                browser2,
                lambda _ex, _p: (_ for _ in ()).throw(AssertionError("should replay browser recipe")),
                {
                    "target_id": "tgt-1",
                    "tab_id": "tab-1",
                    "goal": goal2,
                    "text_inputs": {"title": "NewFeature88", "owner": "qa-bot"},
                    "memory": "auto",
                },
            )
            self.assertTrue(s2["memory_hit"])
            self.assertEqual(s2["steps_replayed"], 3)
            self.assertEqual(s2["steps_decided"], 0)
            self.assertEqual(browser2.title_val, "NewFeature88")
            self.assertEqual(browser2.owner_val, "qa-bot")
            self.assertTrue(browser2.submitted)

    def test_desktop_privacy_and_sensitive_surface_skip(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            engine, _ = _make_local_engine(td)
            store = MemoryStore(store_path)
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp(window_title="Private_Tax_Return_2026.pdf - Demo Studio")

            s1, _ = ctrl.execute_cua_act(
                app,
                engine.act,
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": 'Switch to "Export" tab, type "SecretOutput99.png" into "Filename", and click "Run Export"',
                    "text_inputs": {"filename": "SecretOutput99.png"},
                    "memory": "auto",
                },
            )
            self.assertTrue(s1["memory"]["recorded"])
            raw = store_path.read_text(encoding="utf-8")
            self.assertNotIn("Private_Tax_Return_2026", raw)
            self.assertNotIn("SecretOutput99.png", raw)
            self.assertNotIn("element_token", raw)
            self.assertNotIn('"cx"', raw)
            self.assertNotIn('"cy"', raw)

            # Password field surface MUST NOT be recorded
            def _pwd_app(name: str, _args: dict[str, Any]) -> dict[str, Any]:
                if name == "get_window_state":
                    return _ok_result(
                        {
                            "app_id": "vault-app",
                            "elements": [
                                {"element_index": 0, "element_token": "s1:0", "role": "password text", "label": "Master Password", "enabled": True, "actions": ["set_value"]},
                            ],
                        }
                    )
                return _ok_result({"ok": True})

            def _pwd_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1, "window_id": 2, "tree_format": "elements"})
                exec_tool("set_value", {"pid": 1, "element_token": "s1:0", "value": "hunter2-secret"})
                return {"status": "completed", "steps_executed": 1, "trace": [{"step": 1, "outcome": "completed"}]}, None

            sp, _ = ctrl.execute_cua_act(
                _pwd_app,
                _pwd_act,
                {"pid": 1, "window_id": 2, "goal": 'Type into "Master Password"', "text_inputs": {"p": "hunter2-secret"}, "memory": "auto"},
            )
            self.assertFalse(sp["memory"]["recorded"])
            self.assertEqual(sp["memory"]["record_skip_reason"], "sensitive_surface")
            self.assertNotIn("hunter2-secret", store_path.read_text(encoding="utf-8"))

    def test_permissions_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            mem_dir = Path(td) / "memory"
            store_path = mem_dir / "recipes.json"
            store = MemoryStore(store_path)
            store.record(
                goal='click "Save"',
                app_identity=build_desktop_identity("editor"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Save"}}],
                post_condition=[],
            )
            self.assertEqual(stat.S_IMODE(mem_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(store_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(store.lock_path.stat().st_mode), 0o600)

            # Symlinked store file MUST be refused
            sym_path = Path(td) / "sym_recipes.json"
            sym_path.symlink_to(store_path)
            sym_store = MemoryStore(sym_path)
            with self.assertRaises(PermissionError):
                sym_store.list_recipes()

    def test_corrupt_store_file_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            mem_dir = Path(td) / "memory"
            mem_dir.mkdir(mode=0o700)
            store_path = mem_dir / "recipes.json"
            store_path.write_text("{not valid json!!!", encoding="utf-8")

            store = MemoryStore(store_path)
            listing = store.list_recipes()
            self.assertEqual(listing["total_recipes"], 0)
            # Corrupt file was moved aside
            corrupt_backups = list(mem_dir.glob("recipes.json.corrupt.*"))
            self.assertEqual(len(corrupt_backups), 1)

            # Recording after recovery works cleanly
            rec = store.record(
                goal='click "Apply"',
                app_identity=build_desktop_identity("settings"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Apply"}}],
                post_condition=[],
            )
            self.assertEqual(store.list_recipes()["total_recipes"], 1)
            self.assertIsNotNone(store.inspect_recipe(rec["id"]))

    def test_concurrent_two_process_writers_do_not_corrupt_store(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            worker_code = "\n".join(
                [
                    "import sys",
                    "sys.path.insert(0, sys.argv[1])",
                    "from engine.trace_memory import MemoryStore, build_desktop_identity",
                    "store = MemoryStore(sys.argv[2])",
                    "prefix = sys.argv[3]",
                    "ident = build_desktop_identity('conc-app')",
                    "for i in range(15):",
                    "    store.record(",
                    "        goal=f'click \"{prefix}-{i}\"',",
                    "        app_identity=ident,",
                    "        steps=[{'action': 'click', 'target': {'source': 'ax', 'role': 'button', 'name': f'{prefix}-{i}'}}],",
                    "        post_condition=[],",
                    "    )",
                ]
            )
            p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(REPO_ROOT), str(store_path), "procA"])
            p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(REPO_ROOT), str(store_path), "procB"])
            rc1 = p1.wait(timeout=20)
            rc2 = p2.wait(timeout=20)
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)

            # JSON must be valid and contain ALL 30 distinct recipes (zero lost writes!)
            data = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["recipes"]), 30)

    def test_memory_modes_and_mcp_bridge_management_tools(self):
        self.assertEqual(DEFAULT_MEMORY_MODE, "off")
        # Verify schemas advertise memory arg + 4 cua_memory_* tools
        schemas = {s["name"]: s for s in _build_custom_tool_schemas()}
        for tool in ("cua_memory_list", "cua_memory_inspect", "cua_memory_forget", "cua_memory_clear"):
            self.assertIn(tool, schemas)
        act_props = schemas["cua_act"]["inputSchema"]["properties"]
        self.assertIn("memory", act_props)
        self.assertEqual(act_props["memory"]["enum"], ["auto", "off", "record-only", "replay-only"])
        self.assertIn("allow_destructive_replay", act_props)

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            engine, router = _make_local_engine(td)
            app = _FakeDesktopApp()

            class _BridgeStubChild:
                def __init__(self, backend):
                    self.backend = backend
                    self.calls: list[tuple[str, dict[str, Any]]] = []

                def request(self, method: str, params: dict[str, Any] | None = None, retry_reconnect: bool = True) -> dict[str, Any]:
                    if method == "tools/list":
                        return {
                            "result": {
                                "tools": [
                                    {"name": "get_window_state", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "session": {}}}},
                                    {"name": "click", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "element_token": {}, "session": {}, "cursor_id": {}, "delivery_mode": {}, "foreground_fallback": {}}}},
                                    {"name": "set_value", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "element_token": {}, "value": {}, "session": {}, "delivery_mode": {}}}},
                                    {"name": "type_text", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "text": {}, "session": {}, "delivery_mode": {}}}},
                                    {"name": "hotkey", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "keys": {}, "session": {}, "delivery_mode": {}}}},
                                    {"name": "run_steps", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "steps": {}, "observe": {}, "session": {}, "delivery_mode": {}, "foreground_fallback": {}}}},
                                ]
                            }
                        }
                    if method == "tools/call":
                        tname = (params or {}).get("name", "")
                        targs = json.loads(json.dumps((params or {}).get("arguments") or {}))
                        self.calls.append((tname, targs))
                        return {"result": self.backend(tname, targs)}
                    return {"result": {}}

            stub_child = _BridgeStubChild(app)

            # Build lightweight BridgeServer instance keeping the REAL _call_native routing & guardrails
            srv = BridgeServer.__new__(BridgeServer)
            srv.default_session = "agent-bridge-test"
            srv.default_cursor = "cursor-bridge-test"
            srv.default_slot = "s-bridge-test"
            srv.extra_alias_prefix = ""
            srv._alias_to_canonical = {}
            srv.owned_main_sessions = set()
            srv.tool_props = {}
            srv.cached_tools = None
            srv.client_init_params = None
            srv.main_child = stub_child  # type: ignore[assignment]
            srv.sandbox_children = {}
            srv.router = router
            srv.engine = engine
            srv.memory_store = MemoryStore(store_path)
            srv.memory = MuscleMemoryController(srv.memory_store, default_mode="off")

            goal = 'Switch to "Export" tab, check "Include Metadata", type "m1.png" into "Filename", and click "Run Export"'
            # 1. memory="off" does neither replay nor record and matches direct engine.act call sequence
            r_off = srv._handle_tool_call(
                "cua_act",
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "m1.png"}, "memory": "off"},
            )
            off_seq = [c[0] for c in stub_child.calls]
            direct_app = _FakeDesktopApp()
            direct_sum, _ = engine.act(
                direct_app,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "m1.png"}},
            )
            self.assertEqual(off_seq, [c[0] for c in direct_app.calls])
            self.assertEqual(r_off["structuredContent"]["status"], direct_sum["status"])
            self.assertFalse(r_off["structuredContent"]["memory"]["recorded"])
            self.assertEqual(srv._handle_tool_call("cua_memory_list", {})["structuredContent"]["total_recipes"], 0)
            # Confirm real _call_native injected session/cursor/background guardrails on every input call
            click_calls = [a for n, a in stub_child.calls if n == "click"]
            self.assertTrue(click_calls)
            for ca in click_calls:
                self.assertEqual(ca.get("session"), "agent-bridge-test")
                self.assertEqual(ca.get("cursor_id"), "cursor-bridge-test")
                self.assertEqual(ca.get("delivery_mode"), "background")
                self.assertFalse(ca.get("foreground_fallback"))

            # 2. memory="record-only" records without replaying
            app.reset_ui()
            stub_child.calls.clear()
            r_rec = srv._handle_tool_call(
                "cua_act",
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "m1.png"}, "memory": "record-only"},
            )
            self.assertTrue(r_rec["structuredContent"]["memory"]["recorded"])
            rid = r_rec["structuredContent"]["memory"]["recipe_id"]

            # 3. memory="replay-only" replays cleanly through real _call_native
            app.reset_ui()
            stub_child.calls.clear()
            r_rep = srv._handle_tool_call(
                "cua_act",
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": goal.replace("m1.png", "m2.png"),
                    "text_inputs": {"filename": "m2.png"},
                    "memory": "replay-only",
                },
            )
            self.assertTrue(r_rep["structuredContent"]["memory_hit"])
            self.assertEqual(app.filename_value, "m2.png")
            for n, a in stub_child.calls:
                if n in ("click", "run_steps"):
                    self.assertEqual(a.get("delivery_mode"), "background")
                    self.assertFalse(a.get("foreground_fallback"))
                    self.assertEqual(a.get("session"), "agent-bridge-test")

            # 4. MCP management tools: list -> inspect -> forget -> clear
            lst = srv._handle_tool_call("cua_memory_list", {})["structuredContent"]
            self.assertEqual(lst["total_recipes"], 1)
            insp = srv._handle_tool_call("cua_memory_inspect", {"recipe_id": rid})["structuredContent"]
            self.assertTrue(insp["ok"])
            self.assertEqual(insp["recipe"]["id"], rid)
            fgt = srv._handle_tool_call("cua_memory_forget", {"recipe_id": rid})["structuredContent"]
            self.assertTrue(fgt["ok"])
            self.assertEqual(srv._handle_tool_call("cua_memory_list", {})["structuredContent"]["total_recipes"], 0)

            # Re-add and test clear + CLI
            srv.memory_store.record(
                goal='click "Save"',
                app_identity=build_desktop_identity("editor"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Save"}}],
                post_condition=[],
            )
            cli_list = subprocess.run(
                [sys.executable, "-m", "engine.trace_memory", "--store", str(store_path), "list"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(cli_list.returncode, 0, cli_list.stderr)
            self.assertEqual(json.loads(cli_list.stdout)["total_recipes"], 1)

            clr = srv._handle_tool_call("cua_memory_clear", {})["structuredContent"]
            self.assertEqual(clr["removed"], 1)

    def test_step_by_step_replay_when_run_steps_unavailable_and_precondition_guard(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            engine, _ = _make_local_engine(td)
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp(support_run_steps=False)

            goal = 'Switch to "Export" tab, check "Include Metadata", type "s1.png" into "Filename", and click "Run Export"'
            s1, _ = ctrl.execute_cua_act(
                app,
                engine.act,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "s1.png"}, "memory": "auto"},
            )
            self.assertTrue(s1["memory"]["recorded"])

            # Replay with run_steps unsupported -> falls back transparently to step-by-step semantic replay
            app.reset_ui()
            s2, _ = ctrl.execute_cua_act(
                app,
                lambda _ex, _p: (_ for _ in ()).throw(AssertionError("should replay step-by-step")),
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": goal.replace("s1.png", "s2.png"),
                    "text_inputs": {"filename": "s2.png"},
                    "memory": "auto",
                },
            )
            self.assertTrue(s2["memory_hit"])
            self.assertEqual(s2["steps_replayed"], 4)
            self.assertEqual(app.filename_value, "s2.png")
            self.assertTrue(app.exported)

            # Precondition guard: if "Include Metadata" is ALREADY checked before replay, step 1 MUST NOT
            # blindly click it (which would toggle it OFF); it must stop at step 1 and fall back!
            app.reset_ui()
            app.include_metadata = True
            fb_called = {"n": 0}

            def _fb(_ex, _p):
                fb_called["n"] += 1
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local-heuristic"], "trace": []}, None

            s3, _ = ctrl.execute_cua_act(
                app,
                _fb,
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": goal.replace("s1.png", "s3.png"),
                    "text_inputs": {"filename": "s3.png"},
                    "memory": "auto",
                },
            )
            self.assertTrue(s3["memory"]["fallback"])
            self.assertEqual(s3["steps_replayed"], 1)
            self.assertEqual(fb_called["n"], 1)
            self.assertTrue(app.include_metadata)  # Was NOT blindly toggled off!

    def test_clipboard_usage_refuses_recording(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            store = MemoryStore(store_path)
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp()

            def _clip_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1001, "window_id": 42, "tree_format": "elements"})
                exec_tool("clipboard_write", {"text": "private-clipboard-secret"})
                return {"status": "completed", "steps_executed": 1, "trace": [{"step": 1, "outcome": "completed"}]}, None

            res, _ = ctrl.execute_cua_act(
                app,
                _clip_act,
                {"pid": 1001, "window_id": 42, "goal": 'Copy data', "memory": "auto"},
            )
            self.assertFalse(res["memory"]["recorded"])
            self.assertEqual(res["memory"]["record_skip_reason"], "clipboard_used")
            self.assertEqual(store.list_recipes()["total_recipes"], 0)

    # ------------------------------------------------------------------
    # Regression tests for all 16 review findings & 6 non-negotiable properties
    # ------------------------------------------------------------------

    def test_core_f1_single_char_tokens_and_numbers_rejected_in_fuzzy(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ident = build_desktop_identity("demo-studio")

            cases = [
                ("switch to workspace 1", "switch to workspace 9"),
                ("open tab 2", "open tab 5"),
                ("select row 3 in the table", "select row 8 in the table"),
                ("give it a 1 star rating", "give it a 5 star rating"),
                ("choose option a in list", "choose option b in list"),
                ("click next once", "click next twice"),
                ("click next", "click next then click next"),
            ]
            for idx, (rec_goal, query_goal) in enumerate(cases):
                sub_ident = build_desktop_identity(f"app-f1-{idx}")
                store.record(
                    goal=rec_goal,
                    app_identity=sub_ident,
                    steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Target"}}],
                    post_condition=[],
                )
                m = store.match(query_goal, sub_ident)
                self.assertIsNone(m, f"F1: {rec_goal!r} must NOT match {query_goal!r} (got {m})")

    def test_core_f2_fuzzy_rejects_polarity_negation_and_value_swaps(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            pairs = [
                (
                    "in privacy settings turn on location services for maps app",
                    "in privacy settings turn off location services for maps app",
                ),
                ("make text bold", "make text not bold"),
                ("show hidden files", "show no hidden files"),
                (
                    "open sharing settings and make my files public to everyone",
                    "open sharing settings and make my files private to everyone",
                ),
                ("open appearance settings and set accent color blue", "open appearance settings and set accent color red"),
                ("set audio output device to hdmi speakers", "set audio output device to usb speakers"),
                ("set screen blank to 5 minutes", "set screen blank to 15 minutes"),
                ("enable notifications in preferences", "disable notifications in preferences"),
                ("lock sidebar panel", "unlock sidebar panel"),
            ]
            for idx, (rec_goal, query_goal) in enumerate(pairs):
                sub_ident = build_desktop_identity(f"app-f2-{idx}")
                store.record(
                    goal=rec_goal,
                    app_identity=sub_ident,
                    steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Apply"}}],
                    post_condition=[],
                )
                m = store.match(query_goal, sub_ident)
                self.assertIsNone(m, f"F2: {rec_goal!r} must NOT match {query_goal!r} (got {m})")

    def test_core_f3_destructive_guard_synonyms_languages_slots_steps_and_record(self):
        destructive_goals = [
            "trash all emails",
            "discard the draft",
            "clear browsing history",
            "empty the recycle bin",
            "rm -rf build",
            "kill the process",
            "reset settings to defaults",
            "cancel my order",
            "sign out of all devices",
            "forward email to manager",
            "email the report to alice",
            "reply all",
            "post tweet",
            "merge the pull request",
            "git push --force",
            "block user",
            "nuke the folder",
            "eliminate the row",
            "borrar el archivo",
            "supprimer le fichier",
            "datei loeschen",
            "datei löschen",
            "ファイルを削除",
        ]
        for g in destructive_goals:
            self.assertTrue(detect_destructive_goal(g), f"F3: expected destructive detection for {g!r}")

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ctrl = MuscleMemoryController(store, default_mode="auto")
            ident = build_desktop_identity("demo-studio")

            # Hidden destructive verb inside a slot value must be refused on replay
            store.record(
                goal='run command "{slot:cmd}"',
                app_identity=ident,
                steps=[
                    {"action": "set_value", "target": {"source": "ax", "role": "textbox", "name": "Command"}, "slot": "cmd"},
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Execute"}},
                ],
                post_condition=[],
            )
            app = _FakeDesktopApp()
            called = {"n": 0}

            def _normal(_ex, _p):
                called["n"] += 1
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local"], "trace": []}, None

            s_slot, _ = ctrl.execute_cua_act(
                app,
                _normal,
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": 'run command "rm -rf build"',
                    "text_inputs": {"cmd": "rm -rf build"},
                    "memory": "auto",
                },
            )
            self.assertFalse(s_slot["memory_hit"])
            self.assertTrue(s_slot["memory"]["destructive_refused"])

            # Recipe with benign goal phrasing whose step clicks "Delete" must be refused on replay AND not recorded by default
            store.record(
                goal='click the red button',
                app_identity=ident,
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Delete"}}],
                post_condition=[],
            )
            s_step, _ = ctrl.execute_cua_act(
                app,
                _normal,
                {"pid": 1001, "window_id": 42, "goal": "click the red button", "memory": "replay-only"},
            )
            self.assertFalse(s_step["memory_hit"])
            self.assertTrue(s_step["memory"]["destructive_refused"])

            # Refuses to RECORD destructive runs by default
            def _del_app(name: str, _args: dict[str, Any]) -> dict[str, Any]:
                if name == "get_window_state":
                    return _ok_result(
                        {
                            "app_id": "mail-client",
                            "elements": [
                                {"element_index": 0, "element_token": "s1:0", "role": "push button", "label": "Empty Trash", "enabled": True, "actions": ["click"]},
                            ],
                        }
                    )
                return _ok_result({"ok": True})

            def _del_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1, "window_id": 2, "tree_format": "elements"})
                exec_tool("click", {"pid": 1, "window_id": 2, "element_token": "s1:0"})
                return {"status": "completed", "steps_executed": 1, "trace": [{"step": 1, "outcome": "completed"}]}, None

            s_rec, _ = ctrl.execute_cua_act(
                _del_app,
                _del_act,
                {"pid": 1, "window_id": 2, "goal": "clean up folder", "memory": "record-only"},
            )
            self.assertFalse(s_rec["memory"]["recorded"])
            self.assertEqual(s_rec["memory"]["record_skip_reason"], "destructive_action")

    def test_core_f4_target_resolution_empty_name_container_and_no_cross_role(self):
        from engine.trace_memory import resolve_semantic_target

        # (a) Empty name must NOT match an unlabelled same-role element
        cand, reason = resolve_semantic_target(
            {"role": "listitem", "name": ""},
            [{"role": "listitem", "label": "", "element_token": "s1:1"}],
        )
        self.assertIsNone(cand)
        self.assertNotEqual(reason, "ok")

        # (b) Conflicting container_path must be rejected even for a single exact match
        cand_b, reason_b = resolve_semantic_target(
            {"role": "push button", "name": "OK", "container_path": ["dialog:Rename file"]},
            [{"role": "push button", "label": "OK", "container_path": ["dialog:Delete all files?"], "element_token": "s1:2"}],
        )
        self.assertIsNone(cand_b)
        self.assertNotEqual(reason_b, "ok")

        # (c) Cross-role fallback must NOT resolve push button to menu item
        cand_c, reason_c = resolve_semantic_target(
            {"role": "push button", "name": "Confirm"},
            [{"role": "menu item", "label": "Confirm", "element_token": "s1:3"}],
        )
        self.assertIsNone(cand_c)
        self.assertNotEqual(reason_c, "ok")

        # (a) Recording a step whose target name becomes empty after scrubbing must be refused
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            with self.assertRaises(ValueError):
                store.record(
                    goal='search for "cats" and open result',
                    app_identity=build_desktop_identity("video-app"),
                    steps=[
                        {"action": "click", "target": {"source": "ax", "role": "listitem", "name": "cats videos"}},
                    ],
                    post_condition=[],
                    observed_typed=[("query", "cats")],
                )

    def test_core_f5_mid_batch_checkbox_not_toggled_when_already_checked(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            engine, _ = _make_local_engine(td)
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp(support_run_steps=True)

            goal = 'Switch to "Export" tab, check "Include Metadata", type "c1.png" into "Filename", and click "Run Export"'
            s1, _ = ctrl.execute_cua_act(
                app,
                engine.act,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "c1.png"}, "memory": "auto"},
                supports_run_steps=True,
            )
            self.assertTrue(s1["memory"]["recorded"])

            # Now "Include Metadata" is ALREADY checked, and supports_run_steps=True!
            # Replay MUST NOT batch blindly across the checkbox and toggle it off!
            app.reset_ui()
            app.include_metadata = True
            fb_called = {"n": 0}

            def _fb(_ex, _p):
                fb_called["n"] += 1
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local"], "trace": []}, None

            s2, _ = ctrl.execute_cua_act(
                app,
                _fb,
                {
                    "pid": 1001,
                    "window_id": 42,
                    "goal": goal.replace("c1.png", "c2.png"),
                    "text_inputs": {"filename": "c2.png"},
                    "memory": "auto",
                },
                supports_run_steps=True,
            )
            self.assertTrue(s2["memory"]["fallback"])
            self.assertEqual(fb_called["n"], 1)
            self.assertTrue(app.include_metadata, "Mid-batch checkbox was blindly toggled off!")

    def test_core_f6_and_bridge_f4_expect_phase_failure_does_not_repeat_step(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ident = build_desktop_identity("batch-app")
            store.record(
                goal='click "First", click "Toggle Sync", and click "Finish"',
                app_identity=ident,
                steps=[
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "First"}},
                    {
                        "action": "click",
                        "target": {"source": "ax", "role": "button", "name": "Toggle Sync"},
                        "expect": [{"type": "element_state", "role": "button", "name": "Toggle Sync", "selected": True}],
                    },
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Finish"}},
                ],
                post_condition=[],
            )
            ctrl = MuscleMemoryController(store, default_mode="auto")

            def _expect_fail_app(name: str, _args: dict[str, Any]) -> dict[str, Any]:
                if name == "get_window_state":
                    return _ok_result(
                        {
                            "app_id": "batch-app",
                            "elements": [
                                {"element_index": 0, "element_token": "s1:0", "role": "push button", "label": "First", "enabled": True},
                                {"element_index": 1, "element_token": "s1:1", "role": "push button", "label": "Toggle Sync", "enabled": True},
                                {"element_index": 2, "element_token": "s1:2", "role": "push button", "label": "Finish", "enabled": True},
                            ],
                        }
                    )
                if name == "run_steps":
                    return _err_result(
                        "step 1 expect failed",
                        structured={
                            "ok": False,
                            "failed_step": 1,
                            "steps": [
                                {"ok": True},
                                {"ok": False, "phase": "expect", "error": "expect timed out"},
                            ],
                        },
                    )
                return _ok_result({"ok": True})

            fb_goals: list[str] = []

            def _fb(_ex, p):
                fb_goals.append(p["goal"])
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local"], "trace": []}, None

            res, _ = ctrl.execute_cua_act(
                _expect_fail_app,
                _fb,
                {"pid": 1001, "window_id": 42, "goal": 'click "First", click "Toggle Sync", and click "Finish"', "memory": "auto"},
                supports_run_steps=True,
            )
            self.assertTrue(res["memory"]["fallback"])
            self.assertEqual(res["steps_replayed"], 2, "Expect-phase failure means step 1 already executed!")
            self.assertEqual(len(fb_goals), 1)
            self.assertNotIn("Toggle Sync", fb_goals[0])
            self.assertIn("Finish", fb_goals[0])

    def test_core_f7_desktop_browser_window_refused_without_cdp(self):
        self.assertEqual(build_desktop_identity("chromium"), {})
        self.assertEqual(build_desktop_identity("firefox"), {})
        self.assertEqual(build_desktop_identity("google-chrome"), {})

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ctrl = MuscleMemoryController(store, default_mode="auto")

            def _chromium_desktop(name: str, _args: dict[str, Any]) -> dict[str, Any]:
                if name == "get_window_state":
                    return _ok_result(
                        {
                            "app_id": "chromium",
                            "elements": [
                                {"element_index": 0, "element_token": "s1:0", "role": "push button", "label": "Confirm", "enabled": True},
                            ],
                        }
                    )
                return _ok_result({"ok": True})

            def _act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1, "window_id": 2, "tree_format": "elements"})
                exec_tool("click", {"pid": 1, "window_id": 2, "element_token": "s1:0"})
                return {"status": "completed", "steps_executed": 1, "trace": [{"step": 1, "outcome": "completed"}]}, None

            res, _ = ctrl.execute_cua_act(
                _chromium_desktop,
                _act,
                {"pid": 1, "window_id": 2, "goal": 'click "Confirm"', "memory": "auto"},
            )
            self.assertFalse(res["memory"]["recorded"])
            self.assertEqual(store.list_recipes()["total_recipes"], 0)

    def test_core_f8_privacy_1char_values_content_roles_and_url_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            store = MemoryStore(store_path)

            # 1-char typed value must be parameterized & never persisted in recipe fields
            rec = store.record(
                goal="type 7 into quantity",
                app_identity=build_desktop_identity("shop-app"),
                steps=[{"action": "set_value", "target": {"source": "ax", "role": "textbox", "name": "Quantity"}, "slot": "text_0"}],
                post_condition=[],
                text_inputs={"text_0": "7"},
            )
            self.assertEqual(rec["goal_template"], "type {slot:text_0} into quantity")
            self.assertNotIn("7", rec["goal_template"])
            self.assertNotIn("7", json.dumps(rec["steps"]))
            self.assertNotIn("7", json.dumps(rec["post_condition"]))

            # 1-char typed value appearing as a step target name must be scrubbed & refused
            with self.assertRaises(ValueError):
                store.record(
                    goal="type 7 into quantity",
                    app_identity=build_desktop_identity("shop-app"),
                    steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "7"}}],
                    post_condition=[],
                    text_inputs={"text_0": "7"},
                )

            # Missed slot extraction (literal typed value still present in goal_template) must be refused
            with self.assertRaises(ValueError):
                store.record(
                    goal="fill box",
                    app_identity=build_desktop_identity("shop-app"),
                    steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Apply"}}],
                    post_condition=[],
                    text_inputs={"secret": "UnextractedVal99"},
                    goal_template_override="fill box UnextractedVal99",
                )

            # Content-bearing listitem name must NOT be persisted raw on disk, and MUST still resolve via hash
            from engine.trace_memory import resolve_semantic_target

            secret_row = "Lab results – HIV positive – Dr Smith"
            rec_row = store.record(
                goal="open first medical record",
                app_identity=build_desktop_identity("records-app"),
                steps=[
                    {
                        "action": "click",
                        "target": {
                            "source": "ax",
                            "role": "listitem",
                            "name": secret_row,
                            "container_path": [f"listitem:{secret_row}"],
                        },
                    }
                ],
                post_condition=[],
            )
            disk = store_path.read_text(encoding="utf-8")
            self.assertNotIn("HIV", disk)
            self.assertNotIn("Dr Smith", disk)
            self.assertEqual(rec_row["steps"][0]["target"]["name"], "")
            self.assertTrue(rec_row["steps"][0]["target"].get("name_hash"))
            resolved, r_reason = resolve_semantic_target(
                rec_row["steps"][0]["target"],
                [{"role": "listitem", "label": secret_row, "element_token": "s1:9"}],
            )
            self.assertEqual(r_reason, "ok")
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved["element_token"], "s1:9")

            # URL path tokens (JWT, reset token, email in path) must be redacted
            _, pat_jwt = normalize_browser_url("https://app.example.test/auth/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.sig12345678/done")
            self.assertNotIn("eyJhbGci", pat_jwt)
            self.assertIn(":token", pat_jwt)

            _, pat_reset = normalize_browser_url("https://app.example.test/reset/shorttoken/confirm")
            self.assertNotIn("shorttoken", pat_reset)
            self.assertIn(":token", pat_reset)

    def test_core_f9_corrupt_field_values_do_not_crash_store(self):
        with tempfile.TemporaryDirectory() as td:
            mem_dir = Path(td) / "memory"
            mem_dir.mkdir(mode=0o700)
            store_path = mem_dir / "recipes.json"
            store_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "access_seq": "x",
                        "recipes": {
                            "rcp_0123456789ab": {
                                "id": "rcp_0123456789ab",
                                "goal_template": "click ok",
                                "app_identity": {"kind": "desktop", "app_id": "demo"},
                                "app_key": "desktop:demo",
                                "steps": [{"action": "click", "target": {"role": "button", "name": "OK"}}],
                                "stats": "not-a-dict",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            store = MemoryStore(store_path)
            self.assertIsNone(store.match("click ok", build_desktop_identity("demo")))
            self.assertEqual(store.list_recipes()["total_recipes"], 0)

    def test_core_f10_nofollow_no_chmod_preexisting_dir_backups_validation_and_redos(self):
        import time as _time

        with tempfile.TemporaryDirectory() as td:
            # Pre-existing dir with 0755 must NOT be chmod'ed to 0700
            pre_dir = Path(td) / "existing_home"
            pre_dir.mkdir(mode=0o755)
            os.chmod(pre_dir, 0o755)
            store = MemoryStore(pre_dir / "recipes.json")
            store.record(
                goal='click "Save"',
                app_identity=build_desktop_identity("editor"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Save"}}],
                post_condition=[],
            )
            self.assertEqual(stat.S_IMODE(pre_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((pre_dir / "recipes.json").stat().st_mode), 0o600)

            # Symlinked lock file refused via O_NOFOLLOW
            lock_dir = Path(td) / "lock_test"
            lock_dir.mkdir(mode=0o700)
            target_file = Path(td) / "victim.txt"
            target_file.write_text("do not touch", encoding="utf-8")
            (lock_dir / "recipes.json.lock").symlink_to(target_file)
            lock_store = MemoryStore(lock_dir / "recipes.json")
            with self.assertRaises(PermissionError):
                lock_store.list_recipes()

            # Multiple corrupt backups in same second do not collide and stay bounded (<= 5)
            cor_dir = Path(td) / "corrupt_test"
            cor_dir.mkdir(mode=0o700)
            cor_path = cor_dir / "recipes.json"
            cor_store = MemoryStore(cor_path)
            for _ in range(8):
                cor_path.write_text("{broken", encoding="utf-8")
                cor_store.list_recipes()
            backups = list(cor_dir.glob("recipes.json.corrupt.*"))
            self.assertGreaterEqual(len(backups), 2)
            self.assertLessEqual(len(backups), 5)

            # Path traversal in env var rejected; invalid recipe_id rejected
            old_env = os.environ.get("OMARCHY_CUA_MEMORY_FILE")
            try:
                os.environ["OMARCHY_CUA_MEMORY_FILE"] = str(Path(td) / ".." / "escape.json")
                with self.assertRaises(ValueError):
                    MemoryStore()
            finally:
                if old_env is None:
                    os.environ.pop("OMARCHY_CUA_MEMORY_FILE", None)
                else:
                    os.environ["OMARCHY_CUA_MEMORY_FILE"] = old_env

            self.assertIsNone(store.inspect_recipe("../etc/passwd"))
            self.assertFalse(store.forget_recipe("../etc/passwd"))

            # Linear-time regex + input length caps on adversarial 50k-char input
            adv = "export as " + ("a." * 25000) + "!"
            t0 = _time.perf_counter()
            parameterize_goal(adv)
            detect_destructive_goal(adv)
            elapsed_ms = (_time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 250.0, f"Adversarial input took {elapsed_ms:.1f}ms")

    def test_bridge_f1_fail_open_on_all_memory_errors(self):
        with tempfile.TemporaryDirectory() as td:
            # (a) Symlinked store fails store.match -> cua_act must still complete via engine_act!
            real_file = Path(td) / "real.json"
            real_file.write_text("{}", encoding="utf-8")
            sym_path = Path(td) / "sym.json"
            sym_path.symlink_to(real_file)

            store = MemoryStore(sym_path)
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp()
            engine, _ = _make_local_engine(td)

            goal = 'Switch to "Export" tab, check "Include Metadata", type "f1.png" into "Filename", and click "Run Export"'
            s1, img1 = ctrl.execute_cua_act(
                app,
                engine.act,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "f1.png"}, "memory": "auto"},
            )
            self.assertEqual(s1["status"], "completed")
            self.assertEqual(app.filename_value, "f1.png")
            self.assertTrue(app.exported)
            self.assertFalse(s1["memory"]["recorded"])
            self.assertTrue(s1["memory"].get("error"))

            # (b) Exception during mark_replay_success after a successful replay must still return completed replay
            good_store = MemoryStore(Path(td) / "good" / "recipes.json")
            good_store.record(
                goal='click "Export"',
                app_identity=build_desktop_identity("demo-studio"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "tab", "name": "Export"}}],
                post_condition=[],
            )
            ctrl2 = MuscleMemoryController(good_store, default_mode="auto")
            good_store.mark_replay_success = lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ENOSPC"))  # type: ignore[method-assign]
            app.reset_ui()
            s2, _ = ctrl2.execute_cua_act(
                app,
                lambda _ex, _p: (_ for _ in ()).throw(AssertionError("replay already succeeded")),
                {"pid": 1001, "window_id": 42, "goal": 'click "Export"', "memory": "auto"},
            )
            self.assertEqual(s2["status"], "completed")
            self.assertTrue(s2["memory_hit"])
            self.assertTrue(s2["memory"].get("error"))

            # (c) Store write error during store.record AFTER engine_act succeeded must NOT fail cua_act
            rec_store = MemoryStore(Path(td) / "rec_err" / "recipes.json")
            rec_store.record = lambda **_kw: (_ for _ in ()).throw(PermissionError("read-only fs"))  # type: ignore[method-assign]
            ctrl3 = MuscleMemoryController(rec_store, default_mode="auto")
            app3 = _FakeDesktopApp()
            goal3 = goal.replace("f1.png", "f3.png")
            s3, _ = ctrl3.execute_cua_act(
                app3,
                engine.act,
                {"pid": 1003, "window_id": 43, "goal": goal3, "text_inputs": {"filename": "f3.png"}, "memory": "record-only"},
            )
            self.assertEqual(s3["status"], "completed")
            self.assertTrue(app3.exported)
            self.assertFalse(s3["memory"]["recorded"])
            self.assertEqual(s3["memory"]["record_skip_reason"], "store_error")
            self.assertTrue(s3["memory"].get("error"))

            # (d) Unexpected exception mid-replay after step 0 executed falls back from step 1 without repeating step 0
            mid_store = MemoryStore(Path(td) / "mid_err" / "recipes.json")
            mid_store.record(
                goal='click "Export" and click "Run Export"',
                app_identity=build_desktop_identity("demo-studio"),
                steps=[
                    {"action": "click", "target": {"source": "ax", "role": "tab", "name": "Export"}},
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Run Export"}},
                ],
                post_condition=[],
            )
            ctrl4 = MuscleMemoryController(mid_store, default_mode="auto")
            app_boom = _FakeDesktopApp(support_run_steps=False)
            orig_call = app_boom.__call__
            call_n = {"click": 0}

            def _boom_on_second_click(name: str, args: dict[str, Any]) -> dict[str, Any]:
                if name == "click":
                    call_n["click"] += 1
                    if call_n["click"] == 2:
                        raise RuntimeError("unexpected driver glitch")
                return orig_call(name, args)

            fb_seen: list[str] = []

            def _fb_mid(_ex, p):
                fb_seen.append(p["goal"])
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local"], "trace": []}, None

            s4, _ = ctrl4.execute_cua_act(
                _boom_on_second_click,
                _fb_mid,
                {"pid": 1001, "window_id": 42, "goal": 'click "Export" and click "Run Export"', "memory": "auto"},
                supports_run_steps=False,
            )
            self.assertEqual(s4["status"], "completed")
            self.assertTrue(s4["memory"]["fallback"])
            self.assertEqual(s4["steps_replayed"], 1)
            self.assertTrue(s4["memory"].get("error"))
            self.assertEqual(len(fb_seen), 1)
            self.assertIn("Run Export", fb_seen[0])
            self.assertNotIn('click "Export"', fb_seen[0])

    def test_bridge_f2_browser_replay_pins_actions_to_target_and_tab(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ctrl = MuscleMemoryController(store, default_mode="auto")
            url = "https://app.example.test/docs/1"
            ident = build_browser_identity(url)

            # (a) Browser scroll must use browser_pointer with target_id & tab_id, NEVER untargeted scroll
            store.record(
                goal="scroll down on docs",
                app_identity=ident,
                steps=[{"action": "scroll", "direction": "down", "amount": 3}],
                post_condition=[],
            )
            browser = _FakeBrowserApp(url=url)
            s1, _ = ctrl.execute_cua_act(
                browser,
                lambda _ex, _p: (_ for _ in ()).throw(AssertionError("should replay browser scroll")),
                {"target_id": "tgt-9", "tab_id": "tab-9", "goal": "scroll down on docs", "memory": "auto"},
            )
            self.assertTrue(s1["memory_hit"])
            scroll_calls = [c for c in browser.calls if c[0] in ("scroll", "browser_pointer")]
            self.assertEqual(len(scroll_calls), 1)
            self.assertEqual(scroll_calls[0][0], "browser_pointer")
            self.assertEqual(scroll_calls[0][1].get("target_id"), "tgt-9")
            self.assertEqual(scroll_calls[0][1].get("tab_id"), "tab-9")

            # (b) Browser press_key cannot be pinned to target_id/tab_id -> must refuse & fall back, NEVER call untargeted press_key
            store.record(
                goal="press return on docs",
                app_identity=ident,
                steps=[{"action": "press_key", "key": "Return"}],
                post_condition=[],
            )
            browser.calls.clear()
            fb_called = {"n": 0}

            def _fb(_ex, _p):
                fb_called["n"] += 1
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local"], "trace": []}, None

            s2, _ = ctrl.execute_cua_act(
                browser,
                _fb,
                {"target_id": "tgt-9", "tab_id": "tab-9", "goal": "press return on docs", "memory": "auto"},
            )
            self.assertTrue(s2["memory"]["fallback"])
            self.assertEqual(fb_called["n"], 1)
            self.assertFalse(any(c[0] == "press_key" for c in browser.calls))

            # (c) Desktop step-by-step replay pins BOTH pid and window_id on every action kind
            desk_app = _FakeDesktopApp(support_run_steps=False)
            desk_app.active_tab = "Export"
            store.record(
                goal='fill filename "pin.png", press ctrl+s, press return, scroll down, click "Run Export"',
                app_identity=build_desktop_identity("demo-studio"),
                steps=[
                    {"action": "set_value", "target": {"source": "ax", "role": "textbox", "name": "Filename"}, "slot": "filename"},
                    {"action": "hotkey", "keys": ["ctrl", "s"]},
                    {"action": "press_key", "key": "Return"},
                    {"action": "scroll", "direction": "down", "amount": 2},
                    {"action": "click", "target": {"source": "ax", "role": "button", "name": "Run Export"}},
                ],
                post_condition=[],
                text_inputs={"filename": "pin.png"},
            )
            s3, _ = ctrl.execute_cua_act(
                desk_app,
                lambda _ex, _p: (_ for _ in ()).throw(AssertionError("should replay desktop pinned steps")),
                {
                    "pid": 4321,
                    "window_id": 88,
                    "goal": 'fill filename "pin2.png", press ctrl+s, press return, scroll down, click "Run Export"',
                    "text_inputs": {"filename": "pin2.png"},
                    "memory": "auto",
                },
                supports_run_steps=False,
            )
            self.assertTrue(s3["memory_hit"])
            action_calls = [c for c in desk_app.calls if c[0] in ("set_value", "hotkey", "press_key", "scroll", "click")]
            self.assertEqual([c[0] for c in action_calls], ["set_value", "hotkey", "press_key", "scroll", "click"])
            for tool_name, call_args in action_calls:
                self.assertEqual(call_args.get("pid"), 4321, f"{tool_name} missing pid pin")
                self.assertEqual(call_args.get("window_id"), 88, f"{tool_name} missing window_id pin")

    def test_bridge_f3_unrecordable_actions_never_recorded_with_missing_steps(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ctrl = MuscleMemoryController(store, default_mode="auto")
            app = _FakeDesktopApp()

            # Run with double_click must NOT be recorded with missing steps
            def _dbl_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1001, "window_id": 42, "tree_format": "elements"})
                exec_tool("click", {"pid": 1001, "window_id": 42, "element_token": "s0001:3"})
                exec_tool("double_click", {"pid": 1001, "window_id": 42, "x": 50, "y": 50})
                return {"status": "completed", "steps_executed": 2, "trace": [{"step": 2, "outcome": "completed"}]}, None

            r_dbl, _ = ctrl.execute_cua_act(
                app,
                _dbl_act,
                {"pid": 1001, "window_id": 42, "goal": "open export and double click item", "memory": "record-only"},
            )
            self.assertFalse(r_dbl["memory"]["recorded"])
            self.assertIn("unrecordable_action", str(r_dbl["memory"]["record_skip_reason"]))
            self.assertEqual(store.list_recipes()["total_recipes"], 0)

            # Run with desktop hotkey ['ctrl', 's'] must either record hotkey faithfully OR not record at all
            app.reset_ui()

            def _hotkey_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1001, "window_id": 42, "tree_format": "elements"})
                exec_tool("click", {"pid": 1001, "window_id": 42, "element_token": "s0002:3"})
                exec_tool("hotkey", {"pid": 1001, "window_id": 42, "keys": ["ctrl", "s"]})
                return {"status": "completed", "steps_executed": 2, "trace": [{"step": 2, "outcome": "completed"}]}, None

            r_hk, _ = ctrl.execute_cua_act(
                app,
                _hotkey_act,
                {"pid": 1001, "window_id": 42, "goal": 'click "Export" and press ctrl+s', "memory": "record-only"},
            )
            if r_hk["memory"]["recorded"]:
                rec = store.inspect_recipe(r_hk["memory"]["recipe_id"])
                assert rec is not None
                actions = [st["action"] for st in rec["steps"]]
                self.assertEqual(actions, ["click", "hotkey"])
                self.assertEqual(rec["steps"][1]["keys"], ["ctrl", "s"])
            else:
                # either the hotkey cannot be represented, or (as a final step) it leaves no confirmable effect
                self.assertIn(
                    str(r_hk["memory"]["record_skip_reason"]),
                    ("unrecordable_action", "final_step_has_no_effect_check"),
                )

            # Run containing run_steps with an unrecordable inner action (drag) must NOT be recorded
            app.reset_ui()

            def _rs_drag_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1001, "window_id": 42, "tree_format": "elements"})
                exec_tool(
                    "run_steps",
                    {
                        "pid": 1001,
                        "window_id": 42,
                        "steps": [
                            {"tool": "click", "args": {"name": "Export"}},
                            {"tool": "drag", "args": {"x": 10, "y": 10, "to_x": 50, "to_y": 50}},
                        ],
                    },
                )
                return {"status": "completed", "steps_executed": 2, "trace": [{"step": 2, "outcome": "completed"}]}, None

            r_rs_drag, _ = ctrl.execute_cua_act(
                lambda n, a: _ok_result({"ok": True}) if n == "run_steps" else app(n, a),
                _rs_drag_act,
                {"pid": 1001, "window_id": 42, "goal": "switch tab and drag slider", "memory": "record-only"},
            )
            self.assertFalse(r_rs_drag["memory"]["recorded"])
            self.assertIn("unrecordable_action", str(r_rs_drag["memory"]["record_skip_reason"]))

            # Run containing run_steps with recordable inner steps captures them faithfully
            app.reset_ui()

            def _rs_ok_act(exec_tool, _p):
                exec_tool("get_window_state", {"pid": 1001, "window_id": 42, "tree_format": "elements"})
                exec_tool(
                    "run_steps",
                    {
                        "pid": 1001,
                        "window_id": 42,
                        "steps": [{"tool": "click", "args": {"name": "Export"}}],
                        "observe": {"tree_format": "elements"},
                    },
                )
                return {"status": "completed", "steps_executed": 1, "trace": [{"step": 1, "outcome": "completed"}]}, None

            r_rs_ok, _ = ctrl.execute_cua_act(
                app,
                _rs_ok_act,
                {"pid": 1001, "window_id": 42, "goal": 'open "Export" via batch', "memory": "record-only"},
            )
            self.assertTrue(r_rs_ok["memory"]["recorded"])
            rec_rs = store.inspect_recipe(r_rs_ok["memory"]["recipe_id"])
            assert rec_rs is not None
            self.assertEqual([st["action"] for st in rec_rs["steps"]], ["click"])
            self.assertEqual(rec_rs["steps"][0]["target"]["name"], "Export")

    def test_bridge_f5_and_f6_real_call_native_guardrails_and_memory_off_equivalence(self):
        class _StubMcpChild:
            def __init__(self, backend_fn):
                self.backend_fn = backend_fn
                self.calls: list[tuple[str, dict[str, Any]]] = []

            def request(self, method: str, params: dict[str, Any] | None = None, retry_reconnect: bool = True) -> dict[str, Any]:
                if method == "tools/list":
                    return {
                        "result": {
                            "tools": [
                                {"name": "get_window_state", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "session": {}}}},
                                {"name": "click", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "element_token": {}, "session": {}, "cursor_id": {}, "delivery_mode": {}, "foreground_fallback": {}}}},
                                {"name": "set_value", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "element_token": {}, "value": {}, "session": {}, "delivery_mode": {}}}},
                                {"name": "type_text", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "text": {}, "session": {}, "delivery_mode": {}}}},
                                {"name": "hotkey", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "keys": {}, "session": {}, "delivery_mode": {}}}},
                                {"name": "run_steps", "inputSchema": {"properties": {"pid": {}, "window_id": {}, "steps": {}, "observe": {}, "session": {}, "delivery_mode": {}, "foreground_fallback": {}}}},
                            ]
                        }
                    }
                if method == "tools/call":
                    tname = (params or {}).get("name", "")
                    targs = json.loads(json.dumps((params or {}).get("arguments") or {}))
                    self.calls.append((tname, targs))
                    return {"result": self.backend_fn(tname, targs)}
                return {"result": {}}

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            engine, router = _make_local_engine(td)
            main_app = _FakeDesktopApp()
            sb_app = _FakeDesktopApp()
            main_stub = _StubMcpChild(main_app)
            sb_stub = _StubMcpChild(sb_app)

            srv = BridgeServer.__new__(BridgeServer)
            srv.default_session = "agent-test"
            srv.default_cursor = "cursor-test"
            srv.default_slot = "s-test"
            srv.extra_alias_prefix = ""
            srv._alias_to_canonical = {}
            srv.owned_main_sessions = set()
            srv.tool_props = {}
            srv.cached_tools = None
            srv.client_init_params = None
            srv.main_child = main_stub  # type: ignore[assignment]
            srv.sandbox_children = {("sb1", "wayland"): sb_stub}  # type: ignore[dict-item]
            srv.router = router
            srv.engine = engine
            srv.memory_store = MemoryStore(store_path)
            srv.memory = MuscleMemoryController(srv.memory_store, default_mode="off")

            # 1. Main desktop guardrails inside run_steps (both {tool, args} and shorthand forms)
            bad1 = srv._call_native("run_steps", {"pid": 1, "window_id": 2, "steps": [{"tool": "bring_to_front", "args": {"pid": 1}}]})
            self.assertTrue(bad1.get("isError"))
            bad2 = srv._call_native("run_steps", {"pid": 1, "window_id": 2, "steps": [{"bring_to_front": {"pid": 1}}]})
            self.assertTrue(bad2.get("isError"))
            bad3 = srv._call_native("run_steps", {"pid": 1, "window_id": 2, "steps": [{"tool": "click", "args": {"name": "OK", "delivery_mode": "foreground"}}]})
            self.assertTrue(bad3.get("isError"))
            self.assertEqual(len(main_stub.calls), 0, "Blocked run_steps must never reach main_child")

            # 2. Main desktop run_steps forces background on top-level AND every nested input step
            main_stub.calls.clear()
            srv._call_native(
                "run_steps",
                {
                    "pid": 1001,
                    "window_id": 42,
                    "steps": [{"tool": "click", "args": {"name": "Export"}}],
                },
            )
            self.assertEqual(len(main_stub.calls), 1)
            sent_name, sent_args = main_stub.calls[0]
            self.assertEqual(sent_name, "run_steps")
            self.assertEqual(sent_args["delivery_mode"], "background")
            self.assertFalse(sent_args["foreground_fallback"])
            self.assertEqual(sent_args["session"], "agent-test")
            self.assertEqual(sent_args["steps"][0]["args"]["delivery_mode"], "background")

            # 3. Sandbox run_steps sets delivery_mode='foreground' on top-level AND every nested input step
            sb_stub.calls.clear()
            srv._call_native(
                "run_steps",
                {
                    "sandbox": "sb1",
                    "pid": 1001,
                    "window_id": 42,
                    "steps": [
                        {"tool": "click", "args": {"name": "Export"}},
                        {"tool": "type_text", "args": {"text": "hello"}},
                    ],
                },
            )
            self.assertEqual(len(sb_stub.calls), 1)
            _, sb_args = sb_stub.calls[0]
            self.assertEqual(sb_args["delivery_mode"], "foreground")
            self.assertEqual(sb_args["steps"][0]["args"]["delivery_mode"], "foreground")
            self.assertEqual(sb_args["steps"][1]["args"]["delivery_mode"], "foreground")

            # 4. memory="off" produces exact same call sequence & outcome as direct engine.act
            main_app.reset_ui()
            main_stub.calls.clear()
            goal = 'Switch to "Export" tab, check "Include Metadata", type "eq.png" into "Filename", and click "Run Export"'
            r_off = srv._handle_tool_call(
                "cua_act",
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "eq.png"}, "memory": "off"},
            )
            bridge_tool_seq = [c[0] for c in main_stub.calls]

            direct_app = _FakeDesktopApp()
            direct_summary, _ = engine.act(
                direct_app,
                {"pid": 1001, "window_id": 42, "goal": goal, "text_inputs": {"filename": "eq.png"}},
            )
            direct_tool_seq = [c[0] for c in direct_app.calls]
            self.assertEqual(bridge_tool_seq, direct_tool_seq)
            self.assertEqual(r_off["structuredContent"]["status"], direct_summary["status"])
            self.assertEqual(r_off["structuredContent"]["steps_executed"], direct_summary["steps_executed"])


if __name__ == "__main__":
    unittest.main()
