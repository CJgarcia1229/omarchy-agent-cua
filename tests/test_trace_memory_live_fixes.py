"""
Regression tests for the bugs found by running the replay cache against real apps
(tests/memory_benchmark.py, tests/memory_validation.py). The fakes here mirror the REAL cua-driver schemas
observed live (run_steps failure report, diff observation, page.url browser state), not the simplified ones used
by the older fakes.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from test_trace_memory import (  # noqa: E402
    _err_result,
    _FakeBrowserApp,
    _FakeDesktopApp,
    _ok_result,
)

from engine.trace_memory import (  # noqa: E402
    MemoryStore,
    MuscleMemoryController,
    TracingExecutor,
    build_browser_identity,
    build_desktop_identity,
    extract_browser_url_from_state,
)


def _no_decider(_ex: Any, _p: Any) -> Any:
    raise AssertionError("the decider/loop must not run")


class _RealSchemaApp(_FakeDesktopApp):
    """_FakeDesktopApp whose run_steps speaks the real driver's report format."""

    def __init__(
        self,
        *,
        fail_at: int | None = None,
        fail_phase: str = "find",
        fail_code: str = "not_found",
        fail_message: str = "no textbox \"Filename\" in window; element not found",
        stale_calls: int = 0,
        diff_observation: bool = False,
        lag_reads: int = 0,
        **kw: Any,
    ):
        super().__init__(**kw)
        self.fail_at = fail_at
        self.fail_phase = fail_phase
        self.fail_code = fail_code
        self.fail_message = fail_message
        self.stale_calls = stale_calls
        self.diff_observation = diff_observation
        self.lag_reads = lag_reads
        self._pending_status: str | None = None
        self._reads_since_click = 0
        self.run_steps_calls: list[dict[str, Any]] = []

    def _apply_click_label(self, label: str) -> bool:  # type: ignore[override]
        if self.lag_reads and self.active_tab == "Export" and label.strip().lower() == "run export":
            # the effect shows up only after a few reads (a background window handles the click late)
            self._pending_status = f"Exported {self.filename_value or 'output'} OK"
            self._reads_since_click = 0
            self.exported = True
            return True
        return super()._apply_click_label(label)

    def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "get_window_state" and self._pending_status:
            self._reads_since_click += 1
            if self._reads_since_click >= self.lag_reads:
                self.status_text = self._pending_status
                self._pending_status = None
        if name != "run_steps":
            return super().__call__(name, args)

        self.calls.append((name, json.loads(json.dumps(args))))
        self.run_steps_calls.append(json.loads(json.dumps(args)))
        steps = args.get("steps") or []
        if self.stale_calls > 0 and steps:
            self.stale_calls -= 1
            # first step of THIS call is rejected because the window changed since the last read; nothing was sent
            return _err_result(
                "run_steps: step 1 failed",
                structured={
                    "code": "tool_invocation_failed",
                    "executed": 1,
                    "failed_step": 0,
                    "ok": False,
                    "steps": [
                        {
                            "index": 0,
                            "ok": False,
                            "phase": "action",
                            "code": "stale_observation",
                            "message": "stale_observation (stale_geometry): stale_geometry",
                        }
                    ],
                    "total": len(steps),
                },
            )
        results: list[dict[str, Any]] = []
        for idx, st in enumerate(steps):
            if self.fail_at is not None and idx == self.fail_at:
                results.append({"index": idx, "ok": False, "phase": self.fail_phase, "code": self.fail_code, "message": self.fail_message})
                return _err_result(
                    f"run_steps: step {idx + 1} of {len(steps)} failed; element not found",
                    structured={"code": "tool_invocation_failed", "executed": idx + 1, "failed_step": idx, "ok": False, "steps": results, "total": len(steps)},
                )
            tool = st.get("tool")
            tname = str((st.get("args") or {}).get("name") or "")
            ok = self._apply_click_label(tname) if tool == "click" else self._apply_set_value(tname, str((st.get("args") or {}).get("value") or ""))
            if not ok:
                results.append({"index": idx, "ok": False, "phase": "find", "code": "not_found", "message": f"no element {tname}"})
                return _err_result("failed", structured={"executed": idx + 1, "failed_step": idx, "ok": False, "steps": results, "total": len(steps)})
            results.append({"index": idx, "ok": True, "message": "ok"})
        state: dict[str, Any] = {"app_id": self.app_id, "app_name": self.app_id}
        elems = self._build_elements()
        if self.diff_observation:
            # real driver default: only what changed since the previous snapshot
            state["since_status"] = "diff"
            state["total_element_count"] = len(elems)
            state["elements"] = [e for e in elems if e.get("role") == "label"]
        else:
            state["elements"] = elems
        obs = {"ok": True, "state": state, "tool": "get_window_state"} if args.get("observe") is not None else None
        sc: dict[str, Any] = {"executed": len(steps), "failed_step": None, "ok": True, "steps": results, "total": len(steps)}
        if obs:
            sc["observation"] = obs
        return _ok_result(sc)


