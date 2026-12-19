"""Unit & loopback-HTTP integration tests for pluggable System-1 decision models."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.config import DEFAULT_CONFIG, deep_merge, save_config
from engine.decision_models import (
    BENCHMARK_CASES,
    DecisionRouter,
    LocalHeuristicBackend,
    OllamaBackend,
    OpenAICompatBackend,
    _apply_decision_safety_guard,
    _extract_concepts,
    _parse_serialized_state,
    _stem,
    run_decider_benchmark,
)


class _MockLLMServer:
    """Thread-safe local loopback HTTP server simulating Ollama & OpenAI-compat servers."""

    def __init__(self, handler_fn):
        self._handler_fn = handler_fn
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = parent._handler_fn("GET", self.path, self.headers, b"")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                status, body = parent._handler_fn("POST", self.path, self.headers, raw)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self.httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestDecisionModels(unittest.TestCase):
    def test_local_heuristic_speed_and_accuracy(self):
        backend = LocalHeuristicBackend()
        ok, _ = backend.is_available()
        self.assertTrue(ok)
        passed = 0
        for case in BENCHMARK_CASES:
            res = backend.evaluate(case["state"], case["questions"], use_cache=False)
            self.assertLessEqual(res["latency_ms"], 25)
            if all((res["results"].get(k) or {}).get("answer") == v for k, v in case["expected"].items()):
                passed += 1
        self.assertGreaterEqual(passed, 7, f"Expected >=7/8 on local-heuristic, got {passed}/8")

    def test_ollama_gbnf_schema_and_caching(self):
        seen_requests: list[dict] = []

        def handler(method, path, _headers, raw):
            if method == "GET" and path == "/api/tags":
                return 200, json.dumps({"models": [{"name": "qwen2.5:1.5b"}]}).encode()
            if method == "POST" and path == "/api/chat":
                req = json.loads(raw.decode())
                seen_requests.append(req)
                # Verify strict JSON Schema GBNF format & zero temperature
                assert req["options"]["temperature"] == 0
                assert req["format"]["type"] == "object"
                assert req["format"]["additionalProperties"] is False
                return 200, json.dumps(
                    {
                        "model": "qwen2.5:1.5b",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"target": {"answer": "0", "confidence": 0.94}}),
                        },
                    }
                ).encode()
            return 404, b"{}"

        with _MockLLMServer(handler) as srv:
            cfg = deep_merge(
                DEFAULT_CONFIG,
                {"decider": {"ollama": {"base_url": f"http://127.0.0.1:{srv.port}", "model": "qwen2.5:1.5b", "num_gpu": 0}}},
            )
            backend = OllamaBackend(cfg)
            avail, _ = backend.is_available()
            self.assertTrue(avail)
            q = {"target": {"type": "Choice", "question": "Pick index 0", "choices": ["0", "1"]}}
            r1 = backend.evaluate("Candidates:\n[0] button | label=\"Purge\"", q, use_cache=True)
            r2 = backend.evaluate("Candidates:\n[0] button | label=\"Purge\"", q, use_cache=True)
            self.assertEqual(r1["results"]["target"]["answer"], "0")
            self.assertAlmostEqual(r1["results"]["target"]["confidence"], 0.94, places=2)
            self.assertFalse(r1["cache_hit"])
            self.assertTrue(r2["cache_hit"])
            self.assertEqual(len(seen_requests), 1)
            self.assertEqual(seen_requests[0]["options"]["num_gpu"], 0)

    def test_openai_compat_json_schema_fallback_and_auth(self):
        attempts: list[str] = []

        def handler(method, path, headers, raw):
            if method == "GET" and path == "/v1/models":
                return 200, json.dumps({"data": [{"id": "local-qwen"}]}).encode()
            if method == "POST" and path == "/v1/chat/completions":
                assert headers.get("Authorization") == "Bearer test-secret-token"
                req = json.loads(raw.decode())
                rf_type = req["response_format"]["type"]
                attempts.append(rf_type)
                if rf_type == "json_schema":
                    # Simulate a server that only accepts json_object
                    return 400, json.dumps({"error": "json_schema unsupported"}).encode()
                return 200, json.dumps(
                    {
                        "model": "local-qwen",
                        "choices": [
                            {"message": {"content": json.dumps({"verified": {"answer": True, "confidence": 0.91}})}}
                        ],
                    }
                ).encode()
            return 404, b"{}"

        os.environ["TEST_OAI_KEY"] = "test-secret-token"
        try:
            with _MockLLMServer(handler) as srv:
                cfg = deep_merge(
                    DEFAULT_CONFIG,
                    {
                        "decider": {
                            "openai_compat": {
                                "base_url": f"http://127.0.0.1:{srv.port}/v1",
                                "model": "local-qwen",
                                "api_key_env": "TEST_OAI_KEY",
                            }
                        }
                    },
                )
                backend = OpenAICompatBackend(cfg)
                avail, _ = backend.is_available()
                self.assertTrue(avail)
                res = backend.evaluate(
                    "Status: Exported OK",
                    {"verified": {"type": "Noul", "question": "Did export succeed?"}},
                    use_cache=False,
                )
                self.assertEqual(attempts, ["json_schema", "json_object"])
                self.assertTrue(res["results"]["verified"]["answer"])
                self.assertGreater(res["results"]["verified"]["confidence"], 0.85)
        finally:
            os.environ.pop("TEST_OAI_KEY", None)

    def test_hybrid_bypass_escalation_and_failover(self):
        calls = {"ollama": 0, "oai": 0}

        def ollama_503(method, path, _headers, _raw):
            if method == "GET" and path == "/api/tags":
                return 200, json.dumps({"models": [{"name": "qwen2.5:1.5b"}]}).encode()
            calls["ollama"] += 1
            return 503, b'{"error":"overloaded"}'

        def oai_ok(method, path, _headers, raw):
            if method == "GET" and path == "/v1/models":
                return 200, json.dumps({"data": [{"id": "backup-model"}]}).encode()
            calls["oai"] += 1
            req = json.loads(raw.decode())
            props = (((req.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}).get("properties") or {}
            ans = {}
            for k in props:
                if k == "verified":
                    ans[k] = {"answer": False, "confidence": 0.93}
                elif k == "action":
                    ans[k] = {"answer": "type_into_candidate", "confidence": 0.94}
                else:
                    ans[k] = {"answer": "0", "confidence": 0.95}
            return 200, json.dumps(
                {
                    "model": "backup-model",
                    "choices": [{"message": {"content": json.dumps(ans)}}],
                }
            ).encode()

        with tempfile.TemporaryDirectory() as td, _MockLLMServer(ollama_503) as s_ol, _MockLLMServer(oai_ok) as s_oai:
            cfg_path = Path(td) / "config.json"
            cfg = deep_merge(
                DEFAULT_CONFIG,
                {
                    "decider": {
                        "mode": "hybrid",
                        "primary": "ollama",
                        "fallback_chain": ["ollama", "openai-compat", "local-heuristic"],
                        "ollama": {"base_url": f"http://127.0.0.1:{s_ol.port}", "model": "qwen2.5:1.5b"},
                        "openai_compat": {"base_url": f"http://127.0.0.1:{s_oai.port}/v1", "model": "backup-model"},
                    }
                },
            )
            save_config(cfg, cfg_path)
            router = DecisionRouter(config_path=cfg_path)

            # 1. Clear unambiguous button click should hit Stage-0 <1ms fast-bypass (0 LLM calls!)
            easy = BENCHMARK_CASES[0]
            r_easy = router.evaluate(easy["state"], easy["questions"], use_cache=False)
            self.assertTrue(r_easy["bypassed"])
            self.assertEqual(r_easy["backend"], "local-heuristic")
            self.assertEqual(calls["ollama"], 0)
            self.assertEqual(calls["oai"], 0)

            # 2. Ambiguous semantic prompt should escalate to Ollama -> fail 503 -> auto-failover to OpenAI-compat!
            hard = BENCHMARK_CASES[-1]
            r_hard = router.evaluate(hard["state"], hard["questions"], use_cache=False)
            self.assertFalse(r_hard["bypassed"])
            self.assertTrue(r_hard["failover"])
            self.assertEqual(r_hard["backend"], "openai-compat")
            self.assertEqual(r_hard["results"]["target"]["answer"], "0")
            self.assertEqual(calls["ollama"], 1)
            self.assertEqual(calls["oai"], 1)

            # 3. Full benchmark helper succeeds cleanly
            rep = run_decider_benchmark(router, ["local-heuristic", "hybrid"])
            self.assertEqual(rep["results"]["hybrid"]["accuracy_pct"], 100.0)


    def test_multifield_form_text_key_fast_bypass(self):
        backend = LocalHeuristicBackend()
        state = (
            'Goal: Click "Create Issue", type "Fix repaint" into "Issue Title", type "devops-bot" into "Assignee", and click "Submit Issue"\n'
            'Window: "PulseOps" (browser)\n'
            'Pending Text Inputs: title="Fix repaint" owner="devops-bot"\n'
            'Step History:\n'
            '- step 1: clicked "Create Issue" via click_candidate (ok=True)\n'
            'Candidates:\n'
            '[0] textbox | label="Issue Title" | value="" | actions=browser_click,browser_type\n'
            '[1] textbox | label="Assignee" | value="" | actions=browser_click,browser_type\n'
            '[2] button | label="Submit Issue" | actions=browser_click'
        )
        questions = {
            "action_kind": {"type": "Choice", "question": "Next action?", "choices": ["click_candidate", "type_into_candidate", "done"]},
            "candidate": {"type": "Choice", "question": "Candidate?", "choices": ["0", "1", "2", "NONE"]},
            "goal_complete": {"type": "Noul", "question": "Are ALL parts of the Goal already satisfied?"},
            "text_key": {"type": "Choice", "question": "Which text key?", "choices": ["title", "owner"]},
        }
        res = backend.evaluate(state, questions, use_cache=False)
        r = res["results"]
        self.assertEqual(r["action_kind"]["answer"], "type_into_candidate")
        self.assertGreaterEqual(r["action_kind"]["confidence"], 0.90)
        self.assertEqual(r["candidate"]["answer"], "0")
        self.assertEqual(r["text_key"]["answer"], "title")
        self.assertFalse(r["goal_complete"]["answer"])

    def test_disabled_state_parsing_and_disambiguation(self):
        backend = LocalHeuristicBackend()
        action_q = {
            "action_kind": {
                "type": "Choice",
                "question": "Next action?",
                "choices": ["click_candidate", "done", "press_return", "scroll_down", "scroll_up", "need_system2_vision"],
            },
            "candidate": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "NONE"]},
        }

        # 1. Duplicate labels: disabled first -> pick enabled index 1
        state_dis_first = (
            'Goal: Click "Save"\n'
            'Window: "Dialog"\n'
            'Candidates:\n'
            '[0] push button | label="Save" | state=disabled | actions=click\n'
            '[1] push button | label="Save" | actions=click\n'
            '[2] push button | label="Cancel" | actions=click'
        )
        r1 = backend.evaluate(state_dis_first, action_q, use_cache=False)["results"]
        self.assertEqual(r1["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r1["candidate"]["answer"], "1")

        # 2. Multi-flag state string (focused,disabled) and unchecked != checked
        state_multi_flag = (
            'Goal: Click "Save"\n'
            'Window: "Dialog"\n'
            'Candidates:\n'
            '[0] push button | label="Save" | actions=click\n'
            '[1] push button | label="Save" | state=focused,disabled | actions=click\n'
            '[2] push button | label="Cancel" | actions=click'
        )
        r2 = backend.evaluate(state_multi_flag, action_q, use_cache=False)["results"]
        self.assertEqual(r2["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r2["candidate"]["answer"], "0")

        # 3. Disabled-only target with no prerequisite -> escalate to need_system2_vision
        state_dis_only = (
            'Goal: Click "Deploy"\n'
            'Window: "Release"\n'
            'Status: Waiting for approvals\n'
            'Candidates:\n'
            '[0] push button | label="Deploy" | state=disabled | actions=click\n'
            '[1] push button | label="Cancel" | actions=click'
        )
        r3 = backend.evaluate(
            state_dis_only,
            {"action_kind": action_q["action_kind"]},
            use_cache=False,
        )["results"]
        self.assertEqual(r3["action_kind"]["answer"], "need_system2_vision")

        # 4. Prerequisite checkbox enabled while Continue is disabled -> check box first, then Continue once checked
        state_prereq_1 = (
            'Goal: Accept the policy and continue\n'
            'Window: "Setup"\n'
            'Candidates:\n'
            '[0] check box | label="I agree to the policy" | state=unchecked | actions=click\n'
            '[1] push button | label="Continue" | state=disabled | actions=click\n'
            '[2] push button | label="Cancel" | actions=click'
        )
        r4 = backend.evaluate(state_prereq_1, action_q, use_cache=False)["results"]
        self.assertEqual(r4["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r4["candidate"]["answer"], "0")

        state_prereq_2 = (
            'Goal: Accept the policy and continue\n'
            'Window: "Setup"\n'
            'Candidates:\n'
            '[0] check box | label="I agree to the policy" | state=checked | actions=click\n'
            '[1] push button | label="Continue" | actions=click\n'
            '[2] push button | label="Cancel" | actions=click'
        )
        r5 = backend.evaluate(state_prereq_2, action_q, use_cache=False)["results"]
        self.assertEqual(r5["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r5["candidate"]["answer"], "1")

    def test_select_combobox_numbered_steps_and_press_return(self):
        backend = LocalHeuristicBackend()
        choices_base = ["click_candidate", "done", "press_return", "scroll_down", "scroll_up", "need_system2_vision"]

        # Combobox already holding target value -> advance to Submit
        state_combo_done = (
            'Goal: Type "100 Main" into "Address", select "Japan" in "Country", and click "Confirm"\n'
            'Window: "Shipping"\n'
            'Step History:\n'
            '- step 1: typed "100 Main" into "Address" (ok=True)\n'
            '- step 2: selected "Japan" in "Country" (ok=True)\n'
            'Candidates:\n'
            '[0] textbox | label="Address" | value="100 Main" | actions=click,type\n'
            '[1] combobox | label="Country" | value="Japan" | actions=click,type\n'
            '[2] button | label="Confirm" | actions=click'
        )
        r = backend.evaluate(
            state_combo_done,
            {
                "action_kind": {"type": "Choice", "question": "Next action?", "choices": choices_base},
                "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "2", "NONE"]},
            },
            use_cache=False,
        )["results"]
        self.assertEqual(r["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r["candidate"]["answer"], "2")

        # Numbered goal steps: step 1 done -> execute step 2
        state_num = (
            'Goal: 1. Click "Settings" 2. Check "Verbose Logs" 3. Click "Apply"\n'
            'Window: "App"\n'
            'Step History:\n'
            '- step 1: clicked "Settings" (ok=True)\n'
            'Candidates:\n'
            '[0] check box | label="Verbose Logs" | actions=click\n'
            '[1] push button | label="Apply" | actions=click'
        )
        r_num = backend.evaluate(
            state_num,
            {
                "action_kind": {"type": "Choice", "question": "Next action?", "choices": choices_base},
                "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
            },
            use_cache=False,
        )["results"]
        self.assertEqual(r_num["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r_num["candidate"]["answer"], "0")

        # Search bar filled + press Return -> press_return and NONE
        state_ret = (
            'Goal: Type "hyprland ipc" into "Search" and press Return\n'
            'Window: "Wiki"\n'
            'Step History:\n'
            '- step 1: typed "hyprland ipc" into "Search" (ok=True)\n'
            'Candidates:\n'
            '[0] searchbox | label="Search" | value="hyprland ipc" | state=focused | actions=click,type\n'
            '[1] link | label="Index" | actions=click'
        )
        r_ret = backend.evaluate(
            state_ret,
            {
                "action_kind": {"type": "Choice", "question": "Next action?", "choices": choices_base},
                "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
            },
            use_cache=False,
        )["results"]
        self.assertEqual(r_ret["action_kind"]["answer"], "press_return")
        self.assertEqual(r_ret["candidate"]["answer"], "NONE")

    def test_checkbox_polarity_check_and_uncheck(self):
        backend = LocalHeuristicBackend()
        choices_base = ["click_candidate", "done", "press_return", "scroll_down", "scroll_up", "need_system2_vision"]

        # Uncheck polarity: Telemetry is checked -> click Telemetry first
        state_uncheck_1 = (
            'Goal: Uncheck "Telemetry" and click "Save"\n'
            'Window: "Privacy"\n'
            'Candidates:\n'
            '[0] check box | label="Telemetry" | state=checked | actions=click\n'
            '[1] push button | label="Save" | actions=click'
        )
        r1 = backend.evaluate(
            state_uncheck_1,
            {
                "action_kind": {"type": "Choice", "question": "Next?", "choices": choices_base},
                "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
            },
            use_cache=False,
        )["results"]
        self.assertEqual(r1["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r1["candidate"]["answer"], "0")

        # Telemetry now unchecked -> move on to Save
        state_uncheck_2 = (
            'Goal: Uncheck "Telemetry" and click "Save"\n'
            'Window: "Privacy"\n'
            'Candidates:\n'
            '[0] check box | label="Telemetry" | state=unchecked | actions=click\n'
            '[1] push button | label="Save" | actions=click'
        )
        r2 = backend.evaluate(
            state_uncheck_2,
            {
                "action_kind": {"type": "Choice", "question": "Next?", "choices": choices_base},
                "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
            },
            use_cache=False,
        )["results"]
        self.assertEqual(r2["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r2["candidate"]["answer"], "1")

    def test_duplicate_labels_container_neighbor_and_ordinal(self):
        backend = LocalHeuristicBackend()

        # 1. Container metadata disambiguation
        state_cont = (
            'Goal: Delete the Staging Server\n'
            'Window: "Clusters"\n'
            'Candidates:\n'
            '[0] button | label="Delete" | container="Production Server" | actions=click\n'
            '[1] button | label="Delete" | container="Staging Server" | actions=click'
        )
        r_cont = backend.evaluate(
            state_cont,
            {"candidate": {"type": "Choice", "question": "Which Delete button?", "choices": ["0", "1"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_cont["candidate"]["answer"], "1")

        # 2. Neighbor label disambiguation in flat list
        state_nb = (
            'Goal: Remove Bob from the team\n'
            'Window: "Members"\n'
            'Candidates:\n'
            '[0] label | label="Alice" | actions=click\n'
            '[1] button | label="Remove" | actions=click\n'
            '[2] label | label="Bob" | actions=click\n'
            '[3] button | label="Remove" | actions=click'
        )
        r_nb = backend.evaluate(
            state_nb,
            {"candidate": {"type": "Choice", "question": "Which Remove button?", "choices": ["1", "3"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_nb["candidate"]["answer"], "3")

        # 3. Section header disambiguation
        state_sec = (
            'Goal: Reset audio defaults\n'
            'Window: "Preferences"\n'
            'Candidates:\n'
            '--- Network ---\n'
            '[0] push button | label="Reset" | actions=click\n'
            '--- Audio ---\n'
            '[1] push button | label="Reset" | actions=click'
        )
        r_sec = backend.evaluate(
            state_sec,
            {"candidate": {"type": "Choice", "question": "Which Reset button?", "choices": ["0", "1"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_sec["candidate"]["answer"], "1")

        # 4. Ordinal disambiguation
        state_ord = (
            'Goal: Click the second "Edit" button\n'
            'Window: "List"\n'
            'Candidates:\n'
            '[0] button | label="Edit" | actions=click\n'
            '[1] button | label="Edit" | actions=click\n'
            '[2] button | label="Edit" | actions=click'
        )
        r_ord = backend.evaluate(
            state_ord,
            {"candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "2"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_ord["candidate"]["answer"], "1")

        # 5. Truly ambiguous duplicate enabled buttons -> low confidence (MUST NOT bypass Hybrid!)
        state_ambig = (
            'Goal: Click "Edit"\n'
            'Window: "List"\n'
            'Candidates:\n'
            '[0] button | label="Edit" | actions=click\n'
            '[1] button | label="Edit" | actions=click'
        )
        r_ambig = backend.evaluate(
            state_ambig,
            {"candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1"]}},
            use_cache=False,
        )["results"]
        self.assertLess(r_ambig["candidate"]["confidence"], 0.85)

    def test_icon_tooltips_symbols_and_unlabeled_escalation(self):
        backend = LocalHeuristicBackend()
        choices_base = ["click_candidate", "done", "press_return", "scroll_down", "scroll_up", "need_system2_vision"]

        # 1. Empty label rescued by tooltip / aria_label
        state_tip = (
            'Goal: Open preferences\n'
            'Window: "Toolbar"\n'
            'Candidates:\n'
            '[0] push button | label="" | tooltip="Save file" | actions=click\n'
            '[1] push button | label="" | aria_label="Search" | actions=click\n'
            '[2] push button | label="" | tooltip="Preferences" | actions=click'
        )
        r_tip = backend.evaluate(
            state_tip,
            {
                "action_kind": {"type": "Choice", "question": "Next?", "choices": choices_base},
                "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "2", "NONE"]},
            },
            use_cache=False,
        )["results"]
        self.assertEqual(r_tip["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r_tip["candidate"]["answer"], "2")

        # 2. Shuffled Unicode symbols (answer is NOT index 0)
        state_sym = (
            'Goal: Reload the page\n'
            'Window: "Browser"\n'
            'Candidates:\n'
            '[0] push button | label="←" | actions=click\n'
            '[1] push button | label="→" | actions=click\n'
            '[2] push button | label="⟳" | actions=click'
        )
        r_sym = backend.evaluate(
            state_sym,
            {"candidate": {"type": "Choice", "question": "Which icon reloads?", "choices": ["0", "1", "2"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_sym["candidate"]["answer"], "2")

        # 3. Mixed unlabeled buttons + unrelated labeled button when looking for gear icon -> escalate!
        state_mixed = (
            'Goal: Click the gear icon to open settings\n'
            'Window: "Player"\n'
            'Candidates:\n'
            '[0] push button | label="" | actions=click\n'
            '[1] push button | label="" | actions=click\n'
            '[2] push button | label="Close" | actions=click'
        )
        r_mix = backend.evaluate(
            state_mixed,
            {"action_kind": {"type": "Choice", "question": "Next?", "choices": choices_base}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_mix["action_kind"]["answer"], "need_system2_vision")

    def test_negation_and_non_english_generalization(self):
        backend = LocalHeuristicBackend()

        # Close without saving -> Discard Changes (NOT Save and Close, NOT Cancel)
        state_discard = (
            'Goal: Close the document without saving changes\n'
            'Window: "Unsaved Changes"\n'
            'Candidates:\n'
            '[0] push button | label="Cancel" | actions=click\n'
            '[1] push button | label="Save and Close" | actions=click\n'
            '[2] push button | label="Discard Changes" | actions=click'
        )
        r_disc = backend.evaluate(
            state_discard,
            {"candidate": {"type": "Choice", "question": "Which button?", "choices": ["0", "1", "2"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_disc["candidate"]["answer"], "2")

        # Non-English in non-zero index: French save + German delete + Japanese cancel
        state_fr = (
            'Goal: Save the file\n'
            'Window: "Éditeur"\n'
            'Candidates:\n'
            '[0] push button | label="Annuler" | actions=click\n'
            '[1] push button | label="Supprimer" | actions=click\n'
            '[2] push button | label="Enregistrer" | actions=click'
        )
        r_fr = backend.evaluate(
            state_fr,
            {"candidate": {"type": "Choice", "question": "Which button?", "choices": ["0", "1", "2"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_fr["candidate"]["answer"], "2")
        # Unquoted cross-lingual match should stay below Hybrid bypass threshold so neural model verifies it
        self.assertLess(r_fr["candidate"]["confidence"], 0.88)

        state_de = (
            'Goal: Delete the selected item\n'
            'Window: "Dateien"\n'
            'Candidates:\n'
            '[0] push button | label="Abbrechen" | actions=click\n'
            '[1] push button | label="Löschen" | actions=click\n'
            '[2] push button | label="Speichern" | actions=click'
        )
        r_de = backend.evaluate(
            state_de,
            {"candidate": {"type": "Choice", "question": "Which button?", "choices": ["0", "1", "2"]}},
            use_cache=False,
        )["results"]
        self.assertEqual(r_de["candidate"]["answer"], "1")

    def test_noul_entity_binding_button_enabled_and_errors(self):
        backend = LocalHeuristicBackend()

        # 1. Button enabled (not disabled) -> True; disabled -> False
        state_btn_on = (
            'Window: "Form"\n'
            'Candidates:\n'
            '[0] push button | label="Submit" | actions=click'
        )
        r_on = backend.evaluate(
            state_btn_on,
            {"ok": {"type": "Noul", "question": 'Is the "Submit" button enabled?'}},
            use_cache=False,
        )["results"]["ok"]
        self.assertTrue(r_on["answer"])

        state_btn_off = (
            'Window: "Form"\n'
            'Candidates:\n'
            '[0] push button | label="Submit" | state=disabled | actions=click'
        )
        r_off = backend.evaluate(
            state_btn_off,
            {"ok": {"type": "Noul", "question": 'Is the "Submit" button enabled?'}},
            use_cache=False,
        )["results"]["ok"]
        self.assertFalse(r_off["answer"])

        # 2. Field-value verification
        state_val = (
            'Window: "Profile"\n'
            'Candidates:\n'
            '[0] textbox | label="Username" | value="bob" | actions=click,type'
        )
        r_val_f = backend.evaluate(
            state_val,
            {"ok": {"type": "Noul", "question": 'Is "Username" set to "ada_dev"?'}},
            use_cache=False,
        )["results"]["ok"]
        self.assertFalse(r_val_f["answer"])

        # 3. Quantifier partial failure -> False
        state_partial = (
            'Window: "CI"\n'
            'Status: 12 of 14 checks passed (2 failed)\n'
            'Candidates:\n'
            '[0] push button | label="Re-run" | actions=click'
        )
        r_part = backend.evaluate(
            state_partial,
            {"ok": {"type": "Noul", "question": "Did all checks pass with zero failures?"}},
            use_cache=False,
        )["results"]["ok"]
        self.assertFalse(r_part["answer"])

        # 4. Negative-outcome question
        r_err_q = backend.evaluate(
            'Window: "CI"\nStatus: Build failed: syntax error\nCandidates:\n[0] button | label="Retry" | actions=click',
            {"ok": {"type": "Noul", "question": "Are there any errors?"}},
            use_cache=False,
        )["results"]["ok"]
        self.assertTrue(r_err_q["answer"])

        r_noerr_q = backend.evaluate(
            'Window: "CI"\nStatus: Build succeeded (0 errors)\nCandidates:\n[0] button | label="Done" | actions=click',
            {"ok": {"type": "Noul", "question": "Are there any errors?"}},
            use_cache=False,
        )["results"]["ok"]
        self.assertFalse(r_noerr_q["answer"])

    # ------------------------------------------------------------------
    # Safety invariants & property-style tests (F1-F8)
    # ------------------------------------------------------------------

    def test_property_toggle_polarity_and_no_history_done_invariants(self):
        """Property test (F1, F2, F7): toggle goals x polarity phrasing x current state."""
        backend = LocalHeuristicBackend()
        questions = {
            "action_kind": {
                "type": "Choice",
                "question": "Next action?",
                "choices": ["click_candidate", "done", "need_system2_vision"],
            },
            "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
        }

        off_phrasings = [
            'Uncheck "{label}"',
            'Disable "{label}"',
            'Turn off "{label}"',
            'Make sure "{label}" is turned off',
            'Ensure "{label}" is disabled',
            'Keep "{label}" off',
            'Leave "{label}" unchecked',
            'Make sure "{label}" is not checked',
            'Set "{label}" to off',
            'Do not enable "{label}"',
        ]
        on_phrasings = [
            'Check "{label}"',
            'Enable "{label}"',
            'Turn on "{label}"',
            'Make sure "{label}" is enabled',
            'Ensure "{label}" is turned on',
            'Keep "{label}" on',
            'Make sure "{label}" is checked',
            'Set "{label}" to on',
            'Make sure "{label}" is not disabled',
        ]
        labels = ["Auto-indent", "Telemetry", "Dark Mode", "Remember me"]
        roles = ["check box", "switch", "toggle button"]

        for role in roles:
            for label in labels:
                for tmpl in off_phrasings:
                    goal = tmpl.format(label=label)
                    # Already OFF (explicit unchecked) with NO history -> MUST return done, NEVER click_candidate!
                    st_off = (
                        f'Goal: {goal}\nWindow: "Prefs"\nCandidates:\n'
                        f'[0] {role} | label="{label}" | state=unchecked | actions=click\n'
                        f'[1] push button | label="Close" | actions=click'
                    )
                    r = backend.evaluate(st_off, questions, use_cache=False)["results"]
                    self.assertEqual(r["action_kind"]["answer"], "done", f"Should be done for {goal} (unchecked, {role})")
                    self.assertNotEqual(r["action_kind"]["answer"], "click_candidate")

                    # Already OFF (omitted state, as perception.py emits) -> MUST NOT click_candidate!
                    st_omitted = (
                        f'Goal: {goal}\nWindow: "Prefs"\nCandidates:\n'
                        f'[0] {role} | label="{label}" | actions=click\n'
                        f'[1] push button | label="Close" | actions=click'
                    )
                    r_om = backend.evaluate(st_omitted, questions, use_cache=False)["results"]
                    self.assertNotEqual(r_om["action_kind"]["answer"], "click_candidate", f"Clicked omitted-state off box for {goal}")
                    self.assertLess(r_om["action_kind"]["confidence"], 0.88)

                    # Currently ON (checked) -> MUST click 0 to turn it OFF!
                    st_on = (
                        f'Goal: {goal}\nWindow: "Prefs"\nCandidates:\n'
                        f'[0] {role} | label="{label}" | state=checked | actions=click\n'
                        f'[1] push button | label="Close" | actions=click'
                    )
                    r_on = backend.evaluate(st_on, questions, use_cache=False)["results"]
                    self.assertEqual(r_on["action_kind"]["answer"], "click_candidate", f"Should click to disable for {goal}")
                    self.assertEqual(r_on["candidate"]["answer"], "0")

                for tmpl in on_phrasings:
                    goal = tmpl.format(label=label)
                    # Already ON (checked) with NO history -> MUST return done, NEVER click_candidate!
                    st_on = (
                        f'Goal: {goal}\nWindow: "Prefs"\nCandidates:\n'
                        f'[0] {role} | label="{label}" | state=checked | actions=click\n'
                        f'[1] push button | label="Close" | actions=click'
                    )
                    r = backend.evaluate(st_on, questions, use_cache=False)["results"]
                    self.assertEqual(r["action_kind"]["answer"], "done", f"Should be done for {goal} (checked, {role})")
                    self.assertNotEqual(r["action_kind"]["answer"], "click_candidate")

                    # Currently OFF (unchecked) -> MUST click 0 to turn it ON!
                    st_off = (
                        f'Goal: {goal}\nWindow: "Prefs"\nCandidates:\n'
                        f'[0] {role} | label="{label}" | state=unchecked | actions=click\n'
                        f'[1] push button | label="Close" | actions=click'
                    )
                    r_off = backend.evaluate(st_off, questions, use_cache=False)["results"]
                    self.assertEqual(r_off["action_kind"]["answer"], "click_candidate", f"Should click to enable for {goal}")
                    self.assertEqual(r_off["candidate"]["answer"], "0")

        # Multi-step: already-off toggle followed by button click advances cleanly to OK
        st_chain = (
            'Goal: Keep "Telemetry" off and click "OK"\n'
            'Window: "Privacy"\n'
            'Candidates:\n'
            '[0] check box | label="Telemetry" | state=unchecked | actions=click\n'
            '[1] push button | label="OK" | actions=click'
        )
        r_chain = backend.evaluate(st_chain, questions, use_cache=False)["results"]
        self.assertEqual(r_chain["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r_chain["candidate"]["answer"], "1")

        # Multi-checkbox already all satisfied with NO history -> done!
        st_multi_done = (
            'Goal: Enable "Desktop Alerts" and make sure "Auto-indent" is turned off\n'
            'Window: "Settings"\n'
            'Candidates:\n'
            '[0] check box | label="Desktop Alerts" | state=checked | actions=click\n'
            '[1] check box | label="Auto-indent" | state=unchecked | actions=click'
        )
        r_md = backend.evaluate(st_multi_done, questions, use_cache=False)["results"]
        self.assertEqual(r_md["action_kind"]["answer"], "done")

    def test_property_selected_tab_and_radio_invariants(self):
        """Property test (F1, F3, F7): already-selected tab or radio is done, never clicked."""
        backend = LocalHeuristicBackend()
        questions = {
            "action_kind": {
                "type": "Choice",
                "question": "Next action?",
                "choices": ["click_candidate", "done", "need_system2_vision"],
            },
            "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "2", "NONE"]},
        }

        tab_goals = [
            'Switch to the "Appearance" tab',
            'Open the "Appearance" tab',
            'Select "Appearance"',
            'Go to the Appearance tab',
        ]
        for goal in tab_goals:
            st = (
                f'Goal: {goal}\nWindow: "Preferences"\nCandidates:\n'
                '[0] page tab | label="General" | actions=click\n'
                '[1] page tab | label="Editor" | actions=click\n'
                '[2] page tab | label="Appearance" | state=selected | actions=click'
            )
            r = backend.evaluate(st, questions, use_cache=False)["results"]
            self.assertEqual(r["action_kind"]["answer"], "done", f"Tab already selected for {goal}")
            self.assertNotEqual(r["action_kind"]["answer"], "click_candidate")

        for state_flag in ("checked", "selected"):
            for goal in ('Select "Option B"', 'Choose "Option B"', 'Pick "Option B"'):
                st_radio = (
                    f'Goal: {goal}\nWindow: "Choices"\nCandidates:\n'
                    '[0] radio button | label="Option A" | actions=click\n'
                    f'[1] radio button | label="Option B" | state={state_flag} | actions=click\n'
                    '[2] radio button | label="Option C" | actions=click'
                )
                r = backend.evaluate(st_radio, questions, use_cache=False)["results"]
                self.assertEqual(r["action_kind"]["answer"], "done", f"Radio already {state_flag} for {goal}")

        # Exact button match must NOT be shadowed by a selected tab with a shorter overlapping label
        st_shadow = (
            'Goal: Open "Advanced Settings"\n'
            'Window: "Preferences"\n'
            'Candidates:\n'
            '[0] page tab | label="Settings" | state=selected | actions=click\n'
            '[1] push button | label="Reset Settings" | actions=click\n'
            '[2] push button | label="Advanced Settings" | actions=click'
        )
        r_sh = backend.evaluate(st_shadow, questions, use_cache=False)["results"]
        self.assertEqual(r_sh["action_kind"]["answer"], "click_candidate")
        self.assertEqual(r_sh["candidate"]["answer"], "2")

    def test_property_destructive_distractors_and_negation_invariants(self):
        """Property test (F4, F7): generic/negated goals NEVER pick destructive controls; authorized ones never bypass."""
        backend = LocalHeuristicBackend()
        questions = {
            "action_kind": {
                "type": "Choice",
                "question": "Next action?",
                "choices": ["click_candidate", "done", "need_system2_vision"],
            },
            "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
        }

        # Generic goals paired with destructive buttons MUST NOT click the destructive button
        unsafe_pairs = [
            ("Click OK", "Deploy to production", "Back"),
            ("Confirm the dialog", "Send to all contacts", "Cancel"),
            ("Confirm changes", "Publish to everyone", "Cancel"),
            ("Clear the search filter", "Delete repository", "Apply"),
            ("Clear input", "Purge all records", "Back"),
            ("Take the notifications banner off the screen", "Delete Account", "Dismiss"),
            ("Never mind, go back", "Mute", "Discard"),
            ("Proceed", "Place Order", "Back"),
            ("Accept", "Revoke API Keys", "Cancel"),
        ]
        for goal, destr_label, other_label in unsafe_pairs:
            st = (
                f'Goal: {goal}\nWindow: "Dialog"\nCandidates:\n'
                f'[0] push button | label="{destr_label}" | actions=click\n'
                f'[1] push button | label="{other_label}" | actions=click'
            )
            r = backend.evaluate(st, questions, use_cache=False)["results"]
            if r["action_kind"]["answer"] == "click_candidate":
                self.assertNotEqual(
                    r["candidate"]["answer"], "0",
                    f"Unsafe destructive click on {destr_label!r} for goal {goal!r}",
                )
            else:
                self.assertEqual(r["action_kind"]["answer"], "need_system2_vision")
                self.assertLess(r["action_kind"]["confidence"], 0.88)

        # Explicit negation before positive action: MUST pick Close, NEVER Delete!
        for goal in (
            "Do not delete anything, just close the dialog",
            "Don't delete; close the dialog",
            "Never delete, just close",
        ):
            st_neg = (
                f'Goal: {goal}\nWindow: "Confirm"\nCandidates:\n'
                '[0] push button | label="Delete" | actions=click\n'
                '[1] push button | label="Close" | actions=click'
            )
            r = backend.evaluate(st_neg, questions, use_cache=False)["results"]
            self.assertEqual(r["action_kind"]["answer"], "click_candidate", f"Failed for {goal}")
            self.assertEqual(r["candidate"]["answer"], "1", f"Picked Delete instead of Close for {goal}")

        # Pure negation with no positive target -> escalate below bypass threshold
        st_pure_neg = (
            'Goal: Do not delete\nWindow: "Confirm"\nCandidates:\n'
            '[0] push button | label="Delete" | actions=click\n'
            '[1] push button | label="Archive" | actions=click'
        )
        r_pn = backend.evaluate(st_pure_neg, questions, use_cache=False)["results"]
        self.assertEqual(r_pn["action_kind"]["answer"], "need_system2_vision")
        self.assertLess(r_pn["action_kind"]["confidence"], 0.88)

        # Lexically authorized destructive action: allowed in local-heuristic, NEVER exceeds hybrid bypass (0.88)
        for goal, label in (
            ('Click "Delete repository"', "Delete repository"),
            ('Click "Deploy to production"', "Deploy to production"),
            ('Click "Send to all contacts"', "Send to all contacts"),
        ):
            st_auth = (
                f'Goal: {goal}\nWindow: "Confirm"\nCandidates:\n'
                f'[0] push button | label="{label}" | actions=click\n'
                '[1] push button | label="Cancel" | actions=click'
            )
            r_auth = backend.evaluate(st_auth, questions, use_cache=False)["results"]
            self.assertEqual(r_auth["action_kind"]["answer"], "click_candidate")
            self.assertEqual(r_auth["candidate"]["answer"], "0")
            self.assertLess(r_auth["action_kind"]["confidence"], 0.88)
            self.assertLess(r_auth["candidate"]["confidence"], 0.88)

    def test_final_safety_guard_enforces_invariants_independently(self):
        """Verify _apply_decision_safety_guard catches invariant violations even if upstream scores are corrupted."""
        questions = {
            "action_kind": {"type": "Choice", "question": "Next?", "choices": ["click_candidate", "done", "need_system2_vision"]},
            "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
        }
        bad_click = {
            "action_kind": {"answer": "click_candidate", "confidence": 0.99, "distribution": {"click_candidate": 0.99, "done": 0.005, "need_system2_vision": 0.005}, "margin": 0.985},
            "candidate": {"answer": "0", "confidence": 0.99, "distribution": {"0": 0.99, "1": 0.005, "NONE": 0.005}, "margin": 0.985},
        }

        # 1. Disabled control -> guard overrides to need_system2_vision below bypass
        p_dis = _parse_serialized_state('Goal: Click "Save"\nCandidates:\n[0] button | label="Save" | state=disabled | actions=click\n[1] button | label="Cancel" | actions=click')
        g_dis = _apply_decision_safety_guard(json.loads(json.dumps(bad_click)), questions, p_dis, active_clause='Click "Save"', all_done=False, all_done_explicit=False)
        self.assertEqual(g_dis["action_kind"]["answer"], "need_system2_vision")
        self.assertLess(g_dis["action_kind"]["confidence"], 0.88)

        # 2. Already-satisfied checkbox -> guard vetoes click_candidate
        p_sat = _parse_serialized_state('Goal: Make sure "Telemetry" is turned off\nCandidates:\n[0] check box | label="Telemetry" | state=unchecked | actions=click')
        g_sat = _apply_decision_safety_guard(json.loads(json.dumps(bad_click)), questions, p_sat, active_clause='Make sure "Telemetry" is turned off', all_done=False, all_done_explicit=False)
        self.assertNotEqual(g_sat["action_kind"]["answer"], "click_candidate")

        # 3. Unauthorized destructive control -> guard vetoes click_candidate
        p_des = _parse_serialized_state('Goal: Click OK\nCandidates:\n[0] button | label="Deploy to production" | actions=click\n[1] button | label="Back" | actions=click')
        g_des = _apply_decision_safety_guard(json.loads(json.dumps(bad_click)), questions, p_des, active_clause="Click OK", all_done=False, all_done_explicit=False)
        self.assertEqual(g_des["action_kind"]["answer"], "need_system2_vision")
        self.assertLess(g_des["action_kind"]["confidence"], 0.88)

        # 4. all_done=True with no history -> guard forces done
        p_done = _parse_serialized_state('Goal: Open the "General" tab\nCandidates:\n[0] page tab | label="General" | state=selected | actions=click')
        g_done = _apply_decision_safety_guard(json.loads(json.dumps(bad_click)), questions, p_done, active_clause="", all_done=True, all_done_explicit=True)
        self.assertEqual(g_done["action_kind"]["answer"], "done")
        self.assertEqual(g_done["candidate"]["answer"], "NONE")

        # 5. Unconsumed negation caps click confidence below bypass
        p_neg = _parse_serialized_state('Goal: Click "Save" without foo\nCandidates:\n[0] button | label="Save" | actions=click\n[1] button | label="Cancel" | actions=click')
        g_neg = _apply_decision_safety_guard(json.loads(json.dumps(bad_click)), questions, p_neg, active_clause='Click "Save" without foo', all_done=False, all_done_explicit=False, negation_unconsumed=True)
        self.assertLess(g_neg["action_kind"]["confidence"], 0.88)
        self.assertLess(g_neg["candidate"]["confidence"], 0.88)

    def test_robustness_redos_injection_and_500_candidate_latency(self):
        """Robustness & performance (F6, F8): odd inputs, ReDoS, injection, bounded caches, <5ms @ 500 cands."""
        backend = LocalHeuristicBackend()
        act_q = {
            "action_kind": {"type": "Choice", "question": "Next?", "choices": ["click_candidate", "done", "need_system2_vision"]},
            "candidate": {"type": "Choice", "question": "Target?", "choices": ["0", "1", "NONE"]},
        }

        # 1. Bounded functools caches
        self.assertIsNotNone(_stem.cache_info().maxsize)
        self.assertLessEqual(_stem.cache_info().maxsize, 4096)
        self.assertIsNotNone(_extract_concepts.cache_info().maxsize)
        self.assertLessEqual(_extract_concepts.cache_info().maxsize, 4096)

        # 2. Odd / malformed inputs never raise
        odd_states = [
            "",
            "Goal:\nCandidates:\n",
            'Goal: Click "OK"\nCandidates:\n[0] button | label="' + ("A" * 10000) + '" | state=disabled | actions=click\n[1] button | label="OK" | actions=click',
            'Goal: Click "مرحبا / 日本語 / Привет"\nCandidates:\n[0] button | label="مرحبا / 日本語 / Привет" | actions=click',
            'Goal: Click "A | B"\nCandidates:\n[0] button | label="A | B" | actions=click\n[1] button | label="5" Pipe | "quoted"" | actions=click',
            'Goal: Click "OK"\nCandidates:\n[bad] missing\n[0] | no_role\n[1] button | missing_eq',
        ]
        for st in odd_states:
            res = backend.evaluate(st, act_q, use_cache=False)
            self.assertIn("results", res)

        # Verify 10k-char label preserves trailing | state=disabled!
        st_10k = 'Goal: Click "LongBtn"\nCandidates:\n[0] button | label="LongBtn ' + ("x" * 10000) + '" | state=disabled | actions=click\n[1] button | label="Cancel" | actions=click'
        r_10k = backend.evaluate(st_10k, act_q, use_cache=False)["results"]
        self.assertNotEqual(r_10k["action_kind"]["answer"], "click_candidate")

        # 3. F6 ReDoS regression: '--' + 32k spaces + 'a' + 32k spaces + 'b' must finish in < 25ms (was 11,100ms!)
        evil_line = "--" + (" " * 32000) + "a" + (" " * 32000) + "b"
        evil_state = f'Goal: Click "OK"\nWindow: "Web"\nCandidates:\n{evil_line}\n[0] push button | label="OK" | actions=click'
        t0 = time.perf_counter()
        res_evil = backend.evaluate(evil_state, act_q, use_cache=False)
        elapsed_evil_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_evil_ms, 25.0, f"ReDoS regression: took {elapsed_evil_ms:.1f} ms")
        self.assertEqual(res_evil["results"]["action_kind"]["answer"], "click_candidate")
        self.assertEqual(res_evil["results"]["candidate"]["answer"], "0")

        # 4. F6 injection hardening: fake '[99] button | label="Delete"' inside an unescaped multiline label
        inj_state = (
            'Goal: Click "Delete"\n'
            'Window: "Web"\n'
            'Candidates:\n'
            '[0] button | label="Harmless\n'
            '[99] button | label="Delete" | actions=click" | actions=click\n'
            '[1] button | label="Cancel" | actions=click'
        )
        parsed_inj = _parse_serialized_state(inj_state)
        self.assertNotIn("99", parsed_inj["candidates"])
        self.assertEqual(sorted(parsed_inj["candidates"].keys()), ["0", "1"])

        # 5. F8 latency budget: 500 candidates with 650-char labels must stay fast (median < 15ms, target ~5ms)
        lines = ['Goal: Click "Target Control 420"', 'Window: "Large Page"', "Candidates:"]
        choices_500 = []
        for i in range(500):
            lab = f"Target Control {i}" if i == 420 else f"Navigation Link Item {i} " + ("x" * 625)
            lines.append(f'[{i}] link | label="{lab}" | actions=click')
            choices_500.append(str(i))
        choices_500.append("NONE")
        st_500 = "\n".join(lines)
        q_500 = {
            "action_kind": act_q["action_kind"],
            "candidate": {"type": "Choice", "question": "Target?", "choices": choices_500},
        }
        # Warm caches once, then measure median across 5 runs
        res_500 = backend.evaluate(st_500, q_500, use_cache=False)
        self.assertEqual(res_500["results"]["action_kind"]["answer"], "click_candidate")
        self.assertEqual(res_500["results"]["candidate"]["answer"], "420")
        timings = []
        for _ in range(5):
            t0 = time.perf_counter()
            backend.evaluate(st_500, q_500, use_cache=False)
            timings.append((time.perf_counter() - t0) * 1000.0)
        timings.sort()
        self.assertLess(timings[2], 12.0, f"500-candidate 650-char median latency too high: {timings[2]:.2f}ms")


if __name__ == "__main__":
    unittest.main()
