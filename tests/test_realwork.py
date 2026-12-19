"""Unit tests (fakes only, no desktop) for the real-world-task mechanisms: wait_for, produced files, failure
reports, text-key affinity, goal-stated text, validation wording, ordering, no-progress guard, overlay dismissal,
enhanced OCR, region OCR, file dialogs, per-launch env, sandbox activation env and name handling."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import engine.load
from engine import mcp_bridge, realwork, workspace_mgr
from engine.config import sanitize_slug
from engine.cua_loop import SystemOneEngine, use_ocr_rescue
from engine.perception import ocr_png_phrases_enhanced


def setUpModule() -> None:
    global _LOAD_PATCH
    _LOAD_PATCH = mock.patch.object(engine.load, "load_scale", return_value=1.0)
    _LOAD_PATCH.start()


def tearDownModule() -> None:
    _LOAD_PATCH.stop()


def _ok(structured: dict[str, Any] | None = None, content: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"isError": False, "content": content or [{"type": "text", "text": "ok"}], "structuredContent": structured or {}}


def _err(msg: str, code: str = "") -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": msg}], "structuredContent": {"code": code} if code else {}}


def _cand(role: str, label: str, value: str = "", **kw: Any) -> dict[str, Any]:
    d = {"source": "browser", "role": role, "label": label, "value": value, "enabled": True, "ref": f"r-{label}"}
    d.update(kw)
    return d


def _decision(action: str, cand: str, ak: float = 0.95, cc: float = 0.95, noul: float = 0.05, dist: dict[str, float] | None = None) -> dict[str, Any]:
    return {
        "backend": "local-heuristic",
        "model": "mock",
        "latency_ms": 1,
        "bypassed": False,
        "failover": False,
        "results": {
            "action_kind": {"answer": action, "confidence": ak, "distribution": {action: ak}},
            "candidate": {"answer": cand, "confidence": cc, "distribution": dist or {cand: cc}},
            "goal_complete": {"answer": False, "confidence": 0.9, "noul": noul, "distribution": {"yes": noul, "no": 1 - noul}},
        },
    }


class _Router:
    mode = "typesafe-jev"

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)

    def evaluate(self, state: str, questions: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if self.responses:
            return self.responses.pop(0)
        return _decision("done", "NONE", noul=0.99)


# ---------------------------------------------------------------------------------------------
# Text key affinity
# ---------------------------------------------------------------------------------------------
class TestTextKeyAffinity(unittest.TestCase):
    def _cands(self) -> list[dict[str, Any]]:
        return [_cand("textbox", "Password"), _cand("textbox", "Confirm password"), _cand("textbox", "Email")]

    def _resolve(self, idx: int, remaining: dict[str, str], goal: str) -> tuple[str | None, str | None]:
        cands = self._cands()
        return SystemOneEngine._resolve_text_for_candidate(cands[idx], remaining, dict(remaining), goal, all_cands=cands)

    def test_distinct_values_confirm_password_key_goes_to_confirm_field(self) -> None:
        rem = {"password": "aaaaaaaa1", "confirm password": "bbbbbbbb2"}
        goal = 'Type "aaaaaaaa1" into Password and type "bbbbbbbb2" into Confirm password'
        self.assertEqual(self._resolve(0, rem, goal)[0], "password")
        self.assertEqual(self._resolve(1, rem, goal)[0], "confirm password")

    def test_identical_values_never_cross_over(self) -> None:
        rem = {"password": "aaaaaaaa1", "confirm": "aaaaaaaa1"}
        goal = 'Type "aaaaaaaa1" into "Password" and type "aaaaaaaa1" into "Confirm password"'
        self.assertEqual(self._resolve(0, rem, goal)[0], "password")
        self.assertEqual(self._resolve(1, rem, goal)[0], "confirm")

    def test_key_that_belongs_to_a_better_field_is_not_typed_here(self) -> None:
        # Only the 'password' key is pending: it must not be typed into 'Confirm password' while 'Password' exists.
        rem = {"password": "x1x1x1x1"}
        self.assertEqual(self._resolve(1, rem, "Type x1x1x1x1 into Password"), (None, None))
        self.assertEqual(self._resolve(0, rem, "Type x1x1x1x1 into Password")[0], "password")

    def test_unrelated_key_has_no_affinity(self) -> None:
        self.assertEqual(self._resolve(2, {"password": "x1x1x1x1"}, "Click Save"), (None, None))


class TestGoalStatedText(unittest.TestCase):
    def test_quoted_value_and_field_become_an_input(self) -> None:
        out = SystemOneEngine._goal_text_inputs('Type "Wayland protocol" into "Search Wikipedia"', {})
        self.assertEqual(out, {"search wikipedia": "Wayland protocol"})

    def test_unquoted_field_is_trimmed_at_conjunction(self) -> None:
        out = SystemOneEngine._goal_text_inputs('Type "abc" into Username and click "Save"', {})
        self.assertEqual(out, {"username": "abc"})

    def test_explicit_values_win_and_clicks_are_ignored(self) -> None:
        self.assertEqual(SystemOneEngine._goal_text_inputs('Type "abc" into "Name"', {"name": "abc"}), {})
        self.assertEqual(SystemOneEngine._goal_text_inputs('Click "Save" into "Folder"', {}), {})

    def test_two_clauses(self) -> None:
        out = SystemOneEngine._goal_text_inputs('Type "ab" into "Username", then type "qa@x.test" into "Email"', {})
        self.assertEqual(out, {"username": "ab", "email": "qa@x.test"})


# ---------------------------------------------------------------------------------------------
# Validation wording and the judgement of the post-state
# ---------------------------------------------------------------------------------------------
class TestValidationWording(unittest.TestCase):
    def test_natural_validation_messages(self) -> None:
        for msg in (
            "Username must be 3-20 letters, digits or underscores",
            "Passwords do not match",
            "Enter a valid email address",
            "Password must be at least 8 characters",
            "This field is required",
            "That username is already taken",
            "Please enter your name",
        ):
            self.assertTrue(realwork.validation_message(msg), msg)

    def test_neutral_text_is_not_validation(self) -> None:
        for msg in ("Create account", "Welcome back", "No errors found", "Settings saved", "Password", "Required fields are marked *"):
            self.assertFalse(realwork.validation_message(msg), msg)

    def _obs(self, labels: list[str], status: list[str]) -> dict[str, Any]:
        cands = [_cand("textbox", lbl) for lbl in labels]
        return {"title": "t", "app_name": "a", "candidates": cands, "status_lines": status, "fingerprint": "fp-new", "mode": "browser"}

    def test_validation_after_submit_is_an_error_when_the_form_is_still_there(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        obs = self._obs(["Password", "Confirm password"], ["Passwords do not match"])
        status, _reason, ev = eng._judge_post_state(
            obs, "Click Create", {"baseline": set(), "pre_fp": "fp-old", "typed": [], "texts": [], "acted_labels": ["Create account", "Password"], "pre_validation": set()}
        )
        self.assertEqual(status, "error_indicated")
        self.assertTrue(ev["new_errors"])

    def test_same_wording_that_was_already_showing_is_not_new(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        obs = self._obs(["Password"], ["Password must be at least 8 characters"])
        status, _r, _e = eng._judge_post_state(
            obs, "Click Save", {"baseline": set(), "pre_fp": "x", "typed": [], "texts": [], "acted_labels": ["Password"], "pre_validation": {"password must be at least 8 characters"}}
        )
        self.assertEqual(status, "completed")

    def test_help_text_on_a_page_the_action_moved_to_is_not_an_error(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        obs = self._obs(["Display name"], ["Name must be at least 3 characters"])
        status, _r, _e = eng._judge_post_state(
            obs, "Click Next", {"baseline": set(), "pre_fp": "x", "typed": [], "texts": [], "acted_labels": ["Next"], "pre_validation": set()}
        )
        self.assertEqual(status, "completed")

    def test_page_field_still_empty_after_typing_is_unconfirmed(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        obs = self._obs(["Email"], [])
        status, reason, ev = eng._judge_post_state(
            obs, "Type x", {"baseline": set(), "pre_fp": "x", "typed": [("Email", "a@b.test")], "texts": ["a@b.test"], "acted_labels": ["Email"], "pre_validation": set()}
        )
        self.assertEqual(status, "unconfirmed")
        self.assertEqual(ev["field_mismatch"], "Email")
        # a masked field proves nothing when empty
        obs2 = self._obs(["Password"], [])
        status2, _r2, _e2 = eng._judge_post_state(
            obs2, "Type x", {"baseline": set(), "pre_fp": "x", "typed": [("Password", "hunter22")], "texts": ["hunter22"], "acted_labels": ["Password"], "pre_validation": set()}
        )
        self.assertEqual(status2, "completed")


# ---------------------------------------------------------------------------------------------
# Order inside a goal, no-progress guard, act-level behaviour
# ---------------------------------------------------------------------------------------------
class TestOrderingAndGuards(unittest.TestCase):
    def test_typing_precedes_click_redirect(self) -> None:
        cands = [_cand("button", "Create account"), _cand("textbox", "Password", "x"), _cand("textbox", "Confirm password")]
        goal = 'Type "correct-horse-9" into Confirm password and click "Create account"'
        rem = {"confirm password": "correct-horse-9"}
        hit = SystemOneEngine._typing_precedes_click(goal, cands, rem, dict(rem), cands[0])
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual((hit[0], hit[2], hit[3]), (2, "confirm password", "correct-horse-9"))

    def test_click_named_first_is_left_alone(self) -> None:
        cands = [_cand("button", "Settings"), _cand("textbox", "Name")]
        goal = 'Click "Settings", then type "abc" into "Name"'
        rem = {"name": "abc"}
        self.assertIsNone(SystemOneEngine._typing_precedes_click(goal, cands, rem, dict(rem), cands[0]))

    def test_already_typed_field_is_not_redirected(self) -> None:
        cands = [_cand("button", "Save"), _cand("textbox", "Name", "abc")]
        goal = 'Type "abc" into "Name" and click "Save"'
        rem = {"name": "abc"}
        self.assertIsNone(SystemOneEngine._typing_precedes_click(goal, cands, rem, dict(rem), cands[0]))

    def test_act_types_before_submit_even_if_the_decider_picks_the_click_first(self) -> None:
        state = {"name": "", "submitted": False}
        calls: list[tuple[str, dict[str, Any]]] = []

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "get_browser_state":
                return _ok(
                    {
                        "title": "Form",
                        "action_refs": [
                            {"ref": "b1", "role": "button", "name": "Create account"},
                            {"ref": "t1", "role": "textbox", "name": "Confirm password", "value": state["name"]},
                        ],
                        "content_refs": [{"text": "Done" if state["submitted"] else "Form"}],
                    }
                )
            if tool == "browser_type":
                state["name"] = args["text"]
                return _ok()
            if tool == "browser_click":
                state["submitted"] = True
                return _ok()
            return _err("unexpected " + tool)

        router = _Router([_decision("click_candidate", "0"), _decision("click_candidate", "0"), _decision("done", "NONE", noul=0.99)])
        eng = SystemOneEngine(router=router)  # type: ignore[arg-type]
        summary, _ = eng.act(
            exec_tool,
            {
                "target_id": "t",
                "tab_id": "x",
                "goal": 'Type "correct-horse-9" into Confirm password and click "Create account"',
                "text_inputs": {"confirm password": "correct-horse-9"},
                "return_final_screenshot": False,
            },
        )
        order = [t for t, _a in calls if t in ("browser_type", "browser_click")]
        self.assertEqual(order[:2], ["browser_type", "browser_click"], summary)

    def test_same_control_three_times_stops_with_a_hint(self) -> None:
        n = {"i": 0}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "get_browser_state":
                n["i"] += 1  # the page keeps changing (caret, suggestions), so the plain loop guard never fires
                return _ok({"title": "Home", "action_refs": [{"ref": "s1", "role": "searchbox", "name": "Search Wikipedia", "value": ""}], "content_refs": [{"text": f"tick {n['i']}"}]})
            return _ok()

        router = _Router([_decision("click_candidate", "0")] * 8)
        eng = SystemOneEngine(router=router)  # type: ignore[arg-type]
        summary, _ = eng.act(exec_tool, {"target_id": "t", "tab_id": "x", "goal": "Open the search", "max_steps": 8, "return_final_screenshot": False})
        self.assertEqual(summary["status"], "escalate_system2")
        self.assertIn("in a row", summary["reason"])
        self.assertIn("text_inputs", summary["reason"])
        self.assertLess(summary["steps_executed"], 8)

    def test_goal_stated_text_is_typed_without_text_inputs(self) -> None:
        typed: list[str] = []
        state = {"v": ""}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "get_browser_state":
                return _ok({"title": "Home", "action_refs": [{"ref": "s1", "role": "searchbox", "name": "Search Wikipedia", "value": state["v"]}]})
            if tool == "browser_type":
                typed.append(args["text"])
                state["v"] = args["text"]
                return _ok()
            return _err("unexpected " + tool)

        router = _Router([_decision("type_into_candidate", "0"), _decision("done", "NONE", noul=0.99)])
        eng = SystemOneEngine(router=router)  # type: ignore[arg-type]
        summary, _ = eng.act(exec_tool, {"target_id": "t", "tab_id": "x", "goal": 'Type "Wayland protocol" into "Search Wikipedia"', "return_final_screenshot": False})
        self.assertEqual(typed, ["Wayland protocol"])
        self.assertEqual(summary["status"], "completed", summary)
        self.assertEqual(summary["implicit_text_inputs"], ["search wikipedia"])


class TestActReports(unittest.TestCase):
    def _escalating_act(self, extra: dict[str, Any] | None = None, exec_extra: Any = None) -> dict[str, Any]:
        png = base64.b64encode(b"\x89PNG-fake").decode()

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if exec_extra:
                r = exec_extra(tool, args)
                if r is not None:
                    return r
            if tool == "get_browser_state":
                return _ok(
                    {"title": "Settings", "action_refs": [{"ref": "a", "role": "button", "name": "Apply"}, {"ref": "b", "role": "button", "name": "Cancel"}], "content_refs": [{"text": "Choose options"}]},
                    content=[{"type": "text", "text": "ok"}, {"type": "image", "data": png, "mimeType": "image/png"}],
                )
            return _ok()

        router = _Router([_decision("click_candidate", "0", ak=0.2, cc=0.3, dist={"0": 0.3, "1": 0.25})])
        eng = SystemOneEngine(router=router)  # type: ignore[arg-type]
        params = {"target_id": "t", "tab_id": "x", "goal": 'Click "Export"', "return_final_screenshot": False}
        params.update(extra or {})
        summary, _ = eng.act(exec_tool, params)
        return summary

    def test_failure_report_has_step_expectation_candidates_and_screenshot(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(realwork, "FAIL_DIR", tmp):
                summary = self._escalating_act()
            self.assertEqual(summary["status"], "escalate_system2")
            rep = summary["failure_report"]
            self.assertEqual(rep["outcome"], "escalate_system2")
            self.assertGreaterEqual(rep["stopped_on_step"], 1)
            self.assertIn("Export", rep["expected"])
            self.assertTrue(rep["saw"])
            self.assertEqual([c["label"] for c in rep["candidates_considered"]][:2], ["Apply", "Cancel"])
            self.assertGreater(rep["candidates_considered"][0]["score"], rep["candidates_considered"][1]["score"])
            self.assertTrue(os.path.isfile(rep["screenshot_path"]))
            self.assertEqual(oct(os.stat(rep["screenshot_path"]).st_mode & 0o777), "0o600")
            self.assertTrue(rep["next_step"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_completed_has_no_failure_report(self) -> None:
        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            return _ok({"title": "T", "action_refs": [{"ref": "a", "role": "button", "name": "Apply"}]}) if tool == "get_browser_state" else _ok()

        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        summary, _ = eng.act(exec_tool, {"target_id": "t", "tab_id": "x", "goal": "nothing to do", "return_final_screenshot": False})
        self.assertEqual(summary["status"], "completed")
        self.assertNotIn("failure_report", summary)

    def test_watch_dir_reports_files_created_during_the_call(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "old.txt").write_text("old")

            def writer(tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
                if tool == "browser_click":
                    (tmp / "export.stl").write_text("solid")
                    (tmp / "old.txt").write_text("old changed")
                return None

            def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
                if tool == "get_browser_state":
                    return _ok({"title": "T", "action_refs": [{"ref": "a", "role": "button", "name": "Export"}]})
                writer(tool, args)
                return _ok()

            eng = SystemOneEngine(router=_Router([_decision("click_candidate", "0"), _decision("done", "NONE", noul=0.99)]))  # type: ignore[arg-type]
            summary, _ = eng.act(exec_tool, {"target_id": "t", "tab_id": "x", "goal": 'Click "Export"', "watch_dir": str(tmp), "return_final_screenshot": False})
            fc = summary["files_changed"]
            self.assertEqual([f["path"] for f in fc["created"]], [str(tmp / "export.stl")])
            self.assertEqual([f["path"] for f in fc["modified"]], [str(tmp / "old.txt")])
            self.assertEqual(fc["count"], 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_windows_opened_by_the_action_are_reported(self) -> None:
        wins = {"n": 0}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "list_windows":
                base = [{"pid": 7, "window_id": 1, "title": "Main", "width": 800, "height": 600}]
                if wins["n"]:
                    base.append({"pid": 7, "window_id": 2, "title": "Save as", "width": 400, "height": 300})
                    base.append({"pid": 99, "window_id": 3, "title": "Other app"})
                return _ok({"windows": base})
            if tool == "get_window_state":
                return _ok({"window_title": "Main", "elements": [{"role": "push button", "label": "Save", "element_token": "tk", "actions": ["click"], "frame": {"x": 1, "y": 1, "w": 40, "h": 20}}, {"role": "push button", "label": "Close", "element_token": "tk2", "actions": ["click"]}]})
            if tool == "click":
                wins["n"] += 1
                return _ok()
            return _ok()

        eng = SystemOneEngine(router=_Router([_decision("click_candidate", "0"), _decision("done", "NONE", noul=0.99)]))  # type: ignore[arg-type]
        summary, _ = eng.act(exec_tool, {"pid": 7, "window_id": 1, "goal": 'Click "Save"', "return_final_screenshot": False})
        self.assertEqual([w["title"] for w in summary.get("windows_opened", [])], ["Save as"])


# ---------------------------------------------------------------------------------------------
# Overlays
# ---------------------------------------------------------------------------------------------
class TestOverlayDismiss(unittest.TestCase):
    def test_single_close_on_a_consent_banner(self) -> None:
        cands = [_cand("button", "Close"), _cand("button", "Search")]
        tgt = realwork.find_overlay_dismiss(cands, ["We use cookies to improve your experience"], 'Click "Search"', ["Search"])
        self.assertEqual(tgt["label"], "Close")

    def test_accept_buttons_are_never_chosen(self) -> None:
        cands = [_cand("button", "Accept all"), _cand("button", "I agree")]
        self.assertIsNone(realwork.find_overlay_dismiss(cands, ["We use cookies"], "Click Search", []))

    def test_no_overlay_wording_means_no_dismissal(self) -> None:
        self.assertIsNone(realwork.find_overlay_dismiss([_cand("button", "Close")], ["Document saved"], "Click Open", []))

    def test_ambiguous_or_goal_named_controls_are_left_alone(self) -> None:
        two = [_cand("button", "Close"), _cand("button", "Dismiss")]
        self.assertIsNone(realwork.find_overlay_dismiss(two, ["cookie banner"], "Click Go", []))
        self.assertIsNone(realwork.find_overlay_dismiss([_cand("button", "Close")], ["cookie banner"], 'Click "Close"', ["Close"]))

    def test_act_dismisses_before_the_goal_when_opted_in(self) -> None:
        state = {"banner": True}
        clicked: list[str] = []

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "get_browser_state":
                refs = [{"ref": "go", "role": "button", "name": "Go"}]
                content = [{"text": "Results"}]
                if state["banner"]:
                    refs.append({"ref": "x", "role": "button", "name": "Close"})
                    content = [{"text": "We use cookies on this site"}]
                return _ok({"title": "Site", "action_refs": refs, "content_refs": content})
            if tool == "browser_click":
                clicked.append(args["ref"])
                if args["ref"] == "x":
                    state["banner"] = False
                return _ok()
            return _ok()

        eng = SystemOneEngine(router=_Router([_decision("click_candidate", "0"), _decision("done", "NONE", noul=0.99)]))  # type: ignore[arg-type]
        summary, _ = eng.act(exec_tool, {"target_id": "t", "tab_id": "x", "goal": 'Click "Go"', "dismiss_overlays": True, "return_final_screenshot": False})
        self.assertEqual(clicked[0], "x", clicked)
        self.assertEqual(summary["overlays_dismissed"], [{"label": "Close", "ok": True}])
        # Not opted in: the banner is left alone.
        state["banner"], clicked[:] = True, []
        eng2 = SystemOneEngine(router=_Router([_decision("click_candidate", "0"), _decision("done", "NONE", noul=0.99)]))  # type: ignore[arg-type]
        s2, _ = eng2.act(exec_tool, {"target_id": "t", "tab_id": "x", "goal": 'Click "Go"', "return_final_screenshot": False})
        self.assertNotIn("x", clicked)
        self.assertNotIn("overlays_dismissed", s2)


# ---------------------------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------------------------
class TestFiles(unittest.TestCase):
    def test_snapshot_diff_and_growth(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "sub").mkdir()
            (tmp / "a.txt").write_text("1")
            (tmp / "link").symlink_to(tmp / "a.txt")
            before = realwork.snapshot_dir(str(tmp))
            self.assertNotIn(str(tmp / "link"), before)
            (tmp / "sub" / "b.bin").write_bytes(b"xx")
            (tmp / "a.txt").write_text("123")
            sleeps: list[float] = []

            def grow(sec: float) -> None:
                sleeps.append(sec)
                with open(tmp / "sub" / "b.bin", "ab") as f:
                    f.write(b"more")

            rep = realwork.files_report(str(tmp), before, sleep=grow)
            self.assertEqual([f["path"] for f in rep["created"]], [str(tmp / "sub" / "b.bin")])
            self.assertEqual([f["path"] for f in rep["modified"]], [str(tmp / "a.txt")])
            self.assertEqual(rep["still_growing"], [str(tmp / "sub" / "b.bin")])
            self.assertEqual(sleeps, [0.3])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_bad_directory_is_a_value_error(self) -> None:
        with self.assertRaises(ValueError):
            realwork.snapshot_dir("/definitely/not/here")

    def test_bridge_tool_token_flow(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
            srv._file_marks = None
            r1 = srv._files_changed({"directory": str(tmp)})
            token = r1["structuredContent"]["token"]
            (tmp / "out.gcode").write_text("G1")
            r2 = srv._files_changed({"directory": str(tmp), "token": token})
            self.assertEqual([f["path"] for f in r2["structuredContent"]["created"]], [str(tmp / "out.gcode")])
            self.assertTrue(srv._files_changed({"directory": str(tmp), "token": "nope"})["isError"])
            r3 = srv._files_changed({"directory": str(tmp), "since_s": 60})
            self.assertEqual(r3["structuredContent"]["count"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# wait_for
# ---------------------------------------------------------------------------------------------
class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class TestWaitFor(unittest.TestCase):
    def _run(self, exec_tool: Any, params: dict[str, Any]) -> dict[str, Any]:
        clk = _Clock()
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        return realwork.run_wait_for(eng, exec_tool, params, sleep=clk.sleep, clock=clk.now)

    def test_text_appears_after_some_polls(self) -> None:
        n = {"i": 0}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            n["i"] += 1
            labels = ["Rendering 40%"] if n["i"] < 4 else ["Render complete"]
            return _ok({"window_title": "App", "elements": [{"role": "label", "label": t} for t in labels]})

        res = self._run(exec_tool, {"pid": 1, "window_id": 2, "text_appears": "render complete", "use_ocr": "never", "timeout_ms": 20000})
        self.assertEqual(res["status"], "satisfied")
        self.assertGreater(res["polls"], 1)
        self.assertTrue(res["conditions"][0]["met"])

    def test_text_disappears_needs_clean_absence(self) -> None:
        n = {"i": 0}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            n["i"] += 1
            labels = ["Please wait"] if n["i"] < 3 else ["Ready"]
            return _ok({"window_title": "App", "elements": [{"role": "label", "label": t} for t in labels]})

        res = self._run(exec_tool, {"pid": 1, "window_id": 2, "text_disappears": "please wait", "use_ocr": "never"})
        self.assertEqual(res["status"], "satisfied")
        self.assertGreaterEqual(res["polls"], 3)

    def test_timeout_is_a_clear_result(self) -> None:
        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            return _ok({"window_title": "App", "elements": [{"role": "label", "label": "Working"}]})

        res = self._run(exec_tool, {"pid": 1, "window_id": 2, "text_appears": "Done", "use_ocr": "never", "timeout_ms": 3000})
        self.assertEqual(res["status"], "timeout")
        self.assertFalse(res["satisfied"])
        self.assertEqual(res["unmet"], ["text_appears: Done"])
        self.assertIn("hint", res)
        self.assertGreaterEqual(res["waited_ms"], 3000)

    def test_element_enabled(self) -> None:
        n = {"i": 0}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            n["i"] += 1
            return _ok({"window_title": "A", "elements": [{"role": "push button", "label": "Export", "enabled": n["i"] >= 3, "element_token": "t", "actions": ["click"]}]})

        res = self._run(exec_tool, {"pid": 1, "window_id": 2, "element_enabled": "Export"})
        self.assertEqual(res["status"], "satisfied")

    def test_window_title_appears(self) -> None:
        n = {"i": 0}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            n["i"] += 1
            wins = [{"pid": 5, "window_id": 1, "title": "Main"}]
            if n["i"] > 2:
                wins.append({"pid": 5, "window_id": 2, "title": "Export Complete"})
            return _ok({"windows": wins})

        res = self._run(exec_tool, {"pid": 5, "window_title": "export complete"})
        self.assertEqual(res["status"], "satisfied")
        res2 = self._run(lambda t, a: _ok({"windows": [{"pid": 5, "window_id": 1, "title": "Main"}]}), {"pid": 5, "window_title_gone": "Wizard"})
        self.assertEqual(res2["status"], "satisfied")

    def test_window_title_needs_a_scope(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            realwork.run_wait_for(eng, lambda t, a: _ok({"windows": [{"pid": 1, "window_id": 1, "title": "Inbox"}]}), {"window_title": "Inbox"})

    def test_file_stable_sees_same_size_rewrite(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / "r.bin"
            f.write_bytes(b"a" * 8)
            clk = _Clock()
            n = {"i": 0}

            def sleeper(sec: float) -> None:
                clk.sleep(sec)
                n["i"] += 1
                if n["i"] <= 4:  # rewritten in place, size constant, mtime moves
                    f.write_bytes(bytes([65 + n["i"]]) * 8)
                    os.utime(f, ns=(n["i"] * 10**9, n["i"] * 10**9))

            eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
            res = realwork.run_wait_for(eng, lambda t, a: _ok(), {"file_stable": str(f), "stable_ms": 1000, "poll_ms": 400, "timeout_ms": 60000}, sleep=sleeper, clock=clk.now)
            self.assertEqual(res["status"], "satisfied", res)
            self.assertGreater(n["i"], 4)  # not satisfied while it was still being rewritten
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_file_exists_and_stable_waits_for_growth_to_stop(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / "render.png"
            clk = _Clock()
            sizes = iter([10, 20, 30, 30, 30, 30, 30, 30])

            def sleeper(sec: float) -> None:
                clk.sleep(sec)
                try:
                    f.write_bytes(b"x" * next(sizes))
                except StopIteration:
                    pass

            eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
            res = realwork.run_wait_for(
                eng, lambda t, a: _ok(), {"file_stable": str(f), "stable_ms": 1000, "timeout_ms": 60000}, sleep=sleeper, clock=clk.now
            )
            self.assertEqual(res["status"], "satisfied", res)
            self.assertEqual(f.stat().st_size, 30)
            self.assertGreaterEqual(res["waited_ms"], 1000)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_needs_a_condition_and_reports_repeated_read_failures(self) -> None:
        with self.assertRaises(ValueError):
            self._run(lambda t, a: _ok(), {})
        res = self._run(lambda t, a: _err("gone"), {"pid": 1, "window_id": 2, "text_appears": "x", "use_ocr": "never"})
        self.assertEqual(res["status"], "error")

    def test_ocr_fallback_finds_text_the_tree_lacks(self) -> None:
        png = base64.b64encode(b"fake").decode()

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if args.get("include_screenshot"):
                return _ok({"screenshot_width": 100, "screenshot_height": 50}, content=[{"type": "image", "data": png, "mimeType": "image/png"}])
            return _ok({"window_title": "GL", "elements": []})

        with mock.patch.object(realwork, "ocr_png_phrases", return_value=([{"label": "Render Done: 100 %", "cx": 1, "cy": 1}], 1)):
            res = self._run(exec_tool, {"pid": 1, "window_id": 2, "text_appears": "render done"})
        self.assertEqual(res["status"], "satisfied")
        self.assertTrue(res["used_ocr"])


# ---------------------------------------------------------------------------------------------
# OCR helpers (real tesseract on a synthetic frame; skipped when unavailable)
# ---------------------------------------------------------------------------------------------
@unittest.skipUnless(shutil.which("tesseract"), "tesseract not installed")
class TestEnhancedOcr(unittest.TestCase):
    def _frame(self) -> bytes:
        from PIL import Image, ImageDraw, ImageFont

        im = Image.new("RGB", (400, 200), (110, 110, 110))
        d = ImageDraw.Draw(im)
        font = None
        for cand in ("/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/noto/NotoSans-Regular.ttf"):
            if os.path.exists(cand):
                font = ImageFont.truetype(cand, 9)
                break
        if font is None:
            self.skipTest("no TrueType font")
        d.text((200, 20), "1920 px", fill=(235, 235, 235), font=font)
        d.rectangle((20, 100, 120, 130), fill=(40, 90, 180))
        d.text((40, 108), "Continue", fill=(255, 255, 255), font=font)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    def test_enhanced_pass_reads_light_on_colour_button_and_maps_coordinates(self) -> None:
        phrases, _ms = ocr_png_phrases_enhanced(self._frame(), 400, 200)
        labels = {p["label"].lower(): p for p in phrases}
        self.assertIn("continue", labels)
        self.assertTrue(40 <= labels["continue"]["cx"] <= 90 and 100 <= labels["continue"]["cy"] <= 130, labels["continue"])

    def test_region_read_returns_page_coordinates(self) -> None:
        out = realwork.read_text_regions(self._frame(), 400, 200, region={"x": 190, "y": 10, "width": 100, "height": 30})
        self.assertIn("1920", out["text"])
        line = out["lines"][0]
        self.assertTrue(190 <= line["x"] <= 290 and 10 <= line["y"] <= 40, line)


class TestOcrRescueTrigger(unittest.TestCase):
    def test_rescue_only_when_a_named_target_is_unread(self) -> None:
        phrases = [{"label": "Save As"}, {"label": "Cancel"}]
        self.assertFalse(use_ocr_rescue(phrases, ["Save As"]))
        self.assertTrue(use_ocr_rescue(phrases, ["Continue"]))
        self.assertFalse(use_ocr_rescue(phrases, ["save-as"]))
        # single glyph keys: read as phrases of their own, never found "inside" another label
        self.assertTrue(use_ocr_rescue([{"label": "AC 0/"}, {"label": "1920"}], ["7"]))
        self.assertFalse(use_ocr_rescue([{"label": "AC"}, {"label": "7"}], ["7", "AC"]))


# ---------------------------------------------------------------------------------------------
# Hover before pixel click
# ---------------------------------------------------------------------------------------------
class TestHover(unittest.TestCase):
    def _call(self, params: dict[str, Any], cand: dict[str, Any]) -> tuple[bool, list[tuple[str, dict[str, Any]]]]:
        calls: list[tuple[str, dict[str, Any]]] = []

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "list_windows":
                return _ok({"windows": [{"window_id": 9, "bounds": {"x": 100, "y": 50, "width": 800, "height": 600}}]})
            return _ok()

        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        with mock.patch("engine.cua_loop.time.sleep"):
            return eng._hover_before_click(exec_tool, params, cand, (30, 40)), calls

    def test_sandbox_ocr_target_is_hovered_in_desktop_coordinates(self) -> None:
        done, calls = self._call({"sandbox": "sb", "window_id": 9}, {"source": "ocr"})
        self.assertTrue(done)
        mv = [a for t, a in calls if t == "move_cursor"][0]
        self.assertEqual((mv["scope"], mv["x"], mv["y"], mv["sandbox"]), ("desktop", 130.0, 90.0, "sb"))

    def test_never_on_the_main_desktop_or_for_ax_targets(self) -> None:
        self.assertEqual(self._call({"window_id": 9}, {"source": "ocr"})[1], [])
        self.assertEqual(self._call({"sandbox": "sb", "window_id": 9}, {"source": "ax"})[1], [])
        self.assertEqual(self._call({"sandbox": "sb", "window_id": 9, "hover_before_click": "false"}, {"source": "ocr"})[1], [])


# ---------------------------------------------------------------------------------------------
# File dialog
# ---------------------------------------------------------------------------------------------
class TestFileDialog(unittest.TestCase):
    def _run(self, params: dict[str, Any], dialog_closes: bool = True, tmp: Path | None = None) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
        calls: list[tuple[str, dict[str, Any]]] = []
        state = {"open": True}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "list_windows":
                wins = [{"pid": 4, "window_id": 1, "title": "Document"}]
                if state["open"]:
                    wins.append({"pid": 4, "window_id": 2, "title": "Save File As"})
                return _ok({"windows": wins})
            if tool == "type_text" and dialog_closes:
                state["open"] = False
                if tmp is not None:
                    (tmp / "out.stl").write_text("solid")
            return _ok()

        clk = _Clock()
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        return realwork.run_file_dialog(eng, exec_tool, params, sleep=clk.sleep, clock=clk.now), calls

    def test_save_types_path_confirms_and_checks_the_file(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            target = str(tmp / "out.stl")
            res, calls = self._run({"pid": 4, "path": target, "mode": "save"}, tmp=tmp)
            self.assertEqual(res["status"], "completed", res)
            self.assertTrue(res["file_exists"])
            tools = [t for t, _a in calls if t in ("hotkey", "type_text", "press_key")]
            self.assertEqual(tools, ["hotkey", "type_text"])  # save: name field is focused already, no Ctrl+L; path + newline in ONE step: no key after a completion popup
            typed = [a for t, a in calls if t == "type_text"][0]
            self.assertEqual((typed["text"], typed["window_id"]), (target + "\n", 2))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_dialog_that_stays_open_is_unconfirmed_not_completed(self) -> None:
        res, calls = self._run({"pid": 4, "path": "/tmp/whatever.txt", "confirm_timeout_s": 3}, dialog_closes=False)
        self.assertEqual([t for t, _a in calls].count("press_key"), 1)  # one Return as the fallback, never repeated
        self.assertTrue(res.get("return_resent"))
        self.assertEqual(res["status"], "unconfirmed")
        self.assertFalse(res["completed"])
        self.assertIn("still open", res["reason"])

    def test_save_with_missing_file_is_not_completed(self) -> None:
        res, _c = self._run({"pid": 4, "path": "/tmp/definitely-not-created-by-the-test.stl", "mode": "save"})
        self.assertFalse(res["completed"])
        self.assertEqual(res["status"], "unconfirmed_file_missing")

    def test_portal_dialog_of_another_process_is_found_in_a_sandbox_only(self) -> None:
        def make(sandbox: bool):
            calls: list[tuple[str, dict[str, Any]]] = []

            def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
                calls.append((tool, dict(args)))
                if tool == "list_windows":
                    return _ok({"windows": [{"pid": 4, "window_id": 1, "title": "Document"}, {"pid": 77, "window_id": 5, "title": "Save File"}]})
                return _ok()

            clk = _Clock()
            eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
            params: dict[str, Any] = {"pid": 4, "path": "/tmp/x.md", "wait_ms": 1000, "confirm_timeout_s": 1}
            if sandbox:
                params["sandbox"] = "sb"
            return realwork.run_file_dialog(eng, exec_tool, params, sleep=clk.sleep, clock=clk.now), calls

        res, calls = make(True)
        typed = [a for t, a in calls if t == "type_text"][0]
        self.assertEqual((typed["pid"], typed["window_id"]), (77, 5))
        self.assertEqual(make(False)[0]["status"], "no_dialog")  # never grabs another process's window on the main desktop

    def test_name_first_never_types_a_leading_slash_and_returns_as_a_key(self) -> None:
        res, calls = self._run({"pid": 4, "path": "/tmp/out dir/out.stl", "mode": "save", "strategy": "name_first", "confirm_timeout_s": 2}, dialog_closes=False)
        typed = [a["text"] for t, a in calls if t == "type_text"]
        self.assertEqual(typed, ["out.stl", "/tmp/out dir/"])
        keys = [a.get("key") for t, a in calls if t == "press_key"]
        self.assertEqual(keys, ["Home", "Return"])

    def test_overwrite_prompt_window_means_no_extra_return(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []
        state = {"typed": False}

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "type_text":
                state["typed"] = True
            if tool == "list_windows":
                wins = [{"pid": 4, "window_id": 1, "title": "Document"}, {"pid": 4, "window_id": 2, "title": "Save File As"}]
                if state["typed"]:
                    wins.append({"pid": 4, "window_id": 3, "title": "Confirm"})
                return _ok({"windows": wins})
            return _ok()

        clk = _Clock()
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        res = realwork.run_file_dialog(eng, exec_tool, {"pid": 4, "path": "/tmp/x.txt", "confirm_timeout_s": 3}, sleep=clk.sleep, clock=clk.now)
        self.assertEqual([t for t, _a in calls].count("press_key"), 0)
        self.assertFalse(res["completed"])

    def test_document_window_with_dialog_word_in_title_is_not_a_dialog(self) -> None:
        clk = _Clock()
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        calls: list[str] = []

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append(tool)
            return _ok({"windows": [{"pid": 4, "window_id": 1, "title": "export.csv - Editor"}, {"pid": 4, "window_id": 3, "title": "Open Questions - Notes"}]})

        res = realwork.run_file_dialog(eng, exec_tool, {"pid": 4, "path": "/tmp/x", "wait_ms": 1000}, sleep=clk.sleep, clock=clk.now)
        self.assertEqual(res["status"], "no_dialog")
        self.assertNotIn("type_text", calls)
        self.assertNotIn("hotkey", calls)

    def test_two_chooser_candidates_are_refused_not_guessed(self) -> None:
        clk = _Clock()
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        calls: list[str] = []

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append(tool)
            return _ok({"windows": [{"pid": 4, "window_id": 2, "title": "Save File As"}, {"pid": 4, "window_id": 3, "title": "Open Image"}]})

        res = realwork.run_file_dialog(eng, exec_tool, {"pid": 4, "path": "/tmp/x", "wait_ms": 1000}, sleep=clk.sleep, clock=clk.now)
        self.assertEqual(res["status"], "ambiguous_dialog")
        self.assertNotIn("type_text", calls)

    def test_save_of_preexisting_untouched_file_is_not_completed(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "out.stl").write_text("old")  # exists before, and the stub never rewrites it
            res, _c = self._run({"pid": 4, "path": str(tmp / "out.stl"), "mode": "save"}, dialog_closes=True, tmp=None)
            self.assertFalse(res["completed"])
            self.assertEqual(res["status"], "unconfirmed_file_missing")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_save_that_overwrites_existing_file_is_completed(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "out.stl").write_text("older")
            res, _c = self._run({"pid": 4, "path": str(tmp / "out.stl"), "mode": "save"}, tmp=tmp)  # stub rewrites it ("solid")
            self.assertTrue(res["completed"], res)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_dialog_is_reported(self) -> None:
        clk = _Clock()
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        res = realwork.run_file_dialog(
            eng, lambda t, a: _ok({"windows": [{"pid": 4, "window_id": 1, "title": "Document"}]}), {"pid": 4, "path": "/tmp/x", "wait_ms": 1000}, sleep=clk.sleep, clock=clk.now
        )
        self.assertEqual(res["status"], "no_dialog")


# ---------------------------------------------------------------------------------------------
# Launch env, sandbox names, activation environment, bridge plumbing
# ---------------------------------------------------------------------------------------------
class TestLaunchAndSandbox(unittest.TestCase):
    def test_env_prefix_quotes_and_validates(self) -> None:
        self.assertEqual(workspace_mgr.env_prefix(None), "")
        self.assertEqual(workspace_mgr.env_prefix({"HOME": "/tmp/a b", "GDK_BACKEND": "x11"}), "env HOME='/tmp/a b' GDK_BACKEND=x11 ")
        with self.assertRaises(ValueError):
            workspace_mgr.env_prefix({"BAD NAME": "x"})
        with self.assertRaises(ValueError):
            workspace_mgr.env_prefix({"A": "x\ny"})

    def test_launch_command_carries_the_env(self) -> None:
        seen: list[str] = []
        with mock.patch.object(workspace_mgr, "hydrate_desktop_env"), mock.patch.object(workspace_mgr, "resolve_desktop_command", return_value="myapp --flag"), mock.patch.object(
            workspace_mgr, "hypr_json", return_value=[]
        ), mock.patch.object(workspace_mgr, "hypr_dispatch", side_effect=lambda cmd, env=None: seen.append(cmd)), mock.patch.object(
            workspace_mgr, "_wait_new_client", return_value=None
        ), mock.patch.object(workspace_mgr, "request_telemetry_publish"):
            workspace_mgr.launch_isolated_app("myapp", slot="s", env={"TMPDIR": "/tmp/q"})
        self.assertIn("exec env TMPDIR=/tmp/q myapp --flag", seen[0])

    def test_long_sandbox_names_stay_distinct(self) -> None:
        a = sanitize_slug("sc-errands-omacalc-7503907", "sb")
        b = sanitize_slug("sc-errands-omacalc-7503908", "sb")
        self.assertNotEqual(a, b)
        self.assertLessEqual(len(a), 24)
        self.assertEqual(a, sanitize_slug("sc-errands-omacalc-7503907", "sb"))
        self.assertEqual(sanitize_slug("short-name", "sb"), "short-name")

    def test_activation_environment_uses_the_sandbox_values_not_the_users(self) -> None:
        meta = {
            "runtime_dir": "/tmp/c1000/ab12",
            "wayland_display": "wayland-9",
            "hypr_sig": "sig123",
            "dbus_address": "unix:path=/tmp/c1000/ab12/bus",
            "display": ":7",
        }
        captured: dict[str, Any] = {}

        def runner(cmd: list[str], **kw: Any) -> Any:
            captured["cmd"], captured["env"] = cmd, kw["env"]
            return mock.Mock(returncode=0)

        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000", "DISPLAY": ":0"}):
            ok = workspace_mgr.prime_activation_environment(meta, run=runner)
        self.assertTrue(ok)
        self.assertEqual(captured["cmd"][0], "dbus-update-activation-environment")
        self.assertIn("XDG_RUNTIME_DIR=/tmp/c1000/ab12", captured["cmd"])
        self.assertIn("DISPLAY=:7", captured["cmd"])
        self.assertIn("HYPRLAND_INSTANCE_SIGNATURE=sig123", captured["cmd"])
        self.assertNotIn("XDG_RUNTIME_DIR=/run/user/1000", captured["cmd"])
        self.assertEqual(captured["env"]["DBUS_SESSION_BUS_ADDRESS"], meta["dbus_address"])
        self.assertFalse(any(a.startswith("HOME=") for a in captured["cmd"]))

    def test_boot_primes_the_activation_environment(self) -> None:
        import inspect

        self.assertIn("prime_activation_environment(base_meta)", inspect.getsource(workspace_mgr._boot_sandbox_unlocked))


class TestBridgePlumbing(unittest.TestCase):
    def test_new_tools_are_advertised(self) -> None:
        names = {t["name"] for t in mcp_bridge._build_custom_tool_schemas()}
        self.assertTrue({"cua_wait_for", "cua_files_changed", "cua_read_text", "cua_file_dialog"} <= names)
        act = [t for t in mcp_bridge._build_custom_tool_schemas() if t["name"] == "cua_act"][0]["inputSchema"]["properties"]
        self.assertTrue({"watch_dir", "dismiss_overlays", "hover_before_click", "track_windows"} <= set(act))
        launch = [t for t in mcp_bridge._build_custom_tool_schemas() if t["name"] == "cua_launch_app"][0]["inputSchema"]["properties"]
        self.assertIn("env", launch)

    def test_scroll_without_a_prior_read_is_retried_once_after_reading(self) -> None:
        srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
        calls: list[tuple[str, dict[str, Any]]] = []
        state = {"read": False}

        def once(name: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((name, dict(args)))
            if name == "get_window_state":
                state["read"] = True
                return _ok()
            if not state["read"]:
                return _err("window never read", code="screenshot_context_missing")
            return _ok()

        srv._call_native_once = once  # type: ignore[method-assign]
        res = srv._call_native("scroll", {"pid": 3, "window_id": 4, "direction": "down", "sandbox": "sb"})
        self.assertFalse(res["isError"])
        self.assertEqual([c[0] for c in calls], ["scroll", "get_window_state", "scroll"])
        self.assertEqual(calls[1][1]["sandbox"], "sb")

    def test_other_errors_are_not_retried(self) -> None:
        srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
        calls: list[str] = []

        def once(name: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append(name)
            return _err("nope", code="something_else")

        srv._call_native_once = once  # type: ignore[method-assign]
        self.assertTrue(srv._call_native("click", {"pid": 3, "window_id": 4})["isError"])
        self.assertEqual(calls, ["click"])

    def test_wait_for_tool_dispatch(self) -> None:
        srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
        srv._alias_to_canonical = {}
        srv.engine = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "done.txt").write_text("x")
            res = srv._handle_tool_call_inner("cua_wait_for", {"file_exists": str(tmp / "done.txt")})
            self.assertEqual(res["structuredContent"]["status"], "satisfied")
            bad = srv._handle_tool_call_inner("cua_wait_for", {})
            self.assertTrue(bad["isError"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestOcrClickAffinity(unittest.TestCase):
    def test_targets_from_quotes_and_from_click_verbs(self) -> None:
        self.assertEqual(SystemOneEngine._goal_click_targets('Click "Save As" then click Export'), ["Save As", "Export"])
        self.assertEqual(SystemOneEngine._goal_click_targets("Click the AC button"), ["AC"])
        self.assertEqual(SystemOneEngine._goal_click_targets('Type "abc" into "Name"'), [])

    def test_unrelated_or_misread_label_has_no_affinity(self) -> None:
        self.assertFalse(SystemOneEngine._ocr_click_has_affinity("Click AC", {"label": "4", "source": "ocr"}))
        self.assertTrue(SystemOneEngine._ocr_click_has_affinity("Click AC", {"label": "AC", "source": "ocr"}))
        self.assertTrue(SystemOneEngine._ocr_click_has_affinity('Click "Slice plate"', {"label": "siiceplate", "source": "ocr"}))
        self.assertTrue(SystemOneEngine._ocr_click_has_affinity("Dismiss the dialog politely", {"label": "OK", "source": "ocr"}))

    def test_act_refuses_to_click_the_wrong_ocr_target_and_does_not_report_completed(self) -> None:
        png = base64.b64encode(b"x").decode()
        clicks: list[str] = []

        def exec_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "get_window_state":
                if args.get("include_screenshot"):
                    return _ok({"screenshot_width": 100, "screenshot_height": 80}, content=[{"type": "image", "data": png, "mimeType": "image/png"}])
                return _ok({"window_title": "Calc", "elements": []})
            if tool in ("click", "run_steps"):
                clicks.append(tool)
            return _ok()

        phrases = [{"source": "ocr", "role": "ocr_text", "label": lbl, "value": "", "actions": ["pixel_click"], "cx": 10 * i, "cy": 10, "enabled": True, "bounds": {"x": 1, "y": 1, "w": 5, "h": 5}} for i, lbl in enumerate(["4", "0", "7"], 1)]
        with mock.patch("engine.cua_loop.ocr_png_phrases", return_value=(phrases, 1)), mock.patch("engine.cua_loop.ocr_png_phrases_enhanced", return_value=([], 0)):
            eng = SystemOneEngine(router=_Router([_decision("click_candidate", "0")] * 3))  # type: ignore[arg-type]
            summary, _ = eng.act(exec_tool, {"pid": 1, "window_id": 2, "goal": "Click AC", "use_ocr": "always", "return_final_screenshot": False})
        self.assertEqual(summary["status"], "escalate_system2")
        self.assertEqual(clicks, [])
        self.assertIn("does not match", summary["reason"])



class TestRescueAddsReadings(unittest.TestCase):
    def test_rescue_merges_new_phrases_without_duplicates_and_is_cached(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        base = [{"label": "AC", "cx": 100, "cy": 20}]
        extra = [{"label": "AC", "cx": 102, "cy": 21}, {"label": "7", "cx": 40, "cy": 80}]
        with mock.patch("engine.cua_loop.ocr_png_phrases_enhanced", return_value=(extra, 5)) as enh:
            out, did = eng._rescue_ocr('Click "7"', b"png", 100, 100, base, None)
            out2, did2 = eng._rescue_ocr('Click "7"', b"png", 100, 100, base, None)
        self.assertTrue(did and did2)
        self.assertEqual([p["label"] for p in out], ["AC", "7"])
        self.assertEqual(enh.call_count, 1)  # same frame: second call served from the cache

    def test_no_rescue_when_everything_named_was_read_or_nothing_is_named(self) -> None:
        eng = SystemOneEngine(router=_Router([]))  # type: ignore[arg-type]
        with mock.patch("engine.cua_loop.ocr_png_phrases_enhanced", side_effect=AssertionError("must not run")):
            self.assertEqual(eng._rescue_ocr('Click "AC"', b"p", 1, 1, [{"label": "AC", "cx": 1, "cy": 1}], None)[1], False)
            self.assertEqual(eng._rescue_ocr("Dismiss everything", b"p", 1, 1, [], None)[1], False)
            self.assertEqual(eng._rescue_ocr('Type "hello world" into "Name"', b"p", 1, 1, [{"label": "Name", "cx": 1, "cy": 1}], None)[1], False)


if __name__ == "__main__":
    unittest.main()
