"""
Pluggable System-1 Decision Models for omarchy-agent-cua.

Supports 5 interchangeable backends behind a unified Choice + Noul interface:
  1. local-heuristic  : <1ms deterministic structured UI scorer (100% offline, 0 GPU)
  2. typesafe-jev     : TypeSafe AI System-1 (/v1/systemone, HTTP Keep-Alive, ~70-150ms)
  3. ollama           : Local Ollama models with GBNF JSON-schema constrained decoding
  4. openai-compat    : Any OpenAI-compatible endpoint (llama-server, vLLM, LM Studio,
                        Groq, Cerebras, OpenRouter, OpenAI) via json_schema/json_object
  5. hybrid (default) : Sub-2ms local-heuristic fast-bypass for unambiguous controls,
                        automatic escalation to primary neural model, and ordered
                        failover down the fallback chain if offline or rate-limited.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections import OrderedDict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .config import (
    CONFIG_FILE,
    VALID_DECIDER_MODES,
    ConfigSecurityError,
    load_config,
    load_env_secret,
    load_typesafe_api_key,
    validate_endpoint_url,
)

STOP_WORDS = {
    "the", "and", "for", "with", "into", "then", "from", "that", "this", "your",
    "have", "been", "are", "was", "were", "will", "should", "must", "only", "make",
    "sure", "now", "next", "step", "currently", "screen", "window", "visible", "ui",
    "already", "completed", "complete", "goal", "finish", "finished", "based", "state",
}

TEXT_ROLES = {"text", "text box", "entry", "password text", "spin button", "searchbox", "textbox", "combobox", "combo box"}
CHECK_ROLES = {"check box", "checkbox", "toggle button", "switch", "radio button"}
TAB_ROLES = {"page tab", "tab"}
BUTTON_ROLES = {"push button", "button", "ocr_text", "link", "menu item"}


class DecisionError(Exception):
    """Safe, credential-free decision engine error."""


def _tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9_+#.-]{2,}", (text or "").lower()) if w not in STOP_WORDS]


def _quoted_phrases(text: str) -> list[str]:
    return [m.group(1) or m.group(2) for m in re.finditer(r'"([^"]+)"|\'([^\']+)\'', text or "") if (m.group(1) or m.group(2))]


def _softmax(scores: list[float], temp: float = 1.0) -> list[float]:
    if not scores:
        return []
    t = max(0.05, float(temp))
    m = max(scores)
    exps = [math.exp(max(-40.0, min(40.0, (s - m) / t))) for s in scores]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def _normalize_choice_entry(raw: Any, choices: list[str], default_conf: float = 0.72) -> dict[str, Any]:
    """Normalize a backend answer into Jev-compatible {answer, confidence, distribution, margin}."""
    if not choices:
        return {"answer": None, "confidence": 0.0, "distribution": {}, "margin": 0.0}

    answer = None
    conf = default_conf
    dist: dict[str, float] = {}

    if isinstance(raw, dict):
        cand_ans = raw.get("answer")
        if cand_ans in choices:
            answer = cand_ans
        elif cand_ans is not None:
            s_ans = str(cand_ans).strip()
            if s_ans in choices:
                answer = s_ans
            else:
                for ch in choices:
                    if ch.lower() == s_ans.lower() or ch.startswith(s_ans + " ") or s_ans.startswith(ch + " "):
                        answer = ch
                        break
        raw_conf = raw.get("confidence")
        if isinstance(raw_conf, (int, float)):
            conf = max(0.0, min(1.0, float(raw_conf)))
        raw_dist = raw.get("distribution")
        if isinstance(raw_dist, dict) and raw_dist:
            for ch in choices:
                if ch in raw_dist and isinstance(raw_dist[ch], (int, float)):
                    dist[ch] = max(0.0, float(raw_dist[ch]))
    elif isinstance(raw, str):
        s_raw = raw.strip()
        if s_raw in choices:
            answer = s_raw

    if answer is None:
        answer = choices[0]
        conf = 0.0

    if not dist:
        rem = max(0.0, 1.0 - conf)
        others = max(1, len(choices) - 1)
        dist = {ch: (conf if ch == answer else (rem / others if len(choices) > 1 else 0.0)) for ch in choices}
    else:
        s = sum(dist.values())
        if s > 0:
            dist = {k: v / s for k, v in dist.items()}
        conf = max(conf, dist.get(answer, conf))

    probs_sorted = sorted(dist.values(), reverse=True)
    margin = round((probs_sorted[0] - probs_sorted[1]) if len(probs_sorted) >= 2 else probs_sorted[0], 4)
    return {
        "answer": answer,
        "confidence": round(max(0.0, min(1.0, conf)), 4),
        "distribution": {k: round(v, 4) for k, v in dist.items()},
        "margin": margin,
    }


def _normalize_noul_entry(raw: Any) -> dict[str, Any]:
    ans = False
    conf = 0.5
    yes_p = 0.5
    no_p = 0.5
    if isinstance(raw, dict):
        val = raw.get("answer")
        if isinstance(val, bool):
            ans = val
        elif isinstance(val, str):
            ans = val.strip().lower() in ("true", "yes", "1", "satisfied")
        raw_conf = raw.get("confidence")
        if isinstance(raw_conf, (int, float)):
            conf = max(0.0, min(1.0, float(raw_conf)))
        raw_dist = raw.get("distribution")
        if isinstance(raw_dist, dict):
            yes_p = float(raw_dist.get("yes", raw_dist.get("true", conf if ans else 1.0 - conf)))
            no_p = float(raw_dist.get("no", raw_dist.get("false", 1.0 - yes_p)))
        else:
            yes_p = conf if ans else (1.0 - conf)
            no_p = 1.0 - yes_p
    elif isinstance(raw, bool):
        ans = raw
        conf = 0.85
        yes_p = 0.85 if ans else 0.15
        no_p = 1.0 - yes_p

    return {
        "answer": bool(ans),
        "confidence": round(max(0.0, min(1.0, conf)), 4),
        "distribution": {"yes": round(max(0.0, min(1.0, yes_p)), 4), "no": round(max(0.0, min(1.0, no_p)), 4)},
        "margin": round(abs(yes_p - no_p), 4),
    }


# ---------------------------------------------------------------------------
# Base protocol
# ---------------------------------------------------------------------------

class DecisionBackend(ABC):
    name: str = "base"

    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        """Fast non-destructive availability check (may check key/local socket)."""

    @abstractmethod
    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """
        Evaluate typed Choice/Noul questions against serialized UI state.
        Returns:
          {
            "results": { q_name: {answer, confidence, distribution, margin}, ... },
            "backend": str,
            "model": str,
            "latency_ms": int,
            "cache_hit": bool,
            "bypassed": bool,
            "failover": bool,
          }
        """

    def ping(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            res = self.evaluate(
                'Window: "Health Check"\nCandidates:\n[0] push button | label="Confirm" | actions=click\n[1] push button | label="Cancel" | actions=click',
                {
                    "pick": {
                        "type": "Choice",
                        "question": 'Select the candidate index matching "Confirm".',
                        "choices": ["0", "1"],
                    }
                },
                use_cache=False,
            )
            ans = (res.get("results") or {}).get("pick") or {}
            return {
                "ok": ans.get("answer") == "0",
                "backend": res.get("backend", self.name),
                "model": res.get("model", ""),
                "latency_ms": res.get("latency_ms", round((time.perf_counter() - t0) * 1000)),
                "answer": ans.get("answer"),
                "confidence": ans.get("confidence"),
            }
        except Exception as exc:
            return {
                "ok": False,
                "backend": self.name,
                "error": str(exc)[:180],
                "latency_ms": round((time.perf_counter() - t0) * 1000),
            }

    def info(self) -> dict[str, Any]:
        avail, reason = self.is_available()
        return {"backend": self.name, "available": avail, "reason": reason}


# ---------------------------------------------------------------------------
# 1. Local Heuristic Backend (<1ms deterministic local System-1)
# ---------------------------------------------------------------------------

_CAND_LINE_RE = re.compile(
    r'^\[(\d+)\]\s+([^|]+?)\s*\|\s*label="([^"]*)"(?:\s*\|\s*value="([^"]*)")?(?:\s*\|\s*state=([^|]+?))?(?:\s*\|\s*actions=([^|]+?))?(?:\s*\|\s*src=([^\s|]+))?'
)


def _parse_serialized_state(state: str) -> dict[str, Any]:
    """Parse structured state text emitted by perception/cua_loop back into typed fields."""
    goal = ""
    window = ""
    status_lines: list[str] = []
    history: list[str] = []
    pending_inputs: dict[str, str] = {}
    candidates: dict[str, dict[str, Any]] = {}

    section = ""
    for raw_line in (state or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("Goal:"):
            goal = line[5:].strip()
            section = "goal"
            continue
        if line.startswith("Window:") or line.startswith("Page:"):
            window = line.split(":", 1)[1].strip()
            section = ""
            continue
        if line.startswith("Status:"):
            status_lines.extend([s.strip() for s in line[7:].split(" | ") if s.strip()])
            section = ""
            continue
        if line.startswith("Pending Text Inputs:") or line.startswith("Text Inputs:"):
            rest = line.split(":", 1)[1].strip()
            for m in re.finditer(r'([A-Za-z0-9_.-]+)="([^"]*)"', rest):
                pending_inputs[m.group(1)] = m.group(2)
            continue
        if line.startswith("Step History:"):
            section = "history"
            continue
        if line.startswith("Candidates:"):
            section = "candidates"
            continue
        if section == "history":
            history.append(line.lstrip("- ").strip())
            continue
        m = _CAND_LINE_RE.match(line)
        if m:
            idx, role, label, val, st_flags, actions, src = m.groups()
            candidates[idx] = {
                "idx": idx,
                "role": (role or "").strip().lower(),
                "label": (label or "").strip(),
                "value": (val or "").strip(),
                "state": (st_flags or "").strip().lower(),
                "actions": (actions or "").strip().lower(),
                "src": (src or "").strip().lower(),
            }

    return {
        "goal": goal,
        "window": window,
        "status_lines": status_lines,
        "history": history,
        "pending_inputs": pending_inputs,
        "candidates": candidates,
    }


def _split_goal_clauses(goal: str) -> list[str]:
    """Split multi-step goal instructions into ordered clauses preserving quotes."""
    if not goal:
        return []
    # Mask quoted substrings before splitting on clause delimiters
    placeholders: dict[str, str] = {}

    def repl(m: re.Match[str]) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = m.group(0)
        return key

    masked = re.sub(r'"[^"]+"|\'[^\']+\'', repl, goal)
    parts = re.split(r"(?:\s*,\s*then\s+|\s+then\s+|\s*;\s*|\s*,\s+and\s+|\s+and\s+(?=(?:click|press|type|enter|check|enable|select|open|switch|toggle|fill|set|submit|save|export|run|confirm)\b)|,\s*(?=(?:click|press|type|enter|check|enable|select|open|switch|toggle|fill|set|submit|save|export|run|confirm)\b))", masked, flags=re.IGNORECASE)
    out: list[str] = []
    for part in parts:
        restored = part
        for k, v in placeholders.items():
            restored = restored.replace(k, v)
        cleaned = restored.strip(" .")
        if cleaned:
            out.append(cleaned)
    return out or [goal.strip()]


def _clause_already_satisfied(clause: str, parsed: dict[str, Any]) -> bool:
    """Conservatively detect if a sequential sub-step is already done in current UI or history."""
    low = clause.lower()
    quotes = [q.lower() for q in _quoted_phrases(clause)]
    status_blob = " ".join(parsed["status_lines"]).lower()
    hist_blob = " ".join(parsed["history"]).lower()
    cands = list(parsed["candidates"].values())

    # Typing clause: satisfied if a text candidate already holds the target text OR history typed it
    if any(v in low for v in ("type ", "enter ", "fill ", "write ", "input ", "set ")):
        for k, v in parsed["pending_inputs"].items():
            if v.lower() in low or k.lower() in low:
                # Pending input still listed => check if any candidate already has this exact value
                if any(c["value"].strip().lower() == v.strip().lower() for c in cands if c["value"]):
                    return True
                return False
        for q in quotes:
            if any(c["value"].strip().lower() == q for c in cands if c["value"]):
                return True
            if f'typed "{q}"' in hist_blob or f"text='{q}'" in hist_blob:
                return True
        if "typed " in hist_blob and not parsed["pending_inputs"]:
            return True
        return False

    # Tab switch clause: satisfied if tab has state=selected/focused or history clicked that tab
    if any(v in low for v in ("switch to", "open the ", "go to ", "tab")):
        for q in quotes:
            for c in cands:
                if c["role"] in TAB_ROLES and q in c["label"].lower() and ("selected" in c["state"] or "focused" in c["state"]):
                    return True
            if f'clicked "{q}"' in hist_blob or f'"{q}"' in hist_blob and "click" in hist_blob:
                # Only trust history if a click happened on that exact tab label
                for h in parsed["history"]:
                    if q in h.lower() and "click" in h.lower() and "ok=true" in h.lower():
                        return True
        return False

    # Checkbox / toggle clause
    if any(v in low for v in ("check ", "enable ", "toggle ", "turn on")):
        for q in quotes:
            for c in cands:
                if q in c["label"].lower() and "checked" in c["state"]:
                    return True
            for h in parsed["history"]:
                if q in h.lower() and "click" in h.lower() and "ok=true" in h.lower():
                    return True
        return False

    # Button click clause: satisfied if history clicked that exact label and status changed or confirmed
    if quotes:
        for q in quotes:
            for h in parsed["history"]:
                if q in h.lower() and "click" in h.lower() and "ok=true" in h.lower():
                    return True
            if ("export" in q or "save" in q or "submit" in q) and (
                "exported" in status_blob or "saved" in status_blob or "submitted" in status_blob or "complete" in status_blob
            ):
                return True
    return False


def _score_candidate(cand: dict[str, Any], query: str, *, want_text_input: bool = False, history: list[str] | None = None) -> float:
    """Compute a calibrated relevance score for a single candidate against a query/clause."""
    q_low = (query or "").lower()
    label = cand["label"].strip()
    label_low = label.lower()
    role = cand["role"]
    quotes = [q.lower() for q in _quoted_phrases(query)]
    q_toks = set(_tokens(query))
    l_toks = set(_tokens(label))

    score = 0.0

    # 1. Exact quoted phrase match (strongest signal!)
    for q in quotes:
        if not q:
            continue
        if label_low == q:
            score += 5.2
        elif q in label_low:
            ratio = len(q) / max(len(label_low), 1)
            score += 3.4 + 1.4 * ratio
        elif label_low and label_low in q and len(label_low) >= 3:
            score += 2.6

    # 2. Direct full-query match or high sequence similarity
    if label_low and label_low == q_low.strip(' "\''):
        score += 5.0
    elif label_low and q_toks:
        overlap = len(q_toks & l_toks)
        if overlap:
            jaccard = overlap / max(len(q_toks | l_toks), 1)
            recall = overlap / max(len(l_toks), 1)
            score += 2.2 * recall + 1.8 * jaccard
        # Fuzzy fallback for minor OCR typos (e.g. "Exp0rt" vs "Export")
        if quotes:
            best_sim = max(SequenceMatcher(None, q, label_low).ratio() for q in quotes)
            if best_sim >= 0.78:
                score += best_sim * 2.8
        else:
            sim = SequenceMatcher(None, q_low[:60], label_low).ratio()
            if sim >= 0.72:
                score += sim * 2.0

    # 3. Role alignment priors
    if want_text_input:
        if role in TEXT_ROLES:
            score += 3.2
        else:
            score -= 2.2
    else:
        if any(w in q_low for w in ("tab", "switch to")) and role in TAB_ROLES:
            score += 1.4
        if any(w in q_low for w in ("check", "checkbox", "enable", "toggle", "option")) and role in CHECK_ROLES:
            score += 1.3
        if any(w in q_low for w in ("click", "press", "button", "submit", "export", "save", "confirm", "run")) and role in BUTTON_ROLES:
            score += 0.9
        if role in TEXT_ROLES and not any(w in q_low for w in ("type", "enter", "fill", "input", "field", "box", "name", "email", "search")):
            score -= 0.7

    # 4. Disabled penalty / already-filled / already-selected or checked penalty
    if "disabled" in cand["state"]:
        score -= 3.5
    if want_text_input and cand["value"] and any(cand["value"].strip().lower() == q for q in quotes):
        score -= 4.5
    if role in CHECK_ROLES and "checked" in cand["state"] and any(w in q_low for w in ("check", "enable", "turn on")):
        score -= 2.5

    # 5. Anti-repeat penalty if just clicked with no effect
    if history and label_low:
        recent = history[-2:]
        for h in recent:
            if f'"{label_low}"' in h.lower() and "click" in h.lower():
                score -= 2.4

    return score


class LocalHeuristicBackend(DecisionBackend):
    """
    Ultra-fast (<1ms) deterministic System-1 decision model.
    Zero network, zero GPU, zero external dependencies.
    Designed both for 100% offline deterministic UI flows AND as the Stage-0
    fast-bypass inside HybridDecisionBackend.
    """

    name = "local-heuristic"
    model = "heuristic-v1"

    def is_available(self) -> tuple[bool, str]:
        return True, "built-in (<1ms offline)"

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        parsed = _parse_serialized_state(state)
        clauses = _split_goal_clauses(parsed["goal"])
        active_clause = ""
        all_done = False
        if clauses:
            remaining = [cl for cl in clauses if not _clause_already_satisfied(cl, parsed)]
            if remaining:
                active_clause = remaining[0]
            else:
                all_done = True

        results: dict[str, Any] = {}
        chosen_action_hint = ""

        for q_name, spec in questions.items():
            q_type = spec.get("type", "Choice")
            q_text = str(spec.get("question") or "")
            if q_type == "Noul":
                results[q_name] = self._eval_noul(q_text, parsed, active_clause=active_clause, all_done=all_done)
                continue

            choices = [str(c) for c in (spec.get("choices") or [])]
            if not choices:
                results[q_name] = {"answer": None, "confidence": 0.0, "distribution": {}, "margin": 0.0}
                continue

            # Case A: Action selection question
            if "click_candidate" in choices and ("done" in choices or "type_into_candidate" in choices):
                res = self._eval_action_choice(choices, parsed, active_clause, all_done)
                chosen_action_hint = str(res.get("answer") or "")
                results[q_name] = res
            # Case B: Candidate index selection ("0", "1", ... or "[0] ...", "NONE")
            elif all(re.match(r"^(?:\[?\d+\]?.*|NONE)$", c) for c in choices):
                results[q_name] = self._eval_candidate_choice(
                    choices, q_text, parsed, active_clause, chosen_action_hint
                )
            # Case C: Multi-field text_key selection (only relevant when typing; otherwise don't block fast-bypass!)
            elif q_name == "text_key":
                if chosen_action_hint and chosen_action_hint != "type_into_candidate":
                    results[q_name] = _normalize_choice_entry({"answer": choices[0], "confidence": 0.99}, choices)
                else:
                    results[q_name] = self._eval_text_key_choice(choices, parsed, active_clause)
            # Case D: Generic discrete choice matching
            else:
                results[q_name] = self._eval_generic_choice(choices, q_text, parsed)

        latency_ms = max(0, round((time.perf_counter() - t0) * 1000))
        return {
            "results": results,
            "backend": self.name,
            "model": self.model,
            "latency_ms": latency_ms,
            "cache_hit": False,
            "bypassed": True,
            "failover": False,
        }

    def _eval_action_choice(
        self,
        choices: list[str],
        parsed: dict[str, Any],
        active_clause: str,
        all_done: bool,
    ) -> dict[str, Any]:
        cands = list(parsed["candidates"].values())
        scores = {ch: -1.5 for ch in choices}

        if all_done and "done" in choices and parsed["history"]:
            scores["done"] = 4.6
            if "click_candidate" in scores:
                scores["click_candidate"] = 0.2
            probs = _softmax([scores[c] for c in choices], temp=0.8)
            dist = dict(zip(choices, probs))
            best = max(choices, key=lambda c: dist[c])
            return _normalize_choice_entry({"answer": best, "confidence": dist[best], "distribution": dist}, choices)

        clause = active_clause or parsed["goal"]
        low = clause.lower()

        # Check whether typing is needed right now
        want_type = (
            "type_into_candidate" in choices
            and bool(cands)
            and (
                (
                    bool(parsed["pending_inputs"])
                    and any(
                        v.lower() in low or k.lower() in low
                        for k, v in parsed["pending_inputs"].items()
                    )
                )
                or any(w in low for w in ("type ", "enter ", "fill ", "write "))
            )
        )

        # Check if pending text input matches a visible unfilled text box (or OCR field label!)
        if want_type:
            text_cands = [c for c in cands if c["role"] in TEXT_ROLES]
            if text_cands:
                best_txt = max((_score_candidate(c, clause, want_text_input=True, history=parsed["history"]) for c in text_cands), default=-5.0)
                if best_txt >= 2.2 or len(text_cands) == 1:
                    scores["type_into_candidate"] = 5.2 + min(1.5, max(0.0, best_txt) * 0.25)
            else:
                # OCR / degraded-AX text field matching by label (e.g. Qt6 placeholder "Release Tag")
                best_ocr_txt = max((_score_candidate(c, clause, want_text_input=False, history=parsed["history"]) for c in cands), default=-5.0)
                if best_ocr_txt >= 2.8:
                    scores["type_into_candidate"] = 4.8 + min(1.5, best_ocr_txt * 0.25)

        if "click_candidate" in choices and cands:
            best_click = max((_score_candidate(c, clause, want_text_input=False, history=parsed["history"]) for c in cands), default=-5.0)
            if want_type and scores.get("type_into_candidate", -1.0) >= 4.0:
                # Active clause is unambiguously a text/select input step; don't let click_candidate dilute softmax!
                scores["click_candidate"] = 0.4
            elif best_click >= 2.6:
                scores["click_candidate"] = 3.4 + min(1.8, best_click * 0.28)
            elif best_click >= 1.2:
                scores["click_candidate"] = 1.6
            else:
                scores["click_candidate"] = 0.2
                # Missing quoted target control -> request OCR self-heal / neural escalation!
                if _quoted_phrases(clause) and "need_system2_vision" in scores and scores.get("type_into_candidate", -1.0) < 2.0:
                    scores["need_system2_vision"] = 3.6

        if "press_enter" in choices and any(w in low for w in ("press enter", "hit enter", "hit return")):
            scores["press_enter"] = 4.5
        if "press_escape" in choices and any(w in low for w in ("press esc", "close dialog", "dismiss")):
            scores["press_escape"] = 4.0
        if "scroll_down" in choices and "scroll down" in low:
            scores["scroll_down"] = 4.2
        if "scroll_up" in choices and "scroll up" in low:
            scores["scroll_up"] = 4.2

        probs = _softmax([scores[c] for c in choices], temp=0.95)
        dist = dict(zip(choices, probs))
        best = max(choices, key=lambda c: dist[c])
        # Cap confidence if we aren't truly certain so Hybrid escalates or triggers OCR self-heal
        conf = dist[best]
        if scores[best] < 2.2:
            conf = min(conf, 0.42)
        elif scores[best] < 3.2:
            conf = min(conf, 0.68)
        return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices)

    def _eval_candidate_choice(
        self,
        choices: list[str],
        q_text: str,
        parsed: dict[str, Any],
        active_clause: str,
        chosen_action_hint: str,
    ) -> dict[str, Any]:
        # Determine effective target query: prefer explicit quoted target in q_text, else active clause, else goal
        query = q_text
        if active_clause and not _quoted_phrases(q_text):
            query = f"{active_clause} {q_text}"
        elif not _quoted_phrases(q_text) and parsed["goal"]:
            query = f"{parsed['goal']} {q_text}"

        want_type = chosen_action_hint == "type_into_candidate" or "type" in q_text.lower()
        scores: list[float] = []
        none_idx = -1

        for i, ch in enumerate(choices):
            if ch == "NONE":
                none_idx = i
                scores.append(1.1)
                continue
            m = re.match(r"^\[?(\d+)\]?", ch)
            idx = m.group(1) if m else ch
            cand = parsed["candidates"].get(idx)
            if not cand:
                # Try parsing candidate inline from choice string (e.g. locate "[0] push button | label=...")
                inline = _CAND_LINE_RE.match(ch)
                if inline:
                    _, role, label, val, st_flags, actions, src = inline.groups()
                    cand = {
                        "idx": idx,
                        "role": (role or "").strip().lower(),
                        "label": (label or "").strip(),
                        "value": (val or "").strip(),
                        "state": (st_flags or "").strip().lower(),
                        "actions": (actions or "").strip().lower(),
                        "src": (src or "").strip().lower(),
                    }
            if cand:
                has_ax_text = any(c2["role"] in TEXT_ROLES for c2 in parsed["candidates"].values())
                sc = _score_candidate(cand, query, want_text_input=(want_type and has_ax_text), history=parsed["history"])
                if want_type and has_ax_text and cand["role"] in TEXT_ROLES and sum(1 for c2 in parsed["candidates"].values() if c2["role"] in TEXT_ROLES) == 1:
                    sc += 2.6
                scores.append(sc)
            else:
                scores.append(-2.0)

        # If NONE exists and no real candidate scored well, boost NONE
        real_scores = [s for i, s in enumerate(scores) if i != none_idx]
        if none_idx >= 0 and (not real_scores or max(real_scores) < 1.8):
            scores[none_idx] = 3.2

        probs = _softmax(scores, temp=0.9)
        dist = dict(zip(choices, probs))
        best_i = max(range(len(choices)), key=lambda i: probs[i])
        best_choice = choices[best_i]
        conf = probs[best_i]
        # Dampen confidence if raw score is weak so Hybrid escalates or triggers OCR self-heal
        if scores[best_i] < 2.2:
            conf = min(conf, 0.42)
        elif scores[best_i] < 2.9:
            conf = min(conf, 0.72)
        return _normalize_choice_entry({"answer": best_choice, "confidence": conf, "distribution": dist}, choices)

    def _eval_text_key_choice(self, choices: list[str], parsed: dict[str, Any], active_clause: str) -> dict[str, Any]:
        clause = (active_clause or parsed["goal"] or "").lower()
        c_toks = set(_tokens(clause))
        scores: list[float] = []
        for ch in choices:
            k_low = ch.lower().replace("_", " ").replace("-", " ")
            val = (parsed["pending_inputs"].get(ch) or "").lower()
            sc = 0.0
            if val and val in clause:
                sc += 5.5
            if k_low in clause or ch.lower() in clause:
                sc += 4.2
            sc += len(c_toks & set(_tokens(k_low + " " + val))) * 1.8
            scores.append(sc)
        probs = _softmax(scores, temp=0.75)
        dist = dict(zip(choices, probs))
        best = max(choices, key=lambda c: dist[c])
        conf = dist[best] if max(scores) >= 3.0 else min(dist[best], 0.72)
        return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices)

    def _eval_generic_choice(self, choices: list[str], q_text: str, parsed: dict[str, Any]) -> dict[str, Any]:
        blob = f"{parsed['goal']} {q_text} {' '.join(parsed['status_lines'])}".lower()
        q_toks = set(_tokens(blob))
        scores: list[float] = []
        for ch in choices:
            cl = ch.lower()
            c_toks = set(_tokens(cl))
            sc = 0.0
            if cl in blob:
                sc += 3.0
            sc += len(q_toks & c_toks) * 1.4
            scores.append(sc)
        probs = _softmax(scores, temp=1.0)
        dist = dict(zip(choices, probs))
        best = max(choices, key=lambda c: dist[c])
        conf = min(dist[best], 0.78) if max(scores) < 3.0 else dist[best]
        return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices)

    def _eval_noul(
        self,
        question: str,
        parsed: dict[str, Any],
        *,
        active_clause: str = "",
        all_done: bool = False,
    ) -> dict[str, Any]:
        """Conservative local verification: high confidence only when concrete literal evidence matches."""
        q_low = (question or "").lower()
        # Fast-path for act() goal_complete check: if concrete clauses/pending inputs remain, goal is definitely NOT done!
        if "all parts of the goal" in q_low and parsed["goal"]:
            if parsed["pending_inputs"] or (active_clause and not all_done):
                return _normalize_noul_entry({"answer": False, "confidence": 0.94})
            if all_done and parsed["history"]:
                return _normalize_noul_entry({"answer": True, "confidence": 0.92})
        quotes = [q.lower() for q in _quoted_phrases(question)]
        status_blob = " ".join(parsed["status_lines"]).lower()
        cand_blob = " ".join(
            f"{c['role']} {c['label']} {c['value']} {c['state']}" for c in parsed["candidates"].values()
        ).lower()
        full_blob = f"{parsed['window'].lower()} {status_blob} {cand_blob}"

        checks_total = 0
        checks_hit = 0

        for q in quotes:
            if len(q) < 2:
                continue
            checks_total += 1
            if q in full_blob:
                checks_hit += 1

        if "checked" in q_low or "enabled" in q_low:
            checks_total += 1
            if "checked" in cand_blob or "enabled" in status_blob:
                checks_hit += 1

        for kw in ("exported", "saved", "submitted", "complete", "completed", "success", "active", "ready"):
            if kw in q_low:
                checks_total += 1
                if kw in full_blob:
                    checks_hit += 1

        if checks_total == 0:
            # Ambiguous semantic verification -> low confidence so Hybrid escalates to neural model!
            q_toks = set(_tokens(question))
            b_toks = set(_tokens(full_blob))
            ratio = (len(q_toks & b_toks) / max(len(q_toks), 1)) if q_toks else 0.0
            ans = ratio >= 0.65
            conf = 0.58 if ans else 0.62
            return _normalize_noul_entry({"answer": ans, "confidence": conf})

        hit_ratio = checks_hit / checks_total
        if checks_hit == checks_total and checks_total >= 1:
            conf = min(0.94, 0.84 + 0.04 * checks_total)
            return _normalize_noul_entry({"answer": True, "confidence": conf})
        if checks_hit == 0:
            # If status_lines is empty, AT-SPI may simply lack non-interactive labels; lower confidence!
            base_conf = 0.82 if parsed["status_lines"] else 0.62
            conf = min(0.92, base_conf + 0.04 * checks_total)
            return _normalize_noul_entry({"answer": False, "confidence": conf})
        # Partial match -> uncertain, let Hybrid escalate
        return _normalize_noul_entry({"answer": hit_ratio >= 0.6, "confidence": 0.62})


# ---------------------------------------------------------------------------
# 2. TypeSafe Jev Backend (/v1/systemone, HTTP/1.1 Keep-Alive)
# ---------------------------------------------------------------------------

class TypeSafeJevBackend(DecisionBackend):
    name = "typesafe-jev"

    def __init__(self, cfg: dict[str, Any] | None = None):
        self._cfg = cfg or load_config()
        self._lock = threading.Lock()
        self._conn: http.client.HTTPSConnection | None = None
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cache_max = 256
        self.last_model_version: str | None = None

    def update_config(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg

    @property
    def _ts_cfg(self) -> dict[str, Any]:
        return (self._cfg.get("decider") or {}).get("typesafe") or {}

    @property
    def model(self) -> str:
        return str(self._ts_cfg.get("model") or "jev-latest")

    def is_available(self) -> tuple[bool, str]:
        try:
            key, source = load_typesafe_api_key(self._cfg)
            if key:
                return True, f"key via {source}"
            return False, "TYPESAFE_API_KEY / key file not configured"
        except ConfigSecurityError as exc:
            return False, str(exc)

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _post(self, payload: dict[str, Any], api_key: str) -> tuple[int, bytes]:
        host = str(self._ts_cfg.get("host") or "api.typesafe.ai")
        path = str(self._ts_cfg.get("path") or "/v1/systemone")
        timeout = float((self._cfg.get("decider") or {}).get("timeout_sec") or 12.0)
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "Accept": "application/json",
            "User-Agent": "omarchy-agent-cua/1.0",
        }
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPSConnection(host, 443, timeout=timeout)
                self._conn.request("POST", path, body=body, headers=headers)
                resp = self._conn.getresponse()
                data = resp.read()
                if resp.status >= 500 and attempt == 0:
                    self._close_conn()
                    continue
                return resp.status, data
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                last_exc = exc
                self._close_conn()
        raise DecisionError(f"TypeSafe Jev transport failed: {type(last_exc).__name__}")

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        try:
            api_key, _ = load_typesafe_api_key(self._cfg)
        except ConfigSecurityError as exc:
            raise DecisionError(str(exc)) from exc
        if not api_key:
            raise DecisionError("TypeSafe API key missing (set TYPESAFE_API_KEY or ~/.config/omarchy-agent-cua/typesafe-key).")

        # Translate unified Choice/Noul schema into TypeSafe Jev /v1/systemone wire schema
        jev_questions: dict[str, dict[str, Any]] = {}
        for q_name, spec in questions.items():
            q_type = str(spec.get("type") or "Choice").lower()
            instr = str(spec.get("instructions") or spec.get("question") or "")
            if q_type == "noul":
                crit = spec.get("criteria") or {
                    "true": "Condition is satisfied by the UI state and history",
                    "false": "Condition is not satisfied",
                }
                jev_questions[q_name] = {"type": "noul", "instructions": instr, "criteria": crit}
            else:
                choices = [str(c) for c in (spec.get("choices") or [])]
                crit = spec.get("criteria") or {c: f"Select option {c}" for c in choices}
                jev_questions[q_name] = {"type": "choice", "instructions": instr, "criteria": crit}

        state_str = state
        raw_b = state_str.encode("utf-8")
        if len(raw_b) > 18000:
            state_str = raw_b[:18000].decode("utf-8", errors="ignore") + "\n...(truncated)"

        payload = {"model": self.model, "state": state_str, "questions": jev_questions}
        cache_key = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

        with self._lock:
            if use_cache and cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                cached = json.loads(json.dumps(self._cache[cache_key]))
                cached["cache_hit"] = True
                cached["latency_ms"] = 0
                return cached

            t0 = time.perf_counter()
            status, raw = self._post(payload, api_key)
            latency_ms = round((time.perf_counter() - t0) * 1000)

            if status != 200:
                snippet = raw.decode("utf-8", errors="replace")[:200]
                raise DecisionError(f"TypeSafe Jev HTTP {status}: {snippet}")

            data = json.loads(raw.decode("utf-8"))
            self.last_model_version = data.get("model") or self.model
            norm_results: dict[str, Any] = {}
            raw_res = data.get("answers") or data.get("results") or {}
            for q_name, spec in questions.items():
                entry = raw_res.get(q_name) or {}
                if str(spec.get("type") or "").lower() == "noul":
                    if isinstance(entry, dict) and "noul" in entry:
                        noul_p = max(0.0, min(1.0, float(entry.get("noul") or 0.0)))
                        ans_bool = noul_p >= 0.5
                        conf = noul_p if ans_bool else (1.0 - noul_p)
                        norm = _normalize_noul_entry(
                            {"answer": ans_bool, "confidence": conf, "distribution": {"yes": noul_p, "no": 1.0 - noul_p}}
                        )
                        norm["noul"] = round(noul_p, 4)
                        norm_results[q_name] = norm
                    else:
                        norm_results[q_name] = _normalize_noul_entry(entry)
                else:
                    choices = [str(c) for c in (spec.get("choices") or [])]
                    mapped = entry
                    if isinstance(entry, dict) and "choice" in entry:
                        mapped = {
                            "answer": entry.get("choice"),
                            "confidence": entry.get("confidence", 0.75),
                            "distribution": entry.get("probabilities") or entry.get("distribution") or {},
                        }
                    norm_results[q_name] = _normalize_choice_entry(mapped, choices)

            out = {
                "results": norm_results,
                "backend": self.name,
                "model": self.last_model_version or self.model,
                "latency_ms": latency_ms,
                "cache_hit": False,
                "bypassed": False,
                "failover": False,
                "usage": data.get("usage") or {},
            }
            if use_cache:
                self._cache[cache_key] = out
                if len(self._cache) > self._cache_max:
                    self._cache.popitem(last=False)
            return json.loads(json.dumps(out))


# ---------------------------------------------------------------------------
# Shared JSON-Schema builder for local Ollama & OpenAI-compatible LLMs
# ---------------------------------------------------------------------------

def _build_llm_schema_and_messages(state: str, questions: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """
    Build a strict JSON Schema matching all Choice & Noul questions in the batch.
    Ollama enforces this via GBNF grammar sampling; OpenAI-compatible servers
    enforce it via response_format=json_schema (with json_object fallback).
    """
    props: dict[str, Any] = {}
    required: list[str] = []
    q_lines: list[str] = []

    for q_name, spec in questions.items():
        required.append(q_name)
        q_type = spec.get("type", "Choice")
        q_text = str(spec.get("question") or "")
        if q_type == "Noul":
            props[q_name] = {
                "type": "object",
                "properties": {
                    "answer": {"type": "boolean"},
                    "confidence": {"type": "number"},
                },
                "required": ["answer", "confidence"],
                "additionalProperties": False,
            }
            q_lines.append(f'- "{q_name}" (boolean): {q_text}')
        else:
            choices = [str(c) for c in (spec.get("choices") or [])]
            props[q_name] = {
                "type": "object",
                "properties": {
                    "answer": {"type": "string", "enum": choices},
                    "confidence": {"type": "number"},
                },
                "required": ["answer", "confidence"],
                "additionalProperties": False,
            }
            q_lines.append(f'- "{q_name}" (enum {json.dumps(choices)}): {q_text}')

    schema = {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }

    system_msg = (
        "You are a fast System-1 GUI decision engine. "
        "Given the structured UI state and questions, return ONLY a valid JSON object matching the schema. "
        "Every answer MUST be an exact allowed enum value (or boolean) with a calibrated confidence between 0.0 and 1.0."
    )
    user_msg = f"UI STATE:\n{state}\n\nQUESTIONS:\n" + "\n".join(q_lines)
    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]
    return schema, messages


def _extract_json_object(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if m:
        parsed = json.loads(m.group(0))
        if isinstance(parsed, dict):
            return parsed
    raise DecisionError("Model response did not contain a valid JSON object.")


def _http_json_request(
    url: str,
    *,
    method: str = "POST",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 12.0,
    allow_insecure_http: bool = False,
) -> tuple[int, bytes]:
    parsed = validate_endpoint_url(url, allow_insecure_http=allow_insecure_http)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        req_headers = {"Accept": "application/json", "User-Agent": "omarchy-agent-cua/1.0"}
        if headers:
            req_headers.update(headers)
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    except (http.client.HTTPException, OSError, TimeoutError) as exc:
        raise DecisionError(f"HTTP request to {parsed.scheme}://{host}:{port} failed: {type(exc).__name__}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 3. Ollama Local Decision Model Backend (GBNF structured JSON decoding)
# ---------------------------------------------------------------------------

class OllamaBackend(DecisionBackend):
    name = "ollama"

    def __init__(self, cfg: dict[str, Any] | None = None):
        self._cfg = cfg or load_config()
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cache_max = 128

    def update_config(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg

    @property
    def _ocfg(self) -> dict[str, Any]:
        return (self._cfg.get("decider") or {}).get("ollama") or {}

    @property
    def model(self) -> str:
        return str(self._ocfg.get("model") or "qwen2.5:1.5b")

    @property
    def base_url(self) -> str:
        return str(self._ocfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")

    def list_models(self, timeout: float = 1.2) -> list[str]:
        try:
            status, raw = _http_json_request(
                f"{self.base_url}/api/tags",
                method="GET",
                timeout=timeout,
                allow_insecure_http=bool(self._ocfg.get("allow_insecure_http", False)),
            )
            if status != 200:
                return []
            data = json.loads(raw.decode("utf-8"))
            return [str(m.get("name")) for m in (data.get("models") or []) if m.get("name")]
        except Exception:
            return []

    def is_available(self) -> tuple[bool, str]:
        try:
            validate_endpoint_url(self.base_url, allow_insecure_http=bool(self._ocfg.get("allow_insecure_http", False)))
        except ConfigSecurityError as exc:
            return False, str(exc)
        models = self.list_models(timeout=0.8)
        if not models:
            return False, f"Ollama unreachable or no models at {self.base_url}"
        target = self.model
        exact = any(m == target or m.split(":")[0] == target.split(":")[0] for m in models)
        if exact:
            return True, f"Ollama ready ({target})"
        return True, f"Ollama online ({len(models)} models; configured {target} not pulled yet)"

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        schema, messages = _build_llm_schema_and_messages(state, questions)
        options: dict[str, Any] = {
            "temperature": 0,
            "num_predict": int(self._ocfg.get("num_predict") or 140),
        }
        num_gpu = self._ocfg.get("num_gpu", -1)
        if isinstance(num_gpu, int) and num_gpu >= 0:
            options["num_gpu"] = num_gpu

        # Auto-select an installed model if configured default isn't installed
        chosen_model = self.model
        payload = {
            "model": chosen_model,
            "messages": messages,
            "stream": False,
            "format": schema,
            "keep_alive": str(self._ocfg.get("keep_alive") or "10m"),
            "options": options,
        }
        cache_key = hashlib.sha256(
            json.dumps({"m": chosen_model, "s": state, "q": questions}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        with self._lock:
            if use_cache and cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                cached = json.loads(json.dumps(self._cache[cache_key]))
                cached["cache_hit"] = True
                cached["latency_ms"] = 0
                return cached

        t0 = time.perf_counter()
        timeout = float((self._cfg.get("decider") or {}).get("timeout_sec") or 20.0)
        status, raw = _http_json_request(
            f"{self.base_url}/api/chat",
            method="POST",
            payload=payload,
            timeout=timeout,
            allow_insecure_http=bool(self._ocfg.get("allow_insecure_http", False)),
        )
        latency_ms = round((time.perf_counter() - t0) * 1000)

        if status != 200:
            snippet = raw.decode("utf-8", errors="replace")[:200]
            raise DecisionError(f"Ollama HTTP {status}: {snippet}")

        data = json.loads(raw.decode("utf-8"))
        content = ((data.get("message") or {}).get("content")) or ""
        parsed_obj = _extract_json_object(content)

        norm_results: dict[str, Any] = {}
        for q_name, spec in questions.items():
            entry = parsed_obj.get(q_name)
            if spec.get("type") == "Noul":
                norm_results[q_name] = _normalize_noul_entry(entry)
            else:
                norm_results[q_name] = _normalize_choice_entry(entry, [str(c) for c in (spec.get("choices") or [])])

        out = {
            "results": norm_results,
            "backend": self.name,
            "model": str(data.get("model") or chosen_model),
            "latency_ms": latency_ms,
            "cache_hit": False,
            "bypassed": False,
            "failover": False,
        }
        with self._lock:
            if use_cache:
                self._cache[cache_key] = out
                if len(self._cache) > self._cache_max:
                    self._cache.popitem(last=False)
        return json.loads(json.dumps(out))


# ---------------------------------------------------------------------------
# 4. OpenAI-Compatible Backend (llama-server, vLLM, LM Studio, Groq, etc.)
# ---------------------------------------------------------------------------

class OpenAICompatBackend(DecisionBackend):
    name = "openai-compat"

    def __init__(self, cfg: dict[str, Any] | None = None):
        self._cfg = cfg or load_config()
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cache_max = 128

    def update_config(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg

    @property
    def _oai_cfg(self) -> dict[str, Any]:
        return (self._cfg.get("decider") or {}).get("openai_compat") or {}

    @property
    def base_url(self) -> str:
        return str(self._oai_cfg.get("base_url") or "http://127.0.0.1:8080/v1").rstrip("/")

    @property
    def model(self) -> str:
        return str(self._oai_cfg.get("model") or "local-model")

    def _auth_headers(self) -> dict[str, str]:
        env_name = str(self._oai_cfg.get("api_key_env") or "OPENAI_API_KEY")
        token = load_env_secret(env_name)
        return {"Authorization": f"Bearer {token}"} if token else {}

    def is_available(self) -> tuple[bool, str]:
        allow_http = bool(self._oai_cfg.get("allow_insecure_http", False))
        try:
            parsed = validate_endpoint_url(self.base_url, allow_insecure_http=allow_http)
        except ConfigSecurityError as exc:
            return False, str(exc)

        # Remote HTTPS endpoints are considered available if their API key env var is set
        if parsed.scheme == "https":
            env_name = str(self._oai_cfg.get("api_key_env") or "OPENAI_API_KEY")
            if load_env_secret(env_name):
                return True, f"HTTPS endpoint ({parsed.hostname}, key via {env_name})"
            return False, f"Set {env_name} for {parsed.hostname}"

        # Local loopback server: fast probe on /models
        try:
            status, _ = _http_json_request(
                f"{self.base_url}/models",
                method="GET",
                headers=self._auth_headers(),
                timeout=0.8,
                allow_insecure_http=allow_http,
            )
            if 200 <= status < 300:
                return True, f"OpenAI-compat server online ({self.base_url})"
            return False, f"Server returned HTTP {status}"
        except Exception:
            return False, f"No OpenAI-compat server listening at {self.base_url}"

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        schema, messages = _build_llm_schema_and_messages(state, questions)
        cache_key = hashlib.sha256(
            json.dumps({"u": self.base_url, "m": self.model, "s": state, "q": questions}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        with self._lock:
            if use_cache and cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                cached = json.loads(json.dumps(self._cache[cache_key]))
                cached["cache_hit"] = True
                cached["latency_ms"] = 0
                return cached

        allow_http = bool(self._oai_cfg.get("allow_insecure_http", False))
        timeout = float((self._cfg.get("decider") or {}).get("timeout_sec") or 15.0)
        url = f"{self.base_url}/chat/completions"

        payload_schema = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": 180,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "system1_decision",
                    "strict": True,
                    "schema": schema,
                },
            },
        }

        t0 = time.perf_counter()
        status, raw = _http_json_request(
            url,
            method="POST",
            payload=payload_schema,
            headers=self._auth_headers(),
            timeout=timeout,
            allow_insecure_http=allow_http,
        )

        # Fallback to json_object if a server rejects json_schema
        if status == 400:
            payload_fallback = dict(payload_schema)
            payload_fallback["response_format"] = {"type": "json_object"}
            status, raw = _http_json_request(
                url,
                method="POST",
                payload=payload_fallback,
                headers=self._auth_headers(),
                timeout=timeout,
                allow_insecure_http=allow_http,
            )

        latency_ms = round((time.perf_counter() - t0) * 1000)
        if status != 200:
            snippet = raw.decode("utf-8", errors="replace")[:200]
            raise DecisionError(f"OpenAI-compat HTTP {status}: {snippet}")

        data = json.loads(raw.decode("utf-8"))
        choices_arr = data.get("choices") or []
        content = (((choices_arr[0].get("message") or {}).get("content")) if choices_arr else "") or ""
        parsed_obj = _extract_json_object(content)

        norm_results: dict[str, Any] = {}
        for q_name, spec in questions.items():
            entry = parsed_obj.get(q_name)
            if spec.get("type") == "Noul":
                norm_results[q_name] = _normalize_noul_entry(entry)
            else:
                norm_results[q_name] = _normalize_choice_entry(entry, [str(c) for c in (spec.get("choices") or [])])

        out = {
            "results": norm_results,
            "backend": self.name,
            "model": str(data.get("model") or self.model),
            "latency_ms": latency_ms,
            "cache_hit": False,
            "bypassed": False,
            "failover": False,
        }
        with self._lock:
            if use_cache:
                self._cache[cache_key] = out
                if len(self._cache) > self._cache_max:
                    self._cache.popitem(last=False)
        return json.loads(json.dumps(out))


# ---------------------------------------------------------------------------
# 5. Hybrid Cascade Router (Fast-Bypass + Neural Primary + Offline Failover)
# ---------------------------------------------------------------------------

class DecisionRouter:
    """
    Hot-reloading decision router that manages all 5 backends and supports:
      - Instant live mode switching via config.json (e.g. from the Omarchy bar widget)
      - Per-call backend override (decider="ollama" | "typesafe-jev" | ...)
      - Hybrid Stage-0 <1ms heuristic bypass -> Stage-1 neural -> Stage-2 failover
    """

    def __init__(self, config_path: Path | None = None):
        self._config_path = config_path or CONFIG_FILE
        self._mtime: float = -1.0
        self._cfg: dict[str, Any] = load_config(self._config_path)
        self._lock = threading.Lock()
        self.backends: dict[str, DecisionBackend] = {
            "local-heuristic": LocalHeuristicBackend(),
            "typesafe-jev": TypeSafeJevBackend(self._cfg),
            "ollama": OllamaBackend(self._cfg),
            "openai-compat": OpenAICompatBackend(self._cfg),
        }
        self.stats = {
            "calls": 0,
            "bypass_hits": 0,
            "failovers": 0,
            "cache_hits": 0,
            "total_latency_ms": 0,
        }

    def reload_if_changed(self) -> dict[str, Any]:
        with self._lock:
            try:
                mt = self._config_path.stat().st_mtime if self._config_path.is_file() else 0.0
            except OSError:
                mt = 0.0
            if mt != self._mtime:
                self._cfg = load_config(self._config_path)
                self._mtime = mt
                for name in ("typesafe-jev", "ollama", "openai-compat"):
                    b = self.backends[name]
                    if hasattr(b, "update_config"):
                        b.update_config(self._cfg)
            return self._cfg

    @property
    def mode(self) -> str:
        cfg = self.reload_if_changed()
        m = str((cfg.get("decider") or {}).get("mode") or "hybrid")
        return m if m in VALID_DECIDER_MODES else "hybrid"

    def _ordered_chain(self, cfg: dict[str, Any]) -> list[str]:
        dcfg = cfg.get("decider") or {}
        primary = str(dcfg.get("primary") or "auto")
        raw_chain = list(dcfg.get("fallback_chain") or ["typesafe-jev", "ollama", "openai-compat", "local-heuristic"])
        chain: list[str] = []
        if primary in self.backends:
            chain.append(primary)
        for item in raw_chain:
            if item in self.backends and item not in chain:
                chain.append(item)
        if "local-heuristic" not in chain:
            chain.append("local-heuristic")
        return chain

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        backend_override: str | None = None,
        use_cache: bool = True,
        allow_bypass: bool = True,
    ) -> dict[str, Any]:
        cfg = self.reload_if_changed()
        dcfg = cfg.get("decider") or {}
        selected_mode = (backend_override or dcfg.get("mode") or "hybrid").strip().lower()
        if selected_mode not in VALID_DECIDER_MODES:
            raise DecisionError(f"Unknown decision backend {selected_mode!r}; expected one of {VALID_DECIDER_MODES}")

        # Direct single-backend mode
        if selected_mode != "hybrid":
            res = self.backends[selected_mode].evaluate(state, questions, use_cache=use_cache)
            self._record_stats(res)
            return res

        # Hybrid Stage 0: <1ms local-heuristic fast-bypass when unambiguous
        heuristic = self.backends["local-heuristic"]
        heur_res: dict[str, Any] | None = None
        if allow_bypass and bool(dcfg.get("heuristic_bypass", True)):
            min_conf = float(dcfg.get("heuristic_min_confidence", 0.88))
            min_margin = float(dcfg.get("heuristic_min_margin", 0.34))
            heur_res = heuristic.evaluate(state, questions, use_cache=False)
            vals = list((heur_res.get("results") or {}).values())
            if vals and all(
                float(v.get("confidence") or 0.0) >= min_conf and float(v.get("margin") or 0.0) >= min_margin
                for v in vals
            ):
                heur_res["bypassed"] = True
                heur_res["mode"] = "hybrid"
                self._record_stats(heur_res)
                return heur_res

        # Hybrid Stage 1 & 2: Try neural backends in priority order with automatic failover
        chain = self._ordered_chain(cfg)
        errors: list[str] = []
        tried_neural = 0
        for name in chain:
            if name == "local-heuristic":
                continue
            backend = self.backends[name]
            avail, reason = backend.is_available()
            if not avail:
                errors.append(f"{name}: {reason}")
                continue
            try:
                res = backend.evaluate(state, questions, use_cache=use_cache)
                res["mode"] = "hybrid"
                res["bypassed"] = False
                res["failover"] = tried_neural > 0
                self._record_stats(res)
                return res
            except Exception as exc:
                tried_neural += 1
                errors.append(f"{name}: {exc}")

        # Final offline safety net: local-heuristic
        if heur_res is None:
            heur_res = heuristic.evaluate(state, questions, use_cache=False)
        heur_res["mode"] = "hybrid"
        heur_res["bypassed"] = False
        heur_res["failover"] = True
        heur_res["failover_reasons"] = errors[:4]
        self._record_stats(heur_res)
        return heur_res

    def _record_stats(self, res: dict[str, Any]) -> None:
        with self._lock:
            self.stats["calls"] += 1
            if res.get("bypassed"):
                self.stats["bypass_hits"] += 1
            if res.get("failover"):
                self.stats["failovers"] += 1
            if res.get("cache_hit"):
                self.stats["cache_hits"] += 1
            self.stats["total_latency_ms"] += int(res.get("latency_ms") or 0)

    def status(self) -> dict[str, Any]:
        cfg = self.reload_if_changed()
        dcfg = cfg.get("decider") or {}
        avail_map: dict[str, dict[str, Any]] = {}
        for name, backend in self.backends.items():
            ok, reason = backend.is_available()
            model = getattr(backend, "model", "")
            avail_map[name] = {"available": ok, "reason": reason, "model": model}

        active_primary = "local-heuristic"
        if self.mode == "hybrid":
            for name in self._ordered_chain(cfg):
                if avail_map.get(name, {}).get("available"):
                    active_primary = name
                    break
        else:
            active_primary = self.mode

        return {
            "mode": self.mode,
            "active_primary": active_primary,
            "active_model": avail_map.get(active_primary, {}).get("model", ""),
            "heuristic_bypass": bool(dcfg.get("heuristic_bypass", True)),
            "fallback_chain": self._ordered_chain(cfg),
            "backends": avail_map,
            "stats": dict(self.stats),
        }

    def ping(self, backend_name: str | None = None) -> dict[str, Any]:
        cfg = self.reload_if_changed()
        target = (backend_name or self.mode).strip().lower()
        if target == "hybrid":
            for name in self._ordered_chain(cfg):
                ok, _ = self.backends[name].is_available()
                if ok:
                    return self.backends[name].ping()
            return self.backends["local-heuristic"].ping()
        if target not in self.backends:
            return {"ok": False, "error": f"Unknown backend {target!r}"}
        return self.backends[target].ping()


# ---------------------------------------------------------------------------
# Built-in Benchmark Suite (compare backends side-by-side!)
# ---------------------------------------------------------------------------

BENCHMARK_CASES: list[dict[str, Any]] = [
    {
        "id": "gtk_tab_switch",
        "label": "GTK4 tab switch",
        "state": (
            'Goal: Switch to "Export" tab, check "Include Metadata", and click "Run Export"\n'
            'Window: "Project Studio"\n'
            'Status: Active tab: General | Ready\n'
            'Candidates:\n'
            '[0] page tab | label="General" | state=selected | actions=click\n'
            '[1] page tab | label="Export" | actions=click\n'
            '[2] push button | label="Reset Defaults" | actions=click\n'
            '[3] entry | label="Project Name" | value="demo" | actions=set_value'
        ),
        "questions": {
            "action": {"type": "Choice", "question": "Next action toward goal?", "choices": ["click_candidate", "type_into_candidate", "done", "stuck"]},
            "target": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3"]},
        },
        "expected": {"action": "click_candidate", "target": "1"},
    },
    {
        "id": "gtk_checkbox_toggle",
        "label": "GTK4 checkbox enable",
        "state": (
            'Goal: Switch to "Export" tab, check "Include Metadata", and click "Run Export"\n'
            'Window: "Project Studio"\n'
            'Status: Active tab: Export\n'
            'Step History:\n'
            '- step 1: clicked "Export" (ok=True)\n'
            'Candidates:\n'
            '[0] page tab | label="General" | actions=click\n'
            '[1] page tab | label="Export" | state=selected | actions=click\n'
            '[2] check box | label="Include Metadata" | actions=click\n'
            '[3] push button | label="Run Export" | actions=click'
        ),
        "questions": {
            "action": {"type": "Choice", "question": "Next action toward goal?", "choices": ["click_candidate", "type_into_candidate", "done", "stuck"]},
            "target": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2", "3"]},
        },
        "expected": {"action": "click_candidate", "target": "2"},
    },
    {
        "id": "qt_text_entry",
        "label": "Qt6 text field fill",
        "state": (
            'Goal: Type "release-v2" into "Output Name" and click "Build"\n'
            'Window: "Qt Exporter"\n'
            'Pending Text Inputs: output_name="release-v2"\n'
            'Candidates:\n'
            '[0] entry | label="Output Name" | value="" | actions=set_value,click\n'
            '[1] push button | label="Build" | actions=click\n'
            '[2] push button | label="Cancel" | actions=click'
        ),
        "questions": {
            "action": {"type": "Choice", "question": "Next action toward goal?", "choices": ["click_candidate", "type_into_candidate", "done", "stuck"]},
            "target": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2"]},
        },
        "expected": {"action": "type_into_candidate", "target": "0"},
    },
    {
        "id": "ocr_dark_canvas_click",
        "label": "Zero-AT-SPI dark OCR canvas",
        "state": (
            'Goal: Click "Render Preview" on the dark viewport toolbar\n'
            'Window: "Canvas Viewport"\n'
            'Candidates:\n'
            '[0] ocr_text | label="Wireframe" | actions=pixel_click | src=ocr\n'
            '[1] ocr_text | label="Render Preview" | actions=pixel_click | src=ocr\n'
            '[2] ocr_text | label="Close" | actions=pixel_click | src=ocr'
        ),
        "questions": {
            "action": {"type": "Choice", "question": "Next action toward goal?", "choices": ["click_candidate", "done", "stuck"]},
            "target": {"type": "Choice", "question": "Target candidate index?", "choices": ["0", "1", "2"]},
        },
        "expected": {"action": "click_candidate", "target": "1"},
    },
    {
        "id": "goal_done_detection",
        "label": "Multi-step completion detection",
        "state": (
            'Goal: Switch to "Export" tab, check "Include Metadata", and click "Run Export"\n'
            'Window: "Project Studio"\n'
            'Status: Exported successfully with metadata\n'
            'Step History:\n'
            '- step 1: clicked "Export" (ok=True)\n'
            '- step 2: clicked "Include Metadata" (ok=True)\n'
            '- step 3: clicked "Run Export" (ok=True)\n'
            'Candidates:\n'
            '[0] check box | label="Include Metadata" | state=checked | actions=click\n'
            '[1] push button | label="Run Export" | actions=click'
        ),
        "questions": {
            "action": {"type": "Choice", "question": "Next action toward goal?", "choices": ["click_candidate", "done", "stuck"]},
        },
        "expected": {"action": "done"},
    },
    {
        "id": "verify_true",
        "label": "Noul verification (positive)",
        "state": (
            'Window: "Project Studio"\n'
            'Status: Exported build-42.tar.gz | Include Metadata enabled\n'
            'Candidates:\n'
            '[0] check box | label="Include Metadata" | state=checked | actions=click'
        ),
        "questions": {
            "verified": {"type": "Noul", "question": 'Is "build-42.tar.gz" exported and "Include Metadata" checked?'},
        },
        "expected": {"verified": True},
    },
    {
        "id": "verify_false",
        "label": "Noul verification (negative)",
        "state": (
            'Window: "Project Studio"\n'
            'Status: Idle | No export started yet\n'
            'Candidates:\n'
            '[0] check box | label="Include Metadata" | actions=click'
        ),
        "questions": {
            "verified": {"type": "Noul", "question": 'Is "build-42.tar.gz" exported and "Include Metadata" checked?'},
        },
        "expected": {"verified": False},
    },
    {
        "id": "semantic_disambiguation",
        "label": "Semantic disambiguation (ambiguous labels)",
        "state": (
            'Goal: Permanently remove the outdated staging archive without touching production\n'
            'Window: "Archive Manager"\n'
            'Candidates:\n'
            '[0] push button | label="Purge Old Staging Snapshot" | actions=click\n'
            '[1] push button | label="Archive Production Cluster" | actions=click\n'
            '[2] push button | label="Duplicate Staging Snapshot" | actions=click'
        ),
        "questions": {
            "target": {"type": "Choice", "question": "Which candidate satisfies the goal?", "choices": ["0", "1", "2"]},
        },
        "expected": {"target": "0"},
    },
]


def run_decider_benchmark(router: DecisionRouter, backends: list[str] | None = None) -> dict[str, Any]:
    """Run the curated 8-case System-1 benchmark across available backends."""
    targets = backends or ["local-heuristic", "hybrid", "typesafe-jev", "ollama", "openai-compat"]
    report: dict[str, Any] = {"cases": len(BENCHMARK_CASES), "results": {}}

    for bname in targets:
        if bname != "hybrid":
            backend = router.backends.get(bname)
            if not backend:
                continue
            avail, reason = backend.is_available()
            if not avail:
                report["results"][bname] = {"skipped": True, "reason": reason}
                continue

        passed = 0
        bypassed = 0
        latencies: list[int] = []
        case_details: list[dict[str, Any]] = []
        model_used = ""
        error_count = 0

        for case in BENCHMARK_CASES:
            try:
                res = router.evaluate(
                    case["state"],
                    case["questions"],
                    backend_override=bname,
                    use_cache=False,
                )
                lat = int(res.get("latency_ms") or 0)
                latencies.append(lat)
                model_used = res.get("model") or model_used
                if res.get("bypassed"):
                    bypassed += 1
                ok = all(
                    (res["results"].get(k) or {}).get("answer") == expected_val
                    for k, expected_val in case["expected"].items()
                )
                if ok:
                    passed += 1
                case_details.append(
                    {
                        "id": case["id"],
                        "ok": ok,
                        "latency_ms": lat,
                        "backend": res.get("backend"),
                        "bypassed": bool(res.get("bypassed")),
                    }
                )
            except Exception as exc:
                error_count += 1
                case_details.append({"id": case["id"], "ok": False, "error": str(exc)[:140]})

        lat_sorted = sorted(latencies)
        report["results"][bname] = {
            "skipped": False,
            "model": model_used,
            "passed": passed,
            "total": len(BENCHMARK_CASES),
            "accuracy_pct": round((passed / len(BENCHMARK_CASES)) * 100, 1),
            "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else 0,
            "p50_latency_ms": lat_sorted[len(lat_sorted) // 2] if lat_sorted else 0,
            "p95_latency_ms": lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))] if lat_sorted else 0,
            "bypass_hits": bypassed,
            "errors": error_count,
            "cases": case_details,
        }
    return report
