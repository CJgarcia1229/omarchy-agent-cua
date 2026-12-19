"""Unit tests for SystemOneEngine dispatch fixes, Jev split recovery, and perception/OCR caching."""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.cua_loop import SystemOneEngine
from engine.perception import ocr_png_phrases, parse_ax_elements, parse_browser_refs


class _ScriptedRouter:
    """Deterministic fake DecisionRouter for testing cua_loop dispatch logic without network/GUI."""

    def __init__(self, responses: list[dict[str, Any]]):
        self.mode = "typesafe-jev"
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        backend_override: str | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        self.calls.append((state, questions))
        if not self._responses:
            return {
                "backend": "typesafe-jev",
                "model": "mock-jev",
                "latency_ms": 1,
                "bypassed": False,
                "failover": False,
                "results": {
                    "action_kind": {"answer": "done", "confidence": 0.99, "distribution": {"done": 0.99}},
                    "candidate": {"answer": "NONE", "confidence": 0.99, "distribution": {"NONE": 0.99}},
                    "goal_complete": {"answer": True, "confidence": 0.99, "noul": 0.99, "distribution": {"yes": 0.99, "no": 0.01}},
                },
            }
        return self._responses.pop(0)


def _ok(structured: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"isError": False, "content": [{"type": "text", "text": "ok"}], "structuredContent": structured or {}}