def _flat_recipe(store: MemoryStore, app_id: str, *, post: list[dict[str, Any]] | None = None, last_expect: list[dict[str, Any]] | None = None) -> None:
    last: dict[str, Any] = {"action": "click", "target": {"source": "ax", "role": "button", "name": "Run Export"}}
    if last_expect:
        last["expect"] = last_expect
    store.record(
        goal='set "Filename" to "a1.png" and click "Run Export"',
        app_identity=build_desktop_identity(app_id),
        steps=[{"action": "set_value", "target": {"source": "ax", "role": "textbox", "name": "Filename"}, "slot": "filename"}, last],
        post_condition=post or [],
        text_inputs={"filename": "a1.png"},
    )


def _params(**extra: Any) -> dict[str, Any]:
    return {
        "pid": 7,
        "window_id": 9,
        "goal": 'set "Filename" to "b2.png" and click "Run Export"',
        "text_inputs": {"filename": "b2.png"},
        "memory": "auto",
        **extra,
    }


class TestRealDriverSchemas(unittest.TestCase):
    def _ctrl(self, td: str) -> tuple[MemoryStore, MuscleMemoryController]:
        store = MemoryStore(Path(td) / "memory" / "recipes.json")
        ctrl = MuscleMemoryController(store, default_mode="auto")
        ctrl.POST_CONDITION_SETTLE_S = 0.25
        ctrl.POST_CONDITION_POLL_S = 0.02
        return store, ctrl

    def test_browser_url_is_read_from_page_url(self):
        st = {"page": {"title": "T", "url": "https://x.example.test:8443/a/b?q=1"}, "refs": []}
        self.assertEqual(extract_browser_url_from_state(st, "tab-1"), "https://x.example.test:8443/a/b?q=1")
        ident = build_browser_identity(extract_browser_url_from_state(st, "tab-1"))
        self.assertEqual(ident["origin"], "https://x.example.test:8443")
        self.assertNotIn("?", ident["path_pattern"])

    def test_run_steps_observe_requests_full_tree_with_markdown(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            _flat_recipe(store, "real-app")
            app = _RealSchemaApp(app_id="real-app")
            app.active_tab = "Export"
            s, _ = ctrl.execute_cua_act(app, _no_decider, _params(), supports_run_steps=True)
            self.assertTrue(s["memory_hit"])
            self.assertEqual(s["status"], "completed")
            obs = app.run_steps_calls[0]["observe"]
            self.assertIn("since", obs)
            self.assertIsNone(obs["since"])  # full tree, not a diff
            self.assertEqual(obs["tree_format"], "both")  # status text only exists in the markdown rendering
            probe = [a for n, a in app.calls if n == "get_window_state"][0]
            self.assertEqual(probe["tree_format"], "both")

    def test_partial_diff_observation_is_not_used_for_absence_checks(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            # post-condition names an element (the Export tab) that a diff observation would not contain
            _flat_recipe(store, "real-app", post=[{"type": "element_state", "role": "page tab", "name": "Export", "selected": True}])
            app = _RealSchemaApp(app_id="real-app", diff_observation=True)
            app.active_tab = "Export"
            s, _ = ctrl.execute_cua_act(app, _no_decider, _params(), supports_run_steps=True)
            self.assertTrue(s["memory_hit"])
            self.assertFalse(s["memory"]["fallback"], s["memory"])
            # a fresh full read was taken after the batch because the observation was only a diff
            names = [n for n, _ in app.calls]
            self.assertGreaterEqual(names.count("get_window_state"), 2)

    def test_mid_batch_failure_uses_real_schema_and_never_reruns_executed_steps(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            _flat_recipe(store, "real-app")
            # step 1 (the click) is missing in the live UI; the message contains "not found" which used to be
            # misread as "run_steps unsupported" and made replay start over step by step
            app = _RealSchemaApp(app_id="real-app", fail_at=1, fail_phase="find", fail_code="not_found")
            app.active_tab = "Export"
            seen: dict[str, Any] = {}

            def engine(_ex: Any, p: dict[str, Any]) -> Any:
                seen["goal"] = p["goal"]
                seen["text_inputs"] = p.get("text_inputs")
                return {"status": "completed", "steps_executed": 1, "backends_used": ["local"], "trace": []}, None

            s, _ = ctrl.execute_cua_act(app, engine, _params(), supports_run_steps=True)
            m = s["memory"]
            self.assertTrue(m["hit"])
            self.assertTrue(m["fallback"])
            self.assertEqual(m["steps_replayed"], 1)  # the set_value ran, the failed find did not
            self.assertEqual(m["fallback_reason"], "step_1:find:not_found")
            self.assertEqual([n for n, _ in app.calls].count("run_steps"), 1)  # no step-by-step restart
            self.assertNotIn("set_value", [n for n, _ in app.calls])
            self.assertNotIn("Filename", seen["goal"])  # residual goal starts after the executed step
            self.assertEqual(app.filename_value, "b2.png")  # applied exactly once

    def test_expect_phase_failure_counts_the_failed_step_as_executed(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            _flat_recipe(store, "real-app")
            app = _RealSchemaApp(app_id="real-app", fail_at=0, fail_phase="expect", fail_code="unexpected_state")
            app.active_tab = "Export"
            calls: list[str] = []

            def engine(_ex: Any, p: dict[str, Any]) -> Any:
                calls.append(p["goal"])
                return {"status": "completed", "steps_executed": 1, "trace": []}, None

            s, _ = ctrl.execute_cua_act(app, engine, _params(), supports_run_steps=True)
            self.assertEqual(s["memory"]["steps_replayed"], 1)  # its action already ran
            self.assertTrue(s["memory"]["fallback_reason"].startswith("step_0:expect"))
            self.assertNotIn("Filename", calls[0])

    def test_stale_observation_is_retried_from_the_failed_step_only(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            _flat_recipe(store, "real-app")
            app = _RealSchemaApp(app_id="real-app", stale_calls=1)
            app.active_tab = "Export"
            s, _ = ctrl.execute_cua_act(app, _no_decider, _params(), supports_run_steps=True)
            self.assertEqual(s["status"], "completed")
            self.assertTrue(s["memory_hit"])
            self.assertFalse(s["memory"]["fallback"])
            self.assertEqual(len(app.run_steps_calls), 2)
            self.assertEqual(app.filename_value, "b2.png")
            self.assertTrue(app.exported)
            self.assertEqual(s["steps_replayed"], 2)

    def test_stale_observation_mid_batch_does_not_repeat_completed_steps(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            _flat_recipe(store, "real-app")
            app = _RealSchemaApp(app_id="real-app")
            app.active_tab = "Export"
            real_call = app.__call__
            state = {"n": 0}

            def flaky(name: str, args: dict[str, Any]) -> dict[str, Any]:
                if name == "run_steps":
                    state["n"] += 1
                    if state["n"] == 1:
                        # run the first step for real, then report the second as stale
                        first = {**args, "steps": args["steps"][:1], "observe": None}
                        first.pop("observe")
                        real_call("run_steps", first)
                        return _err_result(
                            "stale",
                            structured={
                                "executed": 2,
                                "failed_step": 1,
                                "ok": False,
                                "total": 2,
                                "steps": [
                                    {"index": 0, "ok": True, "message": "ok"},
                                    {"index": 1, "ok": False, "phase": "action", "code": "stale_observation", "message": "stale"},
                                ],
                            },
                        )
                return real_call(name, args)

            s, _ = ctrl.execute_cua_act(flaky, _no_decider, _params(), supports_run_steps=True)
            self.assertTrue(s["memory_hit"] and not s["memory"]["fallback"], s["memory"])
            self.assertEqual(s["steps_replayed"], 2)
            second = app.run_steps_calls[-1]["steps"]
            self.assertEqual([x["tool"] for x in second], ["click"])  # only the step that never ran
            self.assertTrue(app.exported)

    def test_all_steps_replayed_but_effect_unconfirmed_reports_unconfirmed_without_rerunning_the_loop(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            _flat_recipe(store, "real-app", last_expect=[{"type": "status_contains", "text": "never-appears-xyz"}])
            app = _RealSchemaApp(app_id="real-app")
            app.active_tab = "Export"
            s, _ = ctrl.execute_cua_act(app, _no_decider, _params(), supports_run_steps=True)  # loop would raise
            self.assertEqual(s["status"], "unconfirmed")
            self.assertTrue(s["memory"]["fallback"])
            self.assertEqual(s["steps_replayed"], 2)
            self.assertEqual(s["total_decider_ms"], 0)
            self.assertIn("Nothing was repeated", s["reason"])

    def test_final_effect_is_polled_until_it_lands(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            ctrl.POST_CONDITION_SETTLE_S = 2.0
            _flat_recipe(store, "real-app", last_expect=[{"type": "status_contains", "text": "exported"}])
            app = _RealSchemaApp(app_id="real-app", lag_reads=3)
            app.active_tab = "Export"
            s, _ = ctrl.execute_cua_act(app, _no_decider, _params(), supports_run_steps=True)
            self.assertEqual(s["status"], "completed", s["reason"])
            self.assertTrue(s["memory_hit"])
            reads_after_batch = [n for n, _ in app.calls[[n for n, _ in app.calls].index("run_steps"):] if n == "get_window_state"]
            self.assertGreaterEqual(len(reads_after_batch), 2)  # it did not trust the first (stale) observation

    def test_final_step_without_effect_check_is_not_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)

            def exec_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
                if name == "get_window_state":
                    return _ok_result(
                        {
                            "app_id": "quiet-app",
                            "elements": [
                                {"element_index": 0, "element_token": "s1:0", "role": "push button", "label": "Apply", "enabled": True, "actions": ["click"]},
                            ],
                        }
                    )
                return _ok_result({"ok": True})

            def engine(ex: Any, p: dict[str, Any]) -> Any:
                ex("get_window_state", {"pid": 1, "window_id": 2, "tree_format": "both"})
                ex("click", {"pid": 1, "window_id": 2, "element_token": "s1:0"})
                return {"status": "completed", "steps_executed": 1, "trace": [{"step": 1, "outcome": "completed"}]}, None

            s, _ = ctrl.execute_cua_act(exec_tool, engine, {"pid": 1, "window_id": 2, "goal": 'click "Apply"', "memory": "record-only"})
            self.assertFalse(s["memory"]["recorded"])
            self.assertEqual(s["memory"]["record_skip_reason"], "final_step_has_no_effect_check")
            self.assertEqual(store.list_recipes()["total_recipes"], 0)

    def test_ocr_located_targets_are_never_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)

            def exec_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
                if name == "get_window_state":
                    # zero-AT-SPI surface: only the window itself is exposed
                    return _ok_result({"app_id": "canvas-app", "elements": [{"element_index": 0, "role": "window", "label": "Canvas"}]})
                return _ok_result({"ok": True})

            def engine(ex: Any, p: dict[str, Any]) -> Any:
                ex("get_window_state", {"pid": 1, "window_id": 2, "tree_format": "both"})
                ex("run_steps", {"pid": 1, "window_id": 2, "steps": [{"tool": "click", "args": {"x": 400, "y": 150}}]})
                trace = [
                    {"step": 1, "action_kind": "click_candidate", "target_label": "Launch Render", "exec_ok": True},
                    {"step": 2, "action_kind": "done", "outcome": "completed"},
                ]
                return {"status": "completed", "steps_executed": 1, "trace": trace}, None

            s, _ = ctrl.execute_cua_act(exec_tool, engine, {"pid": 1, "window_id": 2, "goal": 'Click "Launch Render"', "memory": "auto"})
            self.assertFalse(s["memory"]["recorded"])
            self.assertEqual(s["memory"]["record_skip_reason"], "ocr_target_not_replayable")
            self.assertEqual(store.list_recipes()["total_recipes"], 0)

    def test_typed_value_inside_a_role_word_does_not_refuse_the_recipe(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            steps = [
                {
                    "action": "browser_select",
                    "target": {"source": "browser", "role": "combobox", "name": "Severity", "preconditions": {"enabled": True}},
                    "slot": "severity",
                    "expect": [{"type": "element_value_slot", "role": "combobox", "name": "Severity", "slot": "severity"}],
                }
            ]
            # "bob" is a substring of the closed-vocabulary role "combobox" and of the key "combobox"-bearing schema
            rec = store.record(
                goal='type "bob" into "Severity"',
                app_identity=build_browser_identity("http://127.0.0.1:9/"),
                steps=steps,
                post_condition=[],
                text_inputs={"severity": "bob"},
                require_final_effect=True,
            )
            self.assertEqual(rec["steps"][0]["target"]["role"], "combobox")
            raw = (Path(td) / "memory" / "recipes.json").read_text()
            self.assertNotIn('"bob"', raw)

    def test_real_leak_in_a_free_text_field_is_still_refused(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            with self.assertRaises(ValueError):
                store.record(
                    goal='type "bob" into "Assignee"',
                    app_identity=build_browser_identity("http://127.0.0.1:9/"),
                    steps=[
                        {
                            "action": "browser_type",
                            "target": {"source": "browser", "role": "textbox", "name": "Assignee", "container_path": ["form:Reassign bob"]},
                            "slot": "owner",
                            "clause": "type bob into assignee",
                            "expect": [{"type": "status_contains", "text": "assigned to bob"}],
                        }
                    ],
                    post_condition=[{"type": "status_contains", "text": "assigned to bob"}],
                    text_inputs={"owner": "bob"},
                    require_final_effect=True,
                )

    def test_final_effect_requirement_is_enforced_after_scrubbing(self):
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            kwargs: dict[str, Any] = dict(
                goal='click "Go" and note "secret-token"',
                app_identity=build_desktop_identity("scrub-app"),
                steps=[
                    {
                        "action": "click",
                        "target": {"source": "ax", "role": "button", "name": "Go"},
                        "expect": [{"type": "status_contains", "text": "secret-token ok"}],  # carries the typed value -> scrubbed
                    }
                ],
                post_condition=[],
                text_inputs={"note": "secret-token"},
            )
            with self.assertRaises(ValueError):
                store.record(**kwargs, require_final_effect=True)
            # the store-level default stays permissive (hand-built recipes in other tests / tools)
            self.assertEqual(store.record(**kwargs)["steps"][0]["expect"], [])

    def test_status_keyword_survives_when_the_status_line_carries_the_typed_value(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            app = _RealSchemaApp(app_id="kw-app")

            def engine(ex: Any, p: dict[str, Any]) -> Any:
                st = ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                toks = {e["label"]: e["element_token"] for e in st["structuredContent"]["elements"] if e.get("element_token")}
                ex("click", {"pid": 7, "window_id": 9, "element_token": toks["Export"]})
                st = ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                toks = {e["label"]: e["element_token"] for e in st["structuredContent"]["elements"] if e.get("element_token")}
                ex("set_value", {"pid": 7, "window_id": 9, "element_token": toks["Filename"], "value": "zz-file"})
                ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                st = ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                toks = {e["label"]: e["element_token"] for e in st["structuredContent"]["elements"] if e.get("element_token")}
                ex("click", {"pid": 7, "window_id": 9, "element_token": toks["Run Export"]})
                ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                return {"status": "completed", "steps_executed": 3, "trace": [{"step": 4, "outcome": "completed"}]}, None

            s, _ = ctrl.execute_cua_act(
                app,
                engine,
                {"pid": 7, "window_id": 9, "goal": 'Open "Export", type "zz-file" into "Filename" and click "Run Export"', "text_inputs": {"filename": "zz-file"}, "memory": "record-only"},
            )
            self.assertTrue(s["memory"]["recorded"], s["memory"])
            rec = store.inspect_recipe(s["memory"]["recipe_id"])
            assert rec is not None
            self.assertIn({"type": "status_contains", "text": "exported"}, rec["steps"][-1]["expect"])
            self.assertNotIn("zz-file", json.dumps(rec))


    def test_recorder_waits_for_a_late_effect_before_giving_up_on_the_final_step(self):
        with tempfile.TemporaryDirectory() as td:
            store, ctrl = self._ctrl(td)
            app = _RealSchemaApp(app_id="late-app", lag_reads=3)
            app.active_tab = "Export"

            def engine(ex: Any, p: dict[str, Any]) -> Any:
                st = ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                toks = {e["label"]: e["element_token"] for e in st["structuredContent"]["elements"] if e.get("element_token")}
                ex("set_value", {"pid": 7, "window_id": 9, "element_token": toks["Filename"], "value": "late1"})
                ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                st = ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})
                toks = {e["label"]: e["element_token"] for e in st["structuredContent"]["elements"] if e.get("element_token")}
                ex("click", {"pid": 7, "window_id": 9, "element_token": toks["Run Export"]})
                ex("get_window_state", {"pid": 7, "window_id": 9, "tree_format": "both"})  # predates the effect
                return {"status": "completed", "steps_executed": 2, "trace": [{"step": 3, "outcome": "completed"}]}, None

            s, _ = ctrl.execute_cua_act(
                app,
                engine,
                {"pid": 7, "window_id": 9, "goal": 'set "Filename" to "late1" and click "Run Export"', "text_inputs": {"filename": "late1"}, "memory": "record-only"},
            )
            self.assertTrue(s["memory"]["recorded"], s["memory"])
            rec = store.inspect_recipe(s["memory"]["recipe_id"])
            assert rec is not None
            self.assertIn({"type": "status_contains", "text": "exported"}, rec["steps"][-1]["expect"])


class TestBrowserReplayRoutes(unittest.TestCase):
    class _App(_FakeBrowserApp):
        def __init__(self, url: str, prefilled: bool = False):
            super().__init__(url=url)
            self.title_val = "old" if prefilled else ""

        def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "get_browser_state":
                st = self._build_state()
                for r in st["action_refs"]:
                    r["actions"] = ["click"]
                return _ok_result({**st, "page": {"title": "t", "url": self.url}})
            return super().__call__(name, args)

    def _record(self, store: MemoryStore, url: str) -> None:
        store.record(
            goal='type "x1" into "Issue Title" and click "Submit Issue"',
            app_identity=build_browser_identity(url),
            steps=[
                {"action": "browser_type", "target": {"source": "browser", "role": "textbox", "name": "Issue Title", "cdp_selector": '[data-testid="issue-title"]', "container_path": ["form:New Issue"]}, "slot": "title"},
                {"action": "browser_click", "target": {"source": "browser", "role": "button", "name": "Submit Issue", "cdp_selector": '[data-testid="submit-issue"]', "container_path": ["form:New Issue"]}},
            ],
            post_condition=[],
            text_inputs={"title": "x1"},
        )

    def test_sandbox_uses_trusted_clicks_and_replace_only_for_filled_fields(self):
        url = "https://app.example.test/issues/new"
        for prefilled in (False, True):
            with tempfile.TemporaryDirectory() as td:
                store = MemoryStore(Path(td) / "memory" / "recipes.json")
                ctrl = MuscleMemoryController(store, default_mode="auto")
                self._record(store, url)
                app = self._App(url, prefilled=prefilled)
                s, _ = ctrl.execute_cua_act(
                    app,
                    _no_decider,
                    {"sandbox": "sb1", "target_id": "t1", "tab_id": "p1", "goal": 'type "y2" into "Issue Title" and click "Submit Issue"', "text_inputs": {"title": "y2"}, "memory": "auto"},
                )
                self.assertTrue(s["memory_hit"], s["memory"])
                clicks = [a for n, a in app.calls if n == "browser_click"]
                self.assertEqual(clicks[0]["input_route"], "trusted")
                self.assertEqual(clicks[0]["delivery_mode"], "foreground")
                self.assertEqual((clicks[0]["target_id"], clicks[0]["tab_id"]), ("t1", "p1"))
                typed = [a for n, a in app.calls if n == "browser_type"][0]
                self.assertEqual(typed["replace"], prefilled)

    def test_main_desktop_browser_click_never_requests_foreground(self):
        url = "https://app.example.test/issues/new"
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ctrl = MuscleMemoryController(store, default_mode="auto")
            self._record(store, url)
            app = self._App(url)
            s, _ = ctrl.execute_cua_act(
                app,
                _no_decider,
                {"target_id": "t1", "tab_id": "p1", "goal": 'type "y2" into "Issue Title" and click "Submit Issue"', "text_inputs": {"title": "y2"}, "memory": "auto"},
            )
            self.assertTrue(s["memory_hit"], s["memory"])
            clicks = [a for n, a in app.calls if n == "browser_click"]
            self.assertEqual(clicks[0]["input_route"], "dom_event")
            self.assertNotIn("delivery_mode", clicks[0])


class TestBrowserReplayVerifiesBatchedTypedValues(unittest.TestCase):
    """Consecutive browser_type steps share one snapshot; their typed-value checks must not be skipped."""

    URL = "https://app.example.test/issues/new"

    class _DropsTitle(TestBrowserReplayRoutes._App):
        """A page whose title field silently discards what is typed into it."""

        def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            res = super().__call__(name, args)
            if name == "browser_type":
                node = self._refs.get(str(args.get("ref") or ""))
                if node and node["name"] == "Issue Title":
                    self.title_val = "wrong"
            return res

    def _record(self, store: MemoryStore) -> None:
        def field(name: str, slot: str, sel: str) -> dict[str, Any]:
            return {
                "action": "browser_type",
                "slot": slot,
                "target": {"source": "browser", "role": "textbox", "name": name, "cdp_selector": sel, "container_path": ["form:New Issue"]},
                "expect": [{"type": "element_value_slot", "name": name, "role": "textbox", "slot": slot}],
            }

        store.record(
            goal='type "t1" into "Issue Title", type "o1" into "Assignee" and click "Submit Issue"',
            app_identity=build_browser_identity(self.URL),
            steps=[
                field("Issue Title", "title", '[data-testid="issue-title"]'),
                field("Assignee", "owner", '[data-testid="issue-assignee"]'),
                {"action": "browser_click", "target": {"source": "browser", "role": "button", "name": "Submit Issue", "cdp_selector": '[data-testid="submit-issue"]', "container_path": ["form:New Issue"]}},
            ],
            post_condition=[],
            text_inputs={"title": "t1", "owner": "o1"},
        )

    def _run(self, app: Any) -> tuple[dict[str, Any], Any]:
        def engine(_ex: Any, _p: Any) -> Any:
            return {"status": "escalate_system2", "reason": "test engine"}, None

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory" / "recipes.json")
            ctrl = MuscleMemoryController(store, default_mode="auto")
            self._record(store)
            return ctrl.execute_cua_act(
                app,
                engine,
                {"target_id": "t1", "tab_id": "p1", "goal": 'type "y2" into "Issue Title", type "z3" into "Assignee" and click "Submit Issue"', "text_inputs": {"title": "y2", "owner": "z3"}, "memory": "auto"},
            )

    def test_wrong_value_in_an_earlier_batched_field_blocks_submit(self):
        app = self._DropsTitle(self.URL)
        s, _ = self._run(app)
        self.assertFalse(app.submitted, "a wrong title must never be submitted")
        self.assertTrue(s["memory"]["fallback"], s["memory"])
        self.assertIn("value_mismatch", str(s["memory"]["fallback_reason"]))

    def test_correct_values_still_replay_and_submit(self):
        app = TestBrowserReplayRoutes._App(self.URL)
        s, _ = self._run(app)
        self.assertTrue(s["memory_hit"], s["memory"])
        self.assertFalse(s["memory"]["fallback"], s["memory"])
        self.assertTrue(app.submitted)


class TestTracerSkipReasons(unittest.TestCase):
    def test_tracer_reports_why_a_pixel_target_cannot_be_recorded(self):
        def inner(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "get_window_state":
                return _ok_result({"app_id": "x", "elements": [{"element_index": 0, "role": "window", "label": "W"}]})
            return _ok_result({"ok": True})

        tr = TracingExecutor(inner, {"pid": 1, "window_id": 2})
        tr("get_window_state", {"pid": 1, "window_id": 2})
        tr("click", {"pid": 1, "window_id": 2, "x": 5, "y": 5})  # no element under the pixel, no OCR label either
        steps, post, ok = tr.finalize_and_build_recipe_payload('click "Thing"', {"trace": [{"outcome": "completed"}]})
        self.assertEqual((steps, post, ok), ([], [], False))
        self.assertEqual(tr.nonreplayable_reason, "unnamed_or_pixel_target")


class TestMemoryCli(unittest.TestCase):
    def test_cli_memory_subcommands_work_on_an_explicit_store(self):
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "memory" / "recipes.json"
            store = MemoryStore(store_path)
            rec = store.record(
                goal='click "Apply"',
                app_identity=build_desktop_identity("cli-app"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Apply"}, "expect": [{"type": "status_contains", "text": "applied"}]}],
                post_condition=[],
            )
            cli = str(HERE.parent / "bin" / "omarchy-agent-cua")
            env = {**os.environ, "OMARCHY_CUA_MEMORY_FILE": str(store_path)}

            def run(*a: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run([sys.executable, cli, "memory", *a], capture_output=True, text=True, env=env, timeout=60)

            out = run("stats")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)["total_recipes"], 1)
            self.assertNotIn("recipes", json.loads(out.stdout))
            lst = json.loads(run("list").stdout)
            self.assertEqual([r["id"] for r in lst["recipes"]], [rec["id"]])
            insp = run("inspect", rec["id"])
            self.assertEqual(insp.returncode, 0)
            self.assertEqual(json.loads(insp.stdout)["recipe"]["id"], rec["id"])
            self.assertEqual(run("inspect", "rcp_000000000000").returncode, 1)
            self.assertEqual(run("forget", rec["id"]).returncode, 0)
            self.assertEqual(json.loads(run("stats").stdout)["total_recipes"], 0)
            store.record(
                goal='click "Apply"',
                app_identity=build_desktop_identity("cli-app"),
                steps=[{"action": "click", "target": {"source": "ax", "role": "button", "name": "Apply"}}],
                post_condition=[],
            )
            self.assertEqual(json.loads(run("clear", "--app", "cli-app").stdout)["removed"], 1)


if __name__ == "__main__":
    unittest.main()
