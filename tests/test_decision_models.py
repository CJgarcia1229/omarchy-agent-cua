"""Unit & loopback-HTTP integration tests for pluggable System-1 decision models."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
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

if __name__ == "__main__":
    unittest.main()