def _err(msg: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": msg}], "structuredContent": {}}


class TestLoopDispatchAndPerception(unittest.TestCase):
    def test_browser_select_dispatched_on_click_candidate_for_combobox(self) -> None:
        """Clicking a <select>/combobox must call browser_select, NOT browser_click."""
        router = _ScriptedRouter(
            [
                {
                    "backend": "typesafe-jev",
                    "model": "mock-jev",
                    "latency_ms": 2,
                    "bypassed": False,
                    "failover": False,
                    "results": {
                        "action_kind": {"answer": "click_candidate", "confidence": 0.88, "distribution": {"click_candidate": 0.88, "type_into_candidate": 0.08}},
                        "candidate": {"answer": "0", "confidence": 0.92, "distribution": {"0": 0.92}},
                        "goal_complete": {"answer": False, "confidence": 0.95, "noul": 0.05, "distribution": {"yes": 0.05, "no": 0.95}},
                    },
                },
            ]
        )
        engine = SystemOneEngine(router=router)  # type: ignore[arg-type]
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_exec(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "get_browser_state":
                return _ok(
                    {
                        "title": "Form",
                        "action_refs": [
                            {"ref": "p1:5", "role": "combobox", "name": "Severity", "value": "Low"},
                            {"ref": "p1:6", "role": "option", "name": "Low"},
                            {"ref": "p1:7", "role": "option", "name": "Critical"},
                        ],
                    }
                )
            if tool == "browser_select":
                return _ok({"selected": args.get("label")})
            return _err(f"unexpected tool {tool}")

        summary, _ = engine.act(
            fake_exec,
            {
                "target_id": "t1",
                "tab_id": "tab1",
                "decider": "typesafe-jev",
                "goal": 'Select "Critical" in "Severity"',
                "text_inputs": {"severity": "Critical"},
                "return_final_screenshot": False,
            },
        )
        self.assertEqual(summary["status"], "completed")
        sel_calls = [args for name, args in calls if name == "browser_select"]
        click_calls = [args for name, args in calls if name == "browser_click"]
        self.assertEqual(len(sel_calls), 1)
        self.assertEqual(sel_calls[0]["ref"], "p1:5")
        self.assertEqual(sel_calls[0]["label"], "Critical")
        self.assertEqual(len(click_calls), 0)
        self.assertIn("timings", summary)
        self.assertIn("dispatch_ms", summary["timings"])

    def test_browser_option_click_routes_to_parent_select(self) -> None:
        """Clicking an HTML <option> directly must call browser_select on its parent <select>."""
        router = _ScriptedRouter(
            [
                {
                    "backend": "typesafe-jev",
                    "model": "mock-jev",
                    "latency_ms": 2,
                    "bypassed": False,
                    "failover": False,
                    "results": {
                        "action_kind": {"answer": "click_candidate", "confidence": 0.93, "distribution": {"click_candidate": 0.93}},
                        "candidate": {"answer": "2", "confidence": 0.89, "distribution": {"2": 0.89}},
                        "goal_complete": {"answer": False, "confidence": 0.95, "noul": 0.05, "distribution": {"yes": 0.05, "no": 0.95}},
                    },
                },
            ]
        )
        engine = SystemOneEngine(router=router)  # type: ignore[arg-type]
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_exec(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "get_browser_state":
                return _ok(
                    {
                        "title": "Form",
                        "action_refs": [
                            {"ref": "p1:5", "role": "combobox", "name": "Severity", "value": "Low"},
                            {"ref": "p1:6", "role": "option", "name": "Low"},
                            {"ref": "p1:7", "role": "option", "name": "Critical"},
                        ],
                    }
                )
            if tool == "browser_select":
                return _ok({"selected": args.get("label")})
            return _err(f"unexpected tool {tool}")

        summary, _ = engine.act(
            fake_exec,
            {
                "target_id": "t1",
                "tab_id": "tab1",
                "decider": "typesafe-jev",
                "goal": 'Select "Critical" in "Severity"',
                "text_inputs": {"severity": "Critical"},
                "return_final_screenshot": False,
            },
        )
        self.assertEqual(summary["status"], "completed")
        sel_calls = [args for name, args in calls if name == "browser_select"]
        self.assertEqual(len(sel_calls), 1)
        self.assertEqual(sel_calls[0]["ref"], "p1:5")
        self.assertEqual(sel_calls[0]["label"], "Critical")

    def test_native_atspi_combobox_dispatched_on_click_candidate(self) -> None:
        """Clicking a native AT-SPI combobox must select the target option via set_value or popup menu."""
        router = _ScriptedRouter(
            [
                {
                    "backend": "typesafe-jev",
                    "model": "mock-jev",
                    "latency_ms": 2,
                    "bypassed": False,
                    "failover": False,
                    "results": {
                        "action_kind": {"answer": "click_candidate", "confidence": 0.91, "distribution": {"click_candidate": 0.91}},
                        "candidate": {"answer": "0", "confidence": 0.93, "distribution": {"0": 0.93}},
                        "goal_complete": {"answer": False, "confidence": 0.95, "noul": 0.05, "distribution": {"yes": 0.05, "no": 0.95}},
                    },
                },
            ]
        )
        engine = SystemOneEngine(router=router)  # type: ignore[arg-type]
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_exec(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "get_window_state":
                if args.get("window_id") == 999:
                    return _ok(
                        {
                            "window_title": "Popup",
                            "app_name": "demo",
                            "elements": [
                                {"role": "menu item", "label": "Low", "element_token": "s2:0", "actions": ["click"]},
                                {"role": "menu item", "label": "Critical", "element_token": "s2:1", "actions": ["click"]},
                            ],
                        }
                    )
                return _ok(
                    {
                        "window_title": "Native Form",
                        "app_name": "demo",
                        "elements": [
                            {"role": "combo box", "label": "Severity", "value": "Low", "element_token": "s1:0", "actions": ["click"]},
                            {"role": "push button", "label": "Save", "element_token": "s1:1", "actions": ["click"]},
                        ],
                    }
                )
            if tool == "set_value":
                return _err("unsupported on combo box")
            if tool == "click":
                if args.get("element_token") == "s1:0":
                    return _ok({"popup": {"window_id": 999}})
                if args.get("element_token") == "s2:1":
                    return _ok({"clicked": "Critical"})
            return _err(f"unexpected {tool} {args}")

        summary, _ = engine.act(
            fake_exec,
            {
                "pid": 123,
                "window_id": 10,
                "decider": "typesafe-jev",
                "goal": 'Select "Critical" in "Severity"',
                "text_inputs": {"severity": "Critical"},
                "return_final_screenshot": False,
            },
        )
        self.assertEqual(summary["status"], "completed")
        click_tokens = [args.get("element_token") for name, args in calls if name == "click"]
        self.assertEqual(click_tokens, ["s1:0", "s2:1"])

    def test_click_vs_type_split_recovers_and_promotes_to_type(self) -> None:
        """A 0.49/0.47 click-vs-type split on a confident textbox must NOT escalate and must type directly."""
        router = _ScriptedRouter(
            [
                {
                    "backend": "typesafe-jev",
                    "model": "mock-jev",
                    "latency_ms": 2,
                    "bypassed": False,
                    "failover": False,
                    "results": {
                        "action_kind": {
                            "answer": "click_candidate",
                            "confidence": 0.49,
                            "distribution": {"click_candidate": 0.49, "type_into_candidate": 0.47, "done": 0.04},
                        },
                        "candidate": {"answer": "0", "confidence": 0.85, "distribution": {"0": 0.85}},
                        "goal_complete": {"answer": False, "confidence": 0.96, "noul": 0.04, "distribution": {"yes": 0.04, "no": 0.96}},
                    },
                },
            ]
        )
        engine = SystemOneEngine(router=router)  # type: ignore[arg-type]
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_exec(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, dict(args)))
            if tool == "get_browser_state":
                return _ok(
                    {
                        "title": "Form",
                        "action_refs": [
                            {"ref": "p1:3", "role": "textbox", "name": "Issue Title", "value": ""},
                        ],
                    }
                )
            if tool == "browser_type":
                return _ok({"typed": args.get("text")})
            return _err(f"unexpected tool {tool}")

        summary, _ = engine.act(
            fake_exec,
            {
                "target_id": "t1",
                "tab_id": "tab1",
                "decider": "typesafe-jev",
                "goal": 'Type "Fix repaint" into "Issue Title"',
                "text_inputs": {"title": "Fix repaint"},
                "return_final_screenshot": False,
            },
        )
        self.assertEqual(summary["status"], "completed")
        type_calls = [args for name, args in calls if name == "browser_type"]
        self.assertEqual(len(type_calls), 1)
        self.assertEqual(type_calls[0]["text"], "Fix repaint")
        self.assertFalse(type_calls[0]["replace"])

    def test_parse_ax_elements_always_extracts_markdown_labels(self) -> None:
        st = {
            "elements": [
                {"role": "label", "label": "Header"},
                {"role": "button", "label": "Run Export", "element_token": "s1:1", "actions": ["click"]},
            ],
            "tree_markdown": '- [1] button "Run Export"\n  - label = "Status: Exported omega-v2 (with-meta)"\n',
        }
        cands, status_lines = parse_ax_elements(st)
        self.assertEqual(len(cands), 1)
        self.assertIn("Status: Exported omega-v2 (with-meta)", status_lines)

    def test_parse_browser_refs_links_options_to_parent_select(self) -> None:
        st = {
            "action_refs": [
                {"ref": "p1:5", "role": "combobox", "name": "Severity"},
                {"ref": "p1:9", "role": "option", "name": "Critical"},
            ]
        }
        cands, _ = parse_browser_refs(st)
        opt = next(c for c in cands if c["role"] == "option")
        self.assertEqual(opt.get("parent_select_ref"), "p1:5")

    def test_ocr_frame_cache_and_diff_crop(self) -> None:
        from PIL import Image, ImageDraw

        def render_img(status_text: str) -> bytes:
            im = Image.new("RGB", (640, 320), (20, 24, 30))
            draw = ImageDraw.Draw(im)
            draw.text((40, 40), "Launch Render", fill=(245, 245, 245))
            draw.text((40, 220), status_text, fill=(245, 245, 245))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()

        png1 = render_img("Viewport Idle")
        p1, _ = ocr_png_phrases(png1, 640, 320, cache_key="unit-test-win")
        # Exact cache hit on identical frame
        p1_cached, ms_cached = ocr_png_phrases(png1, 640, 320, cache_key="unit-test-win")
        self.assertLessEqual(ms_cached, 5)
        self.assertEqual([c["label"] for c in p1], [c["label"] for c in p1_cached])

        # Changed-region crop OCR when only bottom status changes
        png2 = render_img("Render Active")
        p2, _ = ocr_png_phrases(png2, 640, 320, cache_key="unit-test-win")
        labels2 = " ".join(c["label"] for c in p2)
        self.assertIn("Render", labels2)


if __name__ == "__main__":
    unittest.main()
