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

import functools
import hashlib
import json
import math
import os
import re
import threading
import time
import unicodedata
import urllib.parse
from abc import ABC, abstractmethod
from collections import OrderedDict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .perception import unescape_field


class _LazyHttpClient:
    """`http.client` loaded on first use (pulls in ssl, ~12 ms of bridge startup nobody needs until a network call)."""

    def __getattr__(self, name: str) -> Any:
        import http.client as _hc

        return getattr(_hc, name)


class http:  # noqa: N801 - keeps the `http.client.X` call sites unchanged
    client = _LazyHttpClient()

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
    "can", "could", "would", "may", "might", "want", "need", "let", "its", "our",
    "his", "her", "their", "them", "they", "you", "one", "some", "any", "such",
    "also", "just", "very", "here", "there", "where", "when", "what", "which", "who",
    "how", "why", "under", "over", "onto", "upon", "about", "through", "between",
    "does", "did", "has", "had", "being", "than", "other", "more", "most",
}

UI_FILLER_WORDS = {
    "button", "click", "press", "tap", "menu", "item", "tab", "checkbox", "check",
    "box", "field", "input", "textbox", "link", "icon", "control", "element",
    "candidate", "index", "target", "action", "choose", "select", "option",
    "current", "currently", "selected", "existing", "floating", "browser", "site",
    "page", "dialog", "modal", "section", "pane", "panel", "sidebar", "toolbar",
    "bar", "app", "application", "single", "best", "satisfies", "matches", "matching",
}

TEXT_ROLES = {"text", "text box", "entry", "password text", "spin button", "searchbox", "textbox", "combobox", "combo box"}
RADIO_ROLES = {"radio button", "radio menu item"}
CHECK_ROLES = {"check box", "checkbox", "toggle button", "switch", "radio button", "check menu item", "radio menu item"}
TOGGLE_ROLES = CHECK_ROLES - RADIO_ROLES
TAB_ROLES = {"page tab", "tab"}
MENU_ROLES = {"menu", "menu item", "menuitem", "check menu item", "radio menu item"}
BUTTON_ROLES = {
    "push button", "button", "ocr_text", "link", "menu item", "menuitem", "menu",
    "list item", "tree item", "option",
}
STATIC_ROLES = {"label", "static", "heading", "paragraph", "status bar", "alert", "group", "panel", "section"}

# Hard input-size caps to guarantee linear-time parsing & <5ms latency on huge pages.
_MAX_LINE_LEN = 512
_MAX_LABEL_LEN = 256
_MAX_FIELD_LEN = 256
_MAX_QUERY_LEN = 512
_MAX_STATE_LINES = 4000
_PREFILTER_THRESHOLD = 40
_PREFILTER_KEEP = 36
_HYBRID_BYPASS_CONF_CAP = 0.80
_ESC_CONF_CAP = 0.78


class DecisionError(Exception):
    """Safe, credential-free decision engine error."""


_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKEN_RE = re.compile(r"[\w+#.-]+", re.UNICODE)


def _fold_text(text: str) -> str:
    """Lowercase and strip diacritical marks while preserving CJK/Cyrillic/Greek."""
    if not text:
        return ""
    if text.isascii():
        return text.lower()
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn").lower()


# Genuine irregular English UI inflections/abbreviations only; regular plurals,
# -ed/-ing/-es, and silent-e verbs are handled morphologically in _stem().
_IRREGULAR_STEMS: dict[str, str] = {
    "applied": "apply",
    "applying": "apply",
    "denied": "deny",
    "denying": "deny",
    "modified": "modif",
    "modifying": "modif",
    "modifications": "modif",
    "modification": "modif",
    "notifications": "notif",
    "notification": "notif",
    "notify": "notif",
    "failures": "fail",
    "failure": "fail",
    "configuration": "config",
    "configure": "config",
    "configured": "config",
    "configuring": "config",
    "preferences": "prefer",
    "preference": "prefer",
    "permissions": "permiss",
    "permission": "permiss",
    "overwritten": "overwrit",
    "submitted": "submit",
    "submitting": "submit",
    "submission": "submit",
    "cancelled": "cancel",
    "canceled": "cancel",
    "cancelling": "cancel",
    "canceling": "cancel",
    "successfully": "success",
    "successful": "success",
    "settings": "setting",
    "setting": "setting",
    "save": "sav",
    "saved": "sav",
    "saving": "sav",
    "saves": "sav",
    "type": "typ",
    "typed": "typ",
    "typing": "typ",
    "lose": "los",
    "losing": "los",
    "lost": "los",
    "mute": "mut",
    "muted": "mut",
    "muting": "mut",
    "hide": "hid",
    "hiding": "hid",
    "hidden": "hid",
    "agree": "agre",
    "agreed": "agre",
    "agreeing": "agre",
    "continue": "continu",
    "continued": "continu",
    "continuing": "continu",
    "duplicate": "duplic",
    "duplicated": "duplic",
    "duplicating": "duplic",
}


@functools.lru_cache(maxsize=2048)
def _stem(word: str) -> str:
    """Fast, deterministic lightweight stemmer for English UI vocabulary."""
    w = _fold_text(word[:64]).strip(".,!?:;()[]{}\"'")
    if not w:
        return ""
    if w in _IRREGULAR_STEMS:
        return _IRREGULAR_STEMS[w]
    if len(w) <= 3 or not w.isascii() or not w.isalpha():
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ied") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ation") and len(w) > 7:
        return w[:-5]
    if w.endswith("ment") and len(w) > 7:
        return w[:-4]
    if w.endswith("ness") and len(w) > 6:
        return w[:-4]
    if w.endswith("ing") and len(w) > 5:
        base = w[:-3]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        return base
    if w.endswith("ed") and len(w) > 4:
        base = w[:-2]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        return base
    if w.endswith("es") and len(w) > 4 and (w[-3] in "sxz" or w[-4:-2] in ("ch", "sh")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3:
        w = w[:-1]
        if w in _IRREGULAR_STEMS:
            return _IRREGULAR_STEMS[w]
    # Normalize trailing silent 'e' on 5+ char consonant+e stems so delete/deleted/deleting
    # and close/closed/closing converge without collapsing 4-char words like none/note/done.
    if len(w) >= 5 and w.endswith("e") and w[-2] not in "aeiouy":
        return w[:-1]
    return w


def _tokens(text: str) -> list[str]:
    """Unicode-aware, accent-folded tokenizer that strips outer punctuation and splits compounds."""
    if not text:
        return []
    clipped = text[:_MAX_QUERY_LEN]
    # Split camelCase before folding
    spaced = _CAMEL_RE.sub(" ", clipped)
    folded = _fold_text(spaced)
    out: list[str] = []
    for raw in _TOKEN_RE.findall(folded):
        cleaned = raw.strip(".,!?:;()[]{}\"'")
        if not cleaned:
            continue
        # Handle CJK sequences directly (even 1-char CJK words are meaningful)
        if _CJK_RE.search(cleaned):
            for seg in _CJK_RE.findall(cleaned):
                if seg not in STOP_WORDS:
                    out.append(seg)
            # Also extract any non-CJK part if mixed
            non_cjk = _CJK_RE.sub(" ", cleaned).strip()
            if not non_cjk:
                continue
            cleaned = non_cjk
        if len(cleaned) >= 2 and cleaned not in STOP_WORDS:
            out.append(cleaned)
        # Split compound identifiers like auto-save, team_code, build-42.tar.gz
        if any(sep in cleaned for sep in ("-", "_", ".", "/")):
            for part in re.split(r"[-_./]+", cleaned):
                part = part.strip()
                if len(part) >= 2 and part not in STOP_WORDS and part != cleaned:
                    out.append(part)
    return out


_QUOTE_RE = re.compile(r'"([^"\n]{1,200})"|\'([^\'\n]{1,200})\'')


def _quoted_phrases(text: str) -> list[str]:
    if not text:
        return []
    clipped = text[:_MAX_QUERY_LEN]
    return [m.group(1) or m.group(2) for m in _QUOTE_RE.finditer(clipped) if (m.group(1) or m.group(2))]


def _softmax(scores: list[float], temp: float = 1.0) -> list[float]:
    if not scores:
        return []
    t = max(0.05, float(temp))
    m = max(scores)
    exps = [math.exp(max(-40.0, min(40.0, (s - m) / t))) for s in scores]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def _calibrate_distribution(dist: dict[str, float], best: str, max_conf: float) -> tuple[float, dict[str, float]]:
    """
    Cap peak probability to max_conf by blending distribution smoothly toward uniform.
    Keeps ranking intact while ensuring confidence and margin stay mathematically consistent
    after _normalize_choice_entry (which takes max(conf, dist[answer])).
    """
    if not dist or best not in dist:
        return max_conf, dist
    p_best = dist[best]
    if p_best <= max_conf or len(dist) <= 1:
        return min(p_best, max_conf), dist
    u = 1.0 / len(dist)
    target = max(u + 0.01, max_conf)
    if p_best <= u + 1e-6:
        return target, dist
    alpha = max(0.0, min(1.0, (target - u) / (p_best - u)))
    cal = {k: alpha * v + (1.0 - alpha) * u for k, v in dist.items()}
    return cal[best], cal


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

# Linear regex kept for backwards compatibility if external callers inspect it;
# _parse_candidate_line below uses O(n) string scanning with field-length caps.
_CAND_LINE_RE = re.compile(
    r'^\[(\d{1,6})\]\s+([^|\s][^|]{0,60}?)\s*\|\s*(.+)$'
)
_KV_FIELD_RE = re.compile(r'^([A-Za-z][A-Za-z0-9_-]{0,31})\s*=\s*(.*)$')
_NAMED_SECTION_RE = re.compile(
    r'^(?:Section|Group|Panel|Container|Card|Row|Region)\s*:\s*(.{1,160})$',
    re.IGNORECASE,
)
_SECTION_HEADER_RE = _NAMED_SECTION_RE


def _parse_section_header(line: str) -> str:
    """Linear-time section header extractor immune to ReDoS on long whitespace runs."""
    s = line[:_MAX_LINE_LEN].strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] in "-=#*" and s[1] in "-=#*":
        inner = s.strip("-=#* \t")
        return inner[:120]
    m = _NAMED_SECTION_RE.match(s)
    if m:
        return m.group(1).strip()[:120]
    return ""


# General UI concept ontology: maps canonical UI concepts to English stems/words.
# Irreversible/destructive actions (send, publish, deploy, delete, revoke, purge)
# are kept distinct from generic intents (confirm, clear, deny, cancel).
_SPECIFIC_CONCEPTS: set[str] = {
    "save_as", "save_all", "export", "import", "rename", "discard", "keep_both",
    "replace", "skip", "deny", "allow", "billing", "notifications", "profile",
    "members", "audit", "api", "dark_mode", "light_mode", "print", "preview",
    "sign_in", "sign_out", "search", "refresh", "undo", "redo", "copy", "paste",
    "cut", "minimize", "maximize", "zoom_in", "zoom_out", "help", "share",
    "download", "upload", "delete", "revoke", "clear", "send", "publish", "deploy",
    "cancel", "save", "close", "new",
    "back", "forward", "home", "lock", "unlock", "mute", "volume", "favorite",
    "press_return", "press_escape", "scroll_down", "scroll_up",
}

_CONCEPT_WORDS: dict[str, tuple[str, ...]] = {
    "save": ("sav", "save", "store", "commit", "write"),
    "save_as": ("save_as",),
    "save_all": ("save_all",),
    "export": ("export", "convert", "render", "generate", "output"),
    "import": ("import", "ingest", "load"),
    "open": ("open", "launch", "browse", "expand", "show", "view"),
    "new": ("new", "create", "add", "compose", "plus", "blank", "fresh"),
    "close": ("clos", "close", "dismiss", "exit", "quit", "shut", "hide"),
    "cancel": ("cancel", "abort", "nevermind"),
    "discard": ("discard", "abandon", "los"),
    "confirm": ("confirm", "ok", "okay", "accept", "agre", "yes", "approve", "proceed", "continu", "done", "submit", "apply", "finish", "verify"),
    "send": ("send", "transmit", "dispatch"),
    "publish": ("publish", "post", "broadcast"),
    "deploy": ("deploy", "rollout"),
    "deny": ("deny", "refus", "block", "reject", "decline", "disallow", "forbid"),
    "allow": ("allow", "permit", "grant", "authorize", "trust", "always"),
    "delete": ("delet", "remov", "erase", "purge", "destroy", "trash", "uninstall", "wipe", "terminate"),
    "revoke": ("revoke",),
    "clear": ("clear", "reset"),
    "rename": ("renam", "relabel"),
    "copy": ("copy", "duplic", "clone", "replicate"),
    "cut": ("cut",),
    "paste": ("paste",),
    "undo": ("undo", "revert", "rollback", "restore"),
    "redo": ("redo", "repeat"),
    "replace": ("replac", "overwrit", "supersede", "substitute", "swap"),
    "skip": ("skip", "ignore", "bypass"),
    "keep_both": ("keep_both",),
    "edit": ("edit", "modif", "chang", "updat", "alter", "adjust", "revise", "customize", "manage"),
    "search": ("search", "find", "lookup", "query", "filter", "locate"),
    "refresh": ("refresh", "reload", "sync", "resync", "retry", "rerun"),
    "print": ("print", "printer", "hardcopy"),
    "preview": ("preview", "inspect"),
    "settings": ("setting", "prefer", "config", "option", "setup", "gear", "cog", "propert", "detail", "advanced"),
    "profile": ("profil", "bio", "avatar", "identity", "personal"),
    "account": ("account", "membership", "credential", "password", "security"),
    "billing": ("billing", "bill", "invoic", "payment", "subscription", "receipt", "pricing", "plan"),
    "notifications": ("notif", "alert", "bell", "reminder", "digest"),
    "members": ("member", "team", "collaborator", "people", "invite", "role"),
    "audit": ("audit", "log", "activity", "event"),
    "api": ("api", "token", "webhook", "developer", "integration"),
    "dark_mode": ("dark", "night"),
    "light_mode": ("light", "bright", "day"),
    "help": ("help", "docs", "documentation", "support", "faq", "about", "guide", "manual"),
    "share": ("share",),
    "download": ("download", "fetch", "pull"),
    "upload": ("upload", "attach"),
    "enable": ("enabl", "activate", "on"),
    "disable": ("disabl", "deactivate", "off"),
    "sign_in": ("signin", "login"),
    "sign_out": ("signout", "logout"),
    "minimize": ("minimize", "minimise", "collapse", "shrink"),
    "maximize": ("maximize", "maximise", "fullscreen"),
    "zoom_in": ("zoom_in", "enlarge", "magnify"),
    "zoom_out": ("zoom_out",),
    "old": ("old", "outdated", "stale", "legacy", "previous", "deprecated", "unused", "temp", "temporary"),
    "archive": ("archiv", "backup"),
    "terms": ("term", "license", "licence", "policy", "agreement", "eula", "tos", "condition"),
    "back": ("back", "previous", "prev", "return"),
    "forward": ("forward", "next", "advance"),
    "home": ("home",),
    "lock": ("lock", "locked"),
    "unlock": ("unlock", "unlocked"),
    "mute": ("mute", "muted", "silent", "silence"),
    "volume": ("volume", "sound", "audio", "unmute"),
    "favorite": ("favorite", "favourite", "star", "bookmark"),
}

# Build reverse lookup: stem/word -> set of canonical concepts
_WORD_TO_CONCEPTS: dict[str, set[str]] = {}
for _cid, _words in _CONCEPT_WORDS.items():
    for _w in _words:
        _WORD_TO_CONCEPTS.setdefault(_w, set()).add(_cid)
        _st = _stem(_w)
        if _st:
            _WORD_TO_CONCEPTS.setdefault(_st, set()).add(_cid)

# Destructive / irreversible action families. A candidate belonging to a family
# may ONLY be selected if the positive goal lexically names that family (and does not negate it).
_DESTRUCTIVE_FAMILY_WORDS: dict[str, tuple[str, ...]] = {
    "delete_family": (
        "delete", "remove", "purge", "destroy", "wipe", "erase", "trash",
        "uninstall", "terminate", "revoke", "expunge", "obliterate",
    ),
    "deploy_family": ("deploy", "rollout"),
    "publish_family": ("publish", "broadcast", "post"),
    "send_family": ("send", "transmit", "dispatch"),
    "payment_family": ("purchase", "buy", "pay", "checkout"),
}
_DESTRUCTIVE_FAMILY_STEMS: dict[str, frozenset[str]] = {
    fam: frozenset({_stem(w) for w in words if _stem(w)} | set(words))
    for fam, words in _DESTRUCTIVE_FAMILY_WORDS.items()
}
_DESTRUCTIVE_PHRASES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bplace\s+(?:the\s+)?order\b|\bsubmit\s+(?:the\s+)?order\b"), "payment_family"),
    (re.compile(r"\bfactory\s+reset\b|\breset\s+all\b|\bwipe\s+all\b"), "delete_family"),
    (re.compile(r"\bformat\s+(?:disk|drive|partition|volume)\b"), "delete_family"),
]
_I18N_DESTRUCTIVE_FAMILIES: dict[str, str] = {
    "eliminar": "delete_family", "borrar": "delete_family", "quitar": "delete_family",
    "supprimer": "delete_family", "effacer": "delete_family", "loschen": "delete_family",
    "entfernen": "delete_family", "excluir": "delete_family", "remover": "delete_family",
    "apagar": "delete_family", "elimina": "delete_family", "rimuovi": "delete_family",
    "verwijderen": "delete_family", "usun": "delete_family", "удалить": "delete_family",
    "削除": "delete_family", "删除": "delete_family", "刪除": "delete_family", "삭제": "delete_family",
    "enviar": "send_family", "envoyer": "send_family", "senden": "send_family",
    "отправить": "send_family", "送信": "send_family",
}

# General multi-word UI phrase patterns with cheap trigger substrings for fast execution.
_PHRASE_CONCEPT_PATTERNS: list[tuple[tuple[str, ...], re.Pattern[str], str]] = [
    (("save",), re.compile(r"\bsave\s+as\b|\bsave\s+(?:a\s+)?copy\b"), "save_as"),
    (("save",), re.compile(r"\bsave\s+all\b"), "save_all"),
    (("export", "save"), re.compile(r"\bexport\s+as\b|\bsave\b[^.\n]{0,32}\bas\s+(?:a\s+|an\s+)?(?:pdf|csv|svg|png|jpg|jpeg|webp|json|xml|html|txt|md|zip|tar|docx|xlsx|mp4|gif)\b"), "export"),
    (("name", "rename"), re.compile(r"\bchange\s+(?:the\s+)?(?:file\s*)?name\b|\bedit\s+(?:the\s+)?(?:file\s*)?name\b|\brename\b"), "rename"),
    (("back",), re.compile(r"\bgo\s+back\b"), "back"),
    (("close",), re.compile(r"\bdo\s+not\s+close\b|\bdon't\s+close\b"), "cancel"),
    (("discard", "throw", "save", "los"), re.compile(r"\bdiscard\b|\bthrow\s+away\b|\bdo\s+not\s+save\b|\bdon't\s+save\b|\blos(?:e|ing)\s+changes\b"), "discard"),
    (("both",), re.compile(r"\bkeep\s+both\b|\bboth\s+files\b"), "keep_both"),
    (("trash", "permanently"), re.compile(r"\bmove\s+to\s+trash\b|\bsend\s+to\s+trash\b|\bpermanently\s+(?:delete|remove)\b"), "delete"),
    (("dark", "night", "modo", "mode", "dunkel", "ダーク", "深色", "다크"), re.compile(r"\bdark\s*(?:mode|theme)\b|\bnight\s*(?:mode|theme)\b|\bmodo\s+(?:escuro|oscuro)\b|\bmode\s+sombre\b|\bdunkelmodus\b|ダークモード|深色模式|다크\s*모드"), "dark_mode"),
    (("light", "modo", "mode", "hell", "ライト", "浅色"), re.compile(r"\blight\s*(?:mode|theme)\b|\bmodo\s+claro\b|\bmode\s+clair\b|\bhellmodus\b|ライトモード|浅色模式"), "light_mode"),
    (("sign", "log"), re.compile(r"\bsign\s*in\b|\blog\s*in\b"), "sign_in"),
    (("sign", "log"), re.compile(r"\bsign\s*out\b|\blog\s*out\b"), "sign_out"),
    (("turn", "switch", "opt"), re.compile(r"\bturn(?:ed|ing)?\s+on\b|\bswitch(?:ed|ing)?\s+on\b|\bopt\s+in\b"), "enable"),
    (("turn", "switch", "opt"), re.compile(r"\bturn(?:ed|ing)?\s+off\b|\bswitch(?:ed|ing)?\s+off\b|\bopt\s+out\b"), "disable"),
    (("zoom",), re.compile(r"\bzoom\s+in\b"), "zoom_in"),
    (("zoom",), re.compile(r"\bzoom\s+out\b"), "zoom_out"),
    (("log",), re.compile(r"\baudit\s+log\b|\bactivity\s+log\b"), "audit"),
    (("api", "token"), re.compile(r"\bapi\s+(?:token|key)s?\b|\baccess\s+tokens?\b"), "api"),
    (("run", "again"), re.compile(r"\bre-?run\b|\btry\s+again\b"), "refresh"),
    (("allow",), re.compile(r"\bdo\s+not\s+allow\b|\bdon't\s+allow\b"), "deny"),
    (("enter", "return"), re.compile(r"\bpress\s+(?:enter|return)\b|\bhit\s+(?:enter|return)\b|\b(?:enter|return)\s+key\b"), "press_return"),
    (("esc",), re.compile(r"\bpress\s+(?:esc|escape)\b|\bhit\s+(?:esc|escape)\b|\bescape\s+key\b"), "press_escape"),
    (("scroll", "page"), re.compile(r"\bscroll\s+down\b|\bpage\s+down\b|\bscroll\s+to\s+bottom\b"), "scroll_down"),
    (("scroll", "page"), re.compile(r"\bscroll\s+up\b|\bpage\s+up\b|\bscroll\s+to\s+top\b"), "scroll_up"),
]

# Compact cross-lingual UI dictionary (accent-folded lowercase -> canonical concepts)
# Covers common desktop/web UI vocabulary across ES, FR, DE, PT, IT, NL, PL, RU, JA, ZH, KO.
_I18N_TO_CONCEPTS: dict[str, tuple[str, ...]] = {
    # Save
    "guardar": ("save",), "enregistrer": ("save",), "sauvegarder": ("save",),
    "speichern": ("save",), "salvar": ("save",), "salva": ("save",),
    "opslaan": ("save",), "zapisz": ("save",), "сохранить": ("save",),
    "保存": ("save",), "저장": ("save",),
    # Cancel / Abort
    "cancelar": ("cancel",), "annuler": ("cancel",), "abbrechen": ("cancel",),
    "annulla": ("cancel",), "annuleren": ("cancel",), "anuluj": ("cancel",),
    "отмена": ("cancel",), "отменить": ("cancel",), "キャンセル": ("cancel",),
    "中止": ("cancel",), "取消": ("cancel",), "취소": ("cancel",),
    # Delete / Remove
    "eliminar": ("delete",), "borrar": ("delete",), "quitar": ("delete",),
    "supprimer": ("delete",), "effacer": ("delete",), "loschen": ("delete",),
    "entfernen": ("delete",), "excluir": ("delete",), "remover": ("delete",),
    "apagar": ("delete",), "elimina": ("delete",), "rimuovi": ("delete",),
    "verwijderen": ("delete",), "usun": ("delete",), "удалить": ("delete",),
    "削除": ("delete",), "删除": ("delete",), "刪除": ("delete",), "삭제": ("delete",),
    # Print
    "imprimir": ("print",), "imprimer": ("print",), "drucken": ("print",),
    "stampa": ("print",), "afdrukken": ("print",), "drukuj": ("print",),
    "печать": ("print",), "печатать": ("print",), "印刷": ("print",),
    "打印": ("print",), "列印": ("print",), "인쇄": ("print",),
    # Close / Quit
    "cerrar": ("close",), "salir": ("close",), "fermer": ("close",),
    "quitter": ("close",), "schliessen": ("close",), "schließen": ("close",),
    "beenden": ("close",), "fechar": ("close",), "sair": ("close",),
    "chiudi": ("close",), "esci": ("close",), "sluiten": ("close",),
    "zamknij": ("close",), "закрыть": ("close",), "выйти": ("close",),
    "閉じる": ("close",), "終了": ("close",), "关闭": ("close",), "關閉": ("close",), "닫기": ("close",),
    # Open
    "abrir": ("open",), "ouvrir": ("open",), "offnen": ("open",),
    "apri": ("open",), "openen": ("open",), "otworz": ("open",),
    "открыть": ("open",), "開く": ("open",), "打开": ("open",), "開啟": ("open",), "열기": ("open",),
    # Confirm / OK / Apply / Accept / Submit (Send kept separate!)
    "aceptar": ("confirm", "allow"), "confirmar": ("confirm",), "aplicar": ("confirm",),
    "accepter": ("confirm", "allow"), "confirmer": ("confirm",),
    "appliquer": ("confirm",), "valider": ("confirm",),
    "bestatigen": ("confirm",), "ubernehmen": ("confirm",), "anwenden": ("confirm",),
    "akzeptieren": ("confirm", "allow"), "weiter": ("confirm",),
    "conferma": ("confirm",), "applica": ("confirm",), "accetta": ("confirm", "allow"),
    "bevestigen": ("confirm",), "toepassen": ("confirm",), "potwierdz": ("confirm",),
    "zastosuj": ("confirm",), "подтвердить": ("confirm",), "применить": ("confirm",),
    "принять": ("confirm", "allow"),
    "確定": ("confirm",), "確認": ("confirm",), "適用": ("confirm",), "はい": ("confirm",),
    "确定": ("confirm",), "确认": ("confirm",), "应用": ("confirm",), "提交": ("confirm",), "확인": ("confirm",), "적용": ("confirm",),
    # Send (irreversible, separate from confirm)
    "enviar": ("send",), "envoyer": ("send",), "senden": ("send",),
    "отправить": ("send",), "送信": ("send",),
    # Settings / Preferences / Details
    "configuracion": ("settings",), "ajustes": ("settings",), "preferencias": ("settings",),
    "opciones": ("settings",), "parametres": ("settings",), "preferences": ("settings",),
    "reglages": ("settings",), "einstellungen": ("settings",), "optionen": ("settings",),
    "configuracoes": ("settings",), "definicoes": ("settings",), "impostazioni": ("settings",),
    "preferenze": ("settings",), "instellingen": ("settings",), "voorkeuren": ("settings",),
    "ustawienia": ("settings",), "настройки": ("settings",), "параметры": ("settings",),
    "設定": ("settings",), "詳細": ("settings",), "设置": ("settings",), "偏好设置": ("settings",), "설정": ("settings",),
    # Search / Find
    "buscar": ("search",), "rechercher": ("search",), "chercher": ("search",),
    "suchen": ("search",), "pesquisar": ("search",), "procurar": ("search",),
    "cerca": ("search",), "zoeken": ("search",), "szukaj": ("search",),
    "поиск": ("search",), "найти": ("search",), "検索": ("search",), "搜索": ("search",), "검색": ("search",),
    # Edit / Changes / Rename
    "editar": ("edit",), "modificar": ("edit",), "cambios": ("edit",), "cambio": ("edit",),
    "modifier": ("edit",), "bearbeiten": ("edit",), "anderungen": ("edit",),
    "alterar": ("edit",), "alteracoes": ("edit",), "modifica": ("edit",),
    "bewerken": ("edit",), "edytuj": ("edit",), "изменить": ("edit",), "編集": ("edit",), "编辑": ("edit",), "편집": ("edit",),
    "renombrar": ("rename",), "renommer": ("rename",), "umbenennen": ("rename",),
    "renomear": ("rename",), "rinomina": ("rename",), "переименовать": ("rename",),
    "名前の変更": ("rename",), "重命名": ("rename",), "이름 바꾸기": ("rename",),
    # Preview / Refresh / Export / Import / Download / Upload / Copy / Help
    "vorschau": ("preview",), "apercu": ("preview",), "previsualizar": ("preview",), "anteprima": ("preview",), "プレビュー": ("preview",), "预览": ("preview",),
    "actualizar": ("refresh",), "actualiser": ("refresh",), "aktualisieren": ("refresh",), "atualizar": ("refresh",), "aggiorna": ("refresh",), "обновить": ("refresh",), "更新": ("refresh",),
    "exportar": ("export",), "exporter": ("export",), "exportieren": ("export",), "esporta": ("export",), "экспорт": ("export",), "エクスポート": ("export",), "导出": ("export",), "내보내기": ("export",),
    "importar": ("import",), "importer": ("import",), "importieren": ("import",), "importa": ("import",), "импорт": ("import",), "インポート": ("import",), "导入": ("import",),
    "descargar": ("download",), "telecharger": ("download",), "herunterladen": ("download",), "baixar": ("download",), "scarica": ("download",), "скачать": ("download",), "ダウンロード": ("download",), "下载": ("download",),
    "subir": ("upload",), "carregar": ("upload",), "hochladen": ("upload",), "загрузить": ("upload",), "アップロード": ("upload",), "上传": ("upload",),
    "copiar": ("copy",), "copier": ("copy",), "kopieren": ("copy",), "copia": ("copy",), "копировать": ("copy",), "コピー": ("copy",), "复制": ("copy",),
    "ayuda": ("help",), "aide": ("help",), "hilfe": ("help",), "ajuda": ("help",), "aiuto": ("help",), "помощь": ("help",), "ヘルプ": ("help",), "帮助": ("help",), "도움말": ("help",),
    # Dark/Light/Notifications/Billing/New/Replace/Skip/Allow/Deny
    "oscuro": ("dark_mode",), "escuro": ("dark_mode",), "sombre": ("dark_mode",), "dunkel": ("dark_mode",), "scuro": ("dark_mode",), "темная": ("dark_mode",), "ダーク": ("dark_mode",), "深色": ("dark_mode",),
    "claro": ("light_mode",), "clair": ("light_mode",), "hell": ("light_mode",), "chiaro": ("light_mode",),
    "notificaciones": ("notifications",), "notificacoes": ("notifications",), "benachrichtigungen": ("notifications",), "notifiche": ("notifications",), "уведомления": ("notifications",), "通知": ("notifications",), "알림": ("notifications",),
    "facturacion": ("billing",), "facturation": ("billing",), "abrechnung": ("billing",), "faturamento": ("billing",), "fatturazione": ("billing",), "оплата": ("billing",), "請求": ("billing",), "账单": ("billing",),
    "nuevo": ("new",), "nueva": ("new",), "anadir": ("new",), "agregar": ("new",), "nouveau": ("new",), "ajouter": ("new",), "neu": ("new",), "hinzufugen": ("new",), "novo": ("new",), "adicionar": ("new",), "nuovo": ("new",), "aggiungi": ("new",), "новый": ("new",), "добавить": ("new",), "新規": ("new",), "追加": ("new",), "新建": ("new",), "새로": ("new",),
    "reemplazar": ("replace",), "remplacer": ("replace",), "ersetzen": ("replace",), "substituir": ("replace",), "sostituisci": ("replace",), "заменить": ("replace",), "置換": ("replace",), "替换": ("replace",),
    "omitir": ("skip",), "ignorer": ("skip",), "uberspringen": ("skip",), "pular": ("skip",), "ignorar": ("skip",), "salta": ("skip",), "пропустить": ("skip",), "スキップ": ("skip",), "跳过": ("skip",),
    "permitir": ("allow",), "autoriser": ("allow",), "zulassen": ("allow",), "erlauben": ("allow",), "consenti": ("allow",), "разрешить": ("allow",), "許可": ("allow",), "允许": ("allow",),
    "bloquear": ("deny",), "rechazar": ("deny",), "bloquer": ("deny",), "refuser": ("deny",), "blockieren": ("deny",), "ablehnen": ("deny",), "recusar": ("deny",), "blocca": ("deny",), "заблокировать": ("deny",), "ブロック": ("deny",), "拒绝": ("deny",), "차단": ("deny",),
    "descartar": ("discard",), "verwerfen": ("discard",), "破棄": ("discard",), "放弃": ("discard",),
    "archivo": ("file",), "fichier": ("file",), "datei": ("file",), "arquivo": ("file",), "ファイル": ("file",), "文件": ("file",),
    "perfil": ("profile",), "profil": ("profile",), "profilo": ("profile",), "профиль": ("profile",),
    "cuenta": ("account",), "compte": ("account",), "konto": ("account",), "conta": ("account",), "аккаунт": ("account",),
    # Back / Next / Undo / Paste / Yes / No
    "atras": ("back",), "volver": ("back",), "retour": ("back",), "precedent": ("back",),
    "zuruck": ("back",), "voltar": ("back",), "indietro": ("back",), "назад": ("back",),
    "戻る": ("back",), "返回": ("back",), "뒤로": ("back",),
    "siguiente": ("forward", "confirm"), "suivant": ("forward", "confirm"), "avancar": ("forward", "confirm"),
    "avanti": ("forward", "confirm"), "далее": ("forward", "confirm"), "次へ": ("forward", "confirm"),
    "下一步": ("forward", "confirm"), "다음": ("forward", "confirm"),
    "deshacer": ("undo",), "ruckgangig": ("undo",), "desfazer": ("undo",), "annulla": ("cancel", "undo"),
    "отменить": ("cancel", "undo"), "元に戻す": ("undo",), "撤销": ("undo",), "실행 취소": ("undo",),
    "pegar": ("paste",), "coller": ("paste",), "einfugen": ("paste",), "colar": ("paste",), "incolla": ("paste",),
    "вставить": ("paste",), "貼り付け": ("paste",), "粘贴": ("paste",), "붙여넣기": ("paste",),
    "si": ("confirm", "allow"), "oui": ("confirm", "allow"), "ja": ("confirm", "allow"), "sim": ("confirm", "allow"),
    "да": ("confirm", "allow"), "是": ("confirm", "allow"), "예": ("confirm", "allow"),
    "non": ("deny", "cancel"), "nein": ("deny", "cancel"), "nao": ("deny", "cancel"),
    "нет": ("deny", "cancel"), "いいえ": ("deny", "cancel"), "否": ("deny", "cancel"), "아니요": ("deny", "cancel"),
}

# Precomputed reverse lookup: concept -> surface keywords (used by fast candidate pre-filter)
_CONCEPT_TO_SURFACE: dict[str, tuple[str, ...]] = {}
for _cid, _words in _CONCEPT_WORDS.items():
    _surf: list[str] = [w[:5] if len(w) > 5 else w for w in _words if len(w) >= 2]
    _CONCEPT_TO_SURFACE[_cid] = tuple(dict.fromkeys(_surf))
for _iw, _cids in _I18N_TO_CONCEPTS.items():
    for _cid in _cids:
        _CONCEPT_TO_SURFACE[_cid] = _CONCEPT_TO_SURFACE.get(_cid, ()) + (_iw,)

# Unicode icons / single-symbol button labels -> canonical UI concepts
_ICON_TO_CONCEPTS: dict[str, tuple[str, ...]] = {
    "×": ("close", "cancel", "delete"),
    "✕": ("close", "cancel", "delete"),
    "✖": ("close", "cancel", "delete"),
    "✗": ("close", "cancel", "deny"),
    "✘": ("close", "cancel", "deny"),
    "⨯": ("close", "cancel"),
    "╳": ("close", "cancel"),
    "−": ("minimize", "zoom_out", "delete"),
    "–": ("minimize", "zoom_out"),
    "—": ("minimize",),
    "🗕": ("minimize",),
    "□": ("maximize",),
    "▢": ("maximize",),
    "⬜": ("maximize",),
    "☐": ("maximize",),
    "🗖": ("maximize",),
    "🗗": ("maximize",),
    "⛶": ("maximize",),
    "⤢": ("maximize",),
    "+": ("new", "zoom_in"),
    "＋": ("new", "zoom_in"),
    "✚": ("new",),
    "➕": ("new", "zoom_in"),
    "⟳": ("refresh",),
    "↻": ("refresh",),
    "↺": ("refresh", "undo"),
    "⟲": ("refresh", "undo"),
    "🔄": ("refresh",),
    "🔁": ("refresh",),
    "⚙": ("settings",),
    "⚙️": ("settings",),
    "🔧": ("settings",),
    "🛠": ("settings",),
    "☰": ("settings", "open"),
    "≡": ("settings", "open"),
    "⋮": ("settings", "open"),
    "⋯": ("settings", "open"),
    "🔍": ("search",),
    "🔎": ("search",),
    "⌕": ("search",),
    "←": ("back", "cancel", "undo"),
    "‹": ("back", "cancel"),
    "«": ("back", "cancel"),
    "◀": ("back", "cancel"),
    "⬅": ("back", "cancel"),
    "→": ("forward", "confirm", "redo"),
    "›": ("forward", "confirm"),
    "»": ("forward", "confirm"),
    "▶": ("forward", "confirm", "open"),
    "➡": ("forward", "confirm"),
    "✓": ("confirm", "allow"),
    "✔": ("confirm", "allow"),
    "✅": ("confirm", "allow"),
    "🗑": ("delete",),
    "🗑️": ("delete",),
    "✏": ("edit", "rename"),
    "✏️": ("edit", "rename"),
    "✎": ("edit", "rename"),
    "📝": ("edit", "new"),
    "💾": ("save",),
    "🖨": ("print",),
    "🖨️": ("print",),
    "ℹ": ("help", "settings"),
    "ⓘ": ("help", "settings"),
    "❓": ("help",),
    "🔔": ("notifications",),
    "⬇": ("download",),
    "⬆": ("upload",),
    "↶": ("undo",),
    "↩": ("undo", "back"),
    "↷": ("redo",),
    "↪": ("redo", "forward"),
    "📋": ("copy", "paste"),
    "🏠": ("home",),
    "🔒": ("lock",),
    "🔓": ("unlock",),
    "🔇": ("mute",),
    "🔊": ("volume",),
    "★": ("favorite",),
    "⭐": ("favorite",),
}
for _sym, _cids in _ICON_TO_CONCEPTS.items():
    for _cid in _cids:
        _CONCEPT_TO_SURFACE[_cid] = _CONCEPT_TO_SURFACE.get(_cid, ()) + (_sym,)

# ASCII single-char symbols only matched when the entire trimmed label is that exact char
_ASCII_EXACT_ICONS: dict[str, tuple[str, ...]] = {
    "+": ("new", "zoom_in"),
    "-": ("minimize", "zoom_out", "delete"),
    "x": ("close", "cancel"),
    "?": ("help",),
    "<": ("back", "cancel"),
    ">": ("forward", "confirm"),
}

# Opposing UI concept pairs (used to penalize direct action contradictions)
_CONCEPT_OPPOSITES: dict[str, set[str]] = {
    "allow": {"deny"},
    "deny": {"allow", "confirm"},
    "delete": {"copy", "new", "keep_both", "save"},
    "copy": {"delete"},
    "replace": {"skip", "keep_both", "cancel"},
    "skip": {"replace", "confirm"},
    "keep_both": {"replace", "delete"},
    "discard": {"save", "cancel"},
    "save": {"discard"},
    "cancel": {"confirm", "delete", "discard", "save", "replace"},
    "confirm": {"cancel", "deny"},
    "enable": {"disable"},
    "disable": {"enable"},
    "sign_in": {"sign_out"},
    "sign_out": {"sign_in"},
    "dark_mode": {"light_mode"},
    "light_mode": {"dark_mode"},
    "zoom_in": {"zoom_out"},
    "zoom_out": {"zoom_in"},
    "minimize": {"maximize", "close"},
    "maximize": {"minimize", "close"},
    "close": {"open", "maximize"},
    "back": {"forward"},
    "forward": {"back"},
}


@functools.lru_cache(maxsize=2048)
def _extract_concepts(text: str, allow_ascii_icon: bool = False) -> frozenset[str]:
    """Extract canonical UI concepts from text via English stems, phrases, i18n, and icon symbols."""
    if not text:
        return frozenset()
    clipped = text[:_MAX_LABEL_LEN].strip()
    if not clipped:
        return frozenset()
    concepts: set[str] = set()
    is_ascii = clipped.isascii()
    folded = clipped.lower() if is_ascii else _fold_text(clipped)

    # 1. Unicode icon symbols (and exact ASCII icons like "+", "-", "?")
    if allow_ascii_icon and folded in _ASCII_EXACT_ICONS:
        concepts.update(_ASCII_EXACT_ICONS[folded])
    if not is_ascii:
        for sym, cids in _ICON_TO_CONCEPTS.items():
            if sym in clipped:
                concepts.update(cids)

    # 2. Multi-word phrase concepts (skip on single ASCII words & gate by trigger substring!)
    if (" " in folded) or ("-" in folded) or (not is_ascii):
        for triggers, pat, cid in _PHRASE_CONCEPT_PATTERNS:
            if any(tr in folded for tr in triggers) and pat.search(folded):
                concepts.add(cid)

    # 3. Single-word English stems & cross-lingual words
    for tok in _tokens(clipped):
        st = _stem(tok)
        if tok in _WORD_TO_CONCEPTS:
            concepts.update(_WORD_TO_CONCEPTS[tok])
        if st in _WORD_TO_CONCEPTS:
            concepts.update(_WORD_TO_CONCEPTS[st])
        if tok in _I18N_TO_CONCEPTS:
            concepts.update(_I18N_TO_CONCEPTS[tok])
        # CJK substring check (e.g. "保存する" contains "保存", "キャンセル" exact)
        if not is_ascii and _CJK_RE.search(tok):
            for k, cids in _I18N_TO_CONCEPTS.items():
                if not k.isascii() and k in tok:
                    concepts.update(cids)
    return frozenset(concepts)


def _text_destructive_families(text: str) -> set[str]:
    """Return the set of destructive/irreversible action families lexically named in text."""
    if not text:
        return set()
    clipped = text[:_MAX_LABEL_LEN]
    folded = _fold_text(clipped)
    fams: set[str] = set()
    for pat, fam in _DESTRUCTIVE_PHRASES:
        if pat.search(folded):
            fams.add(fam)
    is_ascii = clipped.isascii()
    for tok in _tokens(clipped):
        st = _stem(tok)
        for fam, stems in _DESTRUCTIVE_FAMILY_STEMS.items():
            if tok in stems or st in stems:
                fams.add(fam)
        if tok in _I18N_DESTRUCTIVE_FAMILIES:
            fams.add(_I18N_DESTRUCTIVE_FAMILIES[tok])
        if not is_ascii and _CJK_RE.search(tok):
            for k, fam in _I18N_DESTRUCTIVE_FAMILIES.items():
                if not k.isascii() and k in tok:
                    fams.add(fam)
    return fams


def _candidate_destructive_families(cand: dict[str, Any]) -> set[str]:
    """Identify destructive/irreversible action families carried by a clickable candidate."""
    role = (cand.get("role") or "").lower()
    if role in TEXT_ROLES or role in TAB_ROLES or role in CHECK_ROLES:
        return set()
    label = (cand.get("label") or "").strip()
    desc = (cand.get("description") or "").strip()
    fams = _text_destructive_families(label)
    if desc and desc != label:
        fams |= _text_destructive_families(desc)
    return fams


def _check_destructive_authorization(
    cand: dict[str, Any],
    pos_query: str,
    neg_query: str,
) -> tuple[bool, bool, bool]:
    """
    Check if a candidate is destructive/irreversible and whether the goal authorizes it.
    Returns (is_destructive, lexically_authorized, explicitly_negated).
    """
    cand_fams = _candidate_destructive_families(cand)
    if not cand_fams:
        return False, True, False
    pos_fams = _text_destructive_families(pos_query)
    neg_fams = _text_destructive_families(neg_query)
    explicitly_negated = bool((cand_fams & neg_fams) - pos_fams)
    # Require every destructive family on the candidate to be lexically authorized in positive goal
    authorized = bool(cand_fams and cand_fams.issubset(pos_fams)) and not explicitly_negated
    return True, authorized, explicitly_negated


_NEGATION_SPLIT_RE = re.compile(
    r"\b(?:without|instead\s+of|rather\s+than|except(?:\s+for)?|excluding|avoid(?:ing)?|do\s+not|don't|dont|never|not)\b",
    re.IGNORECASE,
)
_NEG_SPAN_END_RE = re.compile(
    r"[.;]|,(?!\s*(?:or|nor)\b)|\bbut\b",
    re.IGNORECASE,
)


def _split_positive_and_excluded(text: str) -> tuple[str, str]:
    """
    Separate positive intent from negated/excluded spans (e.g. 'without touching production',
    'do not delete anything, just close the dialog') while preserving quotes.
    """
    if not text:
        return "", ""
    clipped = text[:_MAX_QUERY_LEN]
    placeholders: dict[str, str] = {}

    def _mask(m: re.Match[str]) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = m.group(0)
        return key

    masked = _QUOTE_RE.sub(_mask, clipped)
    pos_parts: list[str] = []
    neg_parts: list[str] = []

    idx = 0
    for m in _NEGATION_SPLIT_RE.finditer(masked):
        if m.start() < idx:
            continue
        pos_parts.append(masked[idx:m.start()])
        rest = masked[m.end():]
        end_m = _NEG_SPAN_END_RE.search(rest)
        if end_m:
            neg_parts.append(rest[:end_m.start()])
            idx = m.end() + end_m.end()
        else:
            neg_parts.append(rest)
            idx = len(masked)
            break
    if idx < len(masked):
        pos_parts.append(masked[idx:])

    def _unmask(s: str) -> str:
        for k, v in placeholders.items():
            s = s.replace(k, v)
        return s.strip()

    pos = _unmask(" ".join(p for p in pos_parts if p.strip()))
    neg = _unmask(" ".join(n for n in neg_parts if n.strip()))
    return pos, neg


_MASK_QUOTES_RE = re.compile(r'"[^"\n]{0,200}"|\'[^\'\n]{0,200}\'')

# General stem/predicative toggle polarity patterns (applied AFTER masking quoted labels so
# words inside labels like "Auto-off" or "Check for updates" do not flip clause polarity).
_NEGATED_ON_RE = re.compile(
    r"\b(?:not|never|don't|dont|do\s+not)\s+(?:be\s+)?(?:checked|ticked|enabled|activated|selected|turned\s+on|switched\s+on|on\b|check\b|enable\b|turn\s+on\b|switch\s+on\b)",
    re.IGNORECASE,
)
_NEGATED_OFF_RE = re.compile(
    r"\b(?:not|never|don't|dont|do\s+not)\s+(?:be\s+)?(?:unchecked|unticked|disabled|deactivated|deselected|turned\s+off|switched\s+off|off\b|uncheck\b|disable\b|turn\s+off\b|switch\s+off\b)",
    re.IGNORECASE,
)
_WANT_OFF_RE = re.compile(
    r"\b(?:uncheck(?:ed|ing)?|untick(?:ed|ing)?|deselect(?:ed|ing)?|disabl(?:e|ed|ing)|deactivat(?:e|ed|ing)|opt(?:ed|ing)?\s+out)\b"
    r"|\b(?:turn(?:ed|ing)?|switch(?:ed|ing)?|shut(?:ting)?|power(?:ed|ing)?)\s+(?:(?:the\s+|this\s+|that\s+)?(?:_q_|[a-z0-9_-]{1,28}(?:\s+[a-z0-9_-]{1,28}){0,3})\s+)?off\b"
    r"|\b(?:is|are|be|stays?|staying|remains?|remaining|keep(?:s|ing)?|leav(?:e|es|ing)|set(?:ting)?|ensure|ensuring|verify|confirm)\s+(?:(?:the\s+|this\s+|that\s+)?(?:_q_|[a-z0-9_-]{1,28}(?:\s+[a-z0-9_-]{1,28}){0,3})\s+)?(?:is\s+|are\s+|be\s+|to\s+)?(?:off|false)\b"
    r"|\b_q_\s+(?:is\s+|are\s+)?(?:turned\s+|switched\s+)?off\b",
    re.IGNORECASE,
)
_WANT_ON_RE = re.compile(
    r"\b(?:tick(?:ed|ing)?|enabl(?:e|ed|ing)|activat(?:e|ed|ing)|opt(?:ed|ing)?\s+in|accept(?:ed|ing)?|agre(?:e|ed|ing))\b"
    r"|\bcheck(?:ed|ing)?\b(?!\s*(?:box|boxes|if|whether|that|for|out)\b)"
    r"|\b(?:turn(?:ed|ing)?|switch(?:ed|ing)?)\s+(?:(?:the\s+|this\s+|that\s+)?(?:_q_|[a-z0-9_-]{1,28}(?:\s+[a-z0-9_-]{1,28}){0,3})\s+)?on\b"
    r"|\b(?:is|are|be|stays?|staying|remains?|remaining|keep(?:s|ing)?|leav(?:e|es|ing)|set(?:ting)?|ensure|ensuring|verify|confirm)\s+(?:(?:the\s+|this\s+|that\s+)?(?:_q_|[a-z0-9_-]{1,28}(?:\s+[a-z0-9_-]{1,28}){0,3})\s+)?(?:is\s+|are\s+|be\s+|to\s+)?(?:on|true)\b(?!\s+(?:the|a|an|my|your|this|that)\b)"
    r"|\b_q_\s+(?:is\s+|are\s+)?(?:turned\s+|switched\s+)?on\b(?!\s+(?:the|a|an|my|your|this|that)\b)",
    re.IGNORECASE,
)
_WANT_SELECT_RE = re.compile(r"\b(?:select(?:ed|ing)?|choose|pick)\b", re.IGNORECASE)
_WANT_TAB_OPEN_RE = re.compile(r"\b(?:switch\s+to|open|go\s+to|select|view|show|tab)\b", re.IGNORECASE)


def _desired_toggle_state(clause: str) -> str | None:
    """
    Derive desired boolean toggle state ('on', 'off', or None) from a clause with
    inflection-aware and predicative matching (e.g. 'is turned off', 'keep X off',
    'make sure X is disabled', 'ensure X is enabled', 'not checked').
    """
    if not clause:
        return None
    clipped = re.sub(r"\s+", " ", clause[:_MAX_QUERY_LEN]).strip()
    # Replace quoted labels with _q_ so words inside labels never confuse outer polarity
    masked = _fold_text(_MASK_QUOTES_RE.sub(" _q_ ", clipped))
    masked = re.sub(r"\s+", " ", masked).strip()

    if _NEGATED_ON_RE.search(masked):
        return "off"
    if _NEGATED_OFF_RE.search(masked):
        return "on"
    if _WANT_OFF_RE.search(masked):
        return "off"
    if _WANT_ON_RE.search(masked):
        return "on"
    return None


def _desired_control_state(clause: str, role: str) -> str | None:
    """Derive desired state ('on'/'off'/None) accounting for checkbox, radio, tab, and option roles."""
    r = (role or "").lower()
    pol = _desired_toggle_state(clause)
    if pol is not None:
        return pol
    if not clause:
        return None
    masked = _fold_text(_MASK_QUOTES_RE.sub(" _q_ ", clause[:_MAX_QUERY_LEN]))
    if r in CHECK_ROLES or r == "option":
        if _WANT_SELECT_RE.search(masked):
            return "on"
    if r in TAB_ROLES:
        if _WANT_TAB_OPEN_RE.search(masked) or _WANT_SELECT_RE.search(masked) or "click" in masked:
            return "on"
    return None


def _candidate_state_satisfies_clause(cand: dict[str, Any], clause: str) -> tuple[bool, bool]:
    """
    Check whether `cand`'s current UI state ALREADY equals the goal state requested by `clause`.
    Returns (already_satisfied, has_explicit_state_evidence).
    """
    role = (cand.get("role") or "").lower()
    if role in CHECK_ROLES:
        desired = _desired_control_state(clause, role)
        if desired is None:
            return False, False
        is_checked = (
            _cand_has_state(cand, "checked")
            or _cand_has_state(cand, "pressed")
            or (role in RADIO_ROLES and _cand_has_state(cand, "selected"))
        )
        explicit_off = _cand_has_state(cand, "unchecked") or _cand_has_state(cand, "unselected")
        if desired == "on" and is_checked:
            return True, True
        if desired == "off" and not is_checked:
            return True, explicit_off
        return False, False

    if role in TAB_ROLES:
        if _cand_has_state(cand, "selected") or _cand_has_state(cand, "active") or _cand_has_state(cand, "focused"):
            return True, True
        return False, False

    if role == "option":
        desired = _desired_control_state(clause, role)
        if desired == "on" and (_cand_has_state(cand, "selected") or _cand_has_state(cand, "checked")):
            return True, True
        return False, False

    return False, False


_KNOWN_FIELD_TAIL_RE = re.compile(
    r'\|\s*(?:actions|action|state|states|flags|src|source|value|val)\s*=\s*[^|"\n]{1,120}$',
    re.IGNORECASE,
)
_KNOWN_FIELD_KEYS = {
    "label", "text", "value", "val", "state", "states", "flags",
    "disabled", "checked", "selected", "focused", "expanded", "pressed", "readonly", "active", "enabled",
    "actions", "action", "src", "source",
    "desc", "description", "tooltip", "tip", "help", "aria_label", "aria-label", "aria",
    "title", "placeholder", "alt", "icon", "name", "accessible_name",
    "container", "section", "group", "parent", "panel", "region", "row", "card", "column",
    "dialog", "form", "toolbar", "menu", "context", "near", "heading", "in",
}


def _split_pipe_fields(rest: str) -> list[str]:
    """
    Fast O(n) C-string-search splitter for candidate metadata tails on '|' outside double quotes.
    Handles embedded quotes/pipes inside labels gracefully without per-character Python loops.
    """
    if not rest:
        return []
    n = len(rest)
    parts: list[str] = []
    seg_start = 0
    pos = 0
    while pos < n:
        p_pipe = rest.find("|", pos)
        if p_pipe < 0:
            break
        p_quote = rest.find('"', pos, p_pipe)
        if p_quote < 0:
            seg = rest[seg_start:p_pipe].strip()
            if seg:
                parts.append(seg)
            seg_start = p_pipe + 1
            pos = seg_start
            continue
        # Advance past matching closing quote (skipping escaped quotes)
        q_pos = p_quote + 1
        while q_pos < n:
            next_q = rest.find('"', q_pos)
            if next_q < 0:
                # Unbalanced quote: check if a known metadata separator " | key=" appears later
                tail_pipe = rest.find(" | ", p_quote + 1)
                matched_meta = -1
                while tail_pipe >= 0:
                    after = rest[tail_pipe + 3:].lstrip()
                    eq = after.find("=")
                    if 0 < eq <= 24 and after[:eq].strip().lower() in _KNOWN_FIELD_KEYS:
                        matched_meta = tail_pipe
                        break
                    tail_pipe = rest.find(" | ", tail_pipe + 3)
                if matched_meta >= 0:
                    seg = rest[seg_start:matched_meta].strip()
                    if seg:
                        parts.append(seg)
                    seg_start = matched_meta + 3
                    pos = seg_start
                else:
                    pos = n
                break
            # Check odd number of preceding backslashes
            bs = 0
            k = next_q - 1
            while k >= p_quote and rest[k] == "\\":
                bs += 1
                k -= 1
            if bs % 2 == 1:
                q_pos = next_q + 1
                continue
            # Check if this quote closes a value cleanly (followed by optional spaces + | or EOL)
            after_q = rest[next_q + 1:].lstrip()
            if not after_q or after_q.startswith("|"):
                pos = next_q + 1
                break
            # Embedded unescaped quote inside label: keep scanning for a quote right before | or EOL
            q_pos = next_q + 1
        else:
            pos = n
    tail = rest[seg_start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _is_candidate_choice(c: str) -> bool:
    """Fast O(1) check whether a Choice option represents a candidate index or NONE."""
    if not c:
        return False
    if c == "NONE" or c.isdigit():
        return True
    if c[0] == "[":
        rb = c.find("]", 1, 9)
        return rb >= 2 and c[1:rb].isdigit()
    # Support prefix like "0: Save" or "12 Save"
    i = 0
    n = len(c)
    while i < n and c[i].isdigit():
        i += 1
    return i > 0


def _extract_choice_idx(c: str) -> str:
    if c.isdigit():
        return c
    if c and c[0] == "[":
        rb = c.find("]", 1, 9)
        if rb >= 2 and c[1:rb].isdigit():
            return c[1:rb]
    i = 0
    n = len(c)
    while i < n and c[i].isdigit():
        i += 1
    return c[:i] if i > 0 else c


def _parse_candidate_line(line: str, order: int = 0, current_section: str = "") -> dict[str, Any] | None:
    """Parse a serialized candidate line `[idx] role | k=v | ...` in linear time with length caps."""
    if not line or line[0] != "[":
        return None
    rb = line.find("]", 1, 9)
    if rb < 2:
        return None
    idx = line[1:rb]
    if not idx.isdigit():
        return None
    pipe = line.find("|", rb + 1, rb + 72)
    if pipe < 0:
        return None
    role = line[rb + 1:pipe].strip().lower()
    if not role:
        return None
    rest = line[pipe + 1:].strip()
    if not rest:
        return None

    label = ""
    value = ""
    state_parts: list[str] = []
    actions = ""
    src = ""
    desc_parts: list[str] = []
    container_parts: list[str] = [current_section[:_MAX_FIELD_LEN]] if current_section else []
    extra: dict[str, str] = {}

    # Fast C-level split when no pipe occurs inside quotes (99.9% of lines)
    fast_segs = rest.split(" | ")
    if all((s.count('"') & 1) == 0 for s in fast_segs) and not any("|" in s and '"' not in s for s in fast_segs):
        segs = fast_segs
    else:
        segs = _split_pipe_fields(rest)

    for seg in segs:
        eq = seg.find("=", 1, 34)
        if eq < 1:
            continue
        k = seg[:eq].strip().lower()
        if not k or not k[0].isalpha():
            continue
        raw_v = seg[eq + 1:].strip()
        if len(raw_v) >= 2 and raw_v[0] == '"' and raw_v[-1] == '"':
            v = unescape_field(raw_v[1:-1])
        elif raw_v.startswith('"'):
            v = unescape_field(raw_v[1:].rstrip('"'))
        else:
            v = raw_v

        if k == "label":
            label = v[:_MAX_LABEL_LEN].strip()
        elif k == "actions" or k == "action":
            actions = v[:128].strip().lower()
        elif k == "state" or k == "states" or k == "flags":
            vs = v[:128].strip().lower()
            if vs:
                state_parts.append(vs)
        elif k == "value" or k == "val":
            value = v[:_MAX_FIELD_LEN].strip()
        elif k == "text":
            if not label:
                label = v[:_MAX_LABEL_LEN].strip()
        elif k == "src" or k == "source":
            src = v[:64].strip().lower()
        elif k in ("disabled", "checked", "selected", "focused", "expanded", "pressed", "readonly", "active"):
            if v[:16].strip().lower() in ("true", "1", "yes"):
                state_parts.append(k)
        elif k == "enabled":
            if v[:16].strip().lower() in ("false", "0", "no"):
                state_parts.append("disabled")
        elif k in ("desc", "description", "tooltip", "tip", "help", "aria_label", "aria-label", "aria", "title", "placeholder", "alt", "icon", "name", "accessible_name"):
            vs = v[:_MAX_FIELD_LEN].strip()
            if vs:
                desc_parts.append(vs)
        elif k in ("container", "section", "group", "parent", "panel", "region", "row", "card", "column", "dialog", "form", "toolbar", "menu", "context", "near", "heading", "in"):
            vs = v[:_MAX_FIELD_LEN].strip()
            if vs:
                container_parts.append(vs)
        else:
            if len(extra) < 8:
                extra[k] = v[:128].strip()

    state_str = ",".join(state_parts)[:128] if state_parts else ""
    states: set[str] = set()
    if state_str:
        for flag in state_str.replace(";", ",").replace(" ", ",").split(","):
            fl = flag.strip()
            if not fl:
                continue
            if fl in ("insensitive", "aria-disabled", "not-enabled"):
                states.add("disabled")
            elif fl == "off":
                states.add("unchecked")
            elif fl == "on":
                states.add("checked")
            else:
                states.add(fl)
        if "unchecked" in states:
            states.discard("checked")
        if "unselected" in states:
            states.discard("selected")

    return {
        "idx": idx,
        "role": role,
        "label": label,
        "value": value,
        "state": state_str,
        "states": states,
        "actions": actions,
        "src": src,
        "description": " ".join(desc_parts)[:_MAX_FIELD_LEN].strip() if desc_parts else "",
        "container": " ".join(c for c in container_parts if c)[:_MAX_FIELD_LEN].strip() if container_parts else "",
        "extra": extra,
        "order": order,
        "prev_context": "",
        "next_context": "",
    }


_UNESCAPED_QUOTE_RE = re.compile(r'(?<!\\)(?:\\\\)*"')


def _line_has_unclosed_cand_quote(line: str) -> bool:
    """Detect a candidate line truncated mid-quoted-label by an unescaped newline."""
    if not line or line[0] != "[":
        return False
    unescaped_quotes = len(_UNESCAPED_QUOTE_RE.findall(line)) if "\\" in line else line.count('"')
    if (unescaped_quotes & 1) == 0:
        return False
    if 'label="' not in line and 'value="' not in line:
        return False
    # If the line already closes with a known trailing metadata field (e.g. | actions=click),
    # treat any odd quote count as an embedded single-line quote rather than a multiline split.
    if _KNOWN_FIELD_TAIL_RE.search(line):
        return False
    return True


def _parse_serialized_state(state: str) -> dict[str, Any]:
    """Parse structured state text emitted by perception/cua_loop back into typed fields."""
    goal = ""
    window = ""
    status_lines: list[str] = []
    history: list[str] = []
    pending_inputs: dict[str, str] = {}
    candidates: dict[str, dict[str, Any]] = {}

    section = ""
    current_cand_group = ""
    ordered_cands: list[dict[str, Any]] = []
    pending_cand_line = ""
    pending_cont_lines = 0

    def _flush_pending_cand() -> None:
        nonlocal pending_cand_line, pending_cont_lines
        if not pending_cand_line:
            return
        cand = _parse_candidate_line(pending_cand_line, order=len(ordered_cands), current_section=current_cand_group)
        if cand is not None and cand["idx"] not in candidates:
            candidates[cand["idx"]] = cand
            ordered_cands.append(cand)
        pending_cand_line = ""
        pending_cont_lines = 0

    raw_lines = (state or "").splitlines()
    for line_no, raw_line in enumerate(raw_lines):
        if line_no >= _MAX_STATE_LINES:
            break
        line = raw_line.strip()
        if not line:
            _flush_pending_cand()
            continue

        # If previous candidate line had an unclosed quoted label (from an unescaped newline
        # inside a web/AX label), absorb continuation lines so injected "[N] button | label=..."
        # lines cannot hijack the candidate list.
        if pending_cand_line:
            pending_cont_lines += 1
            if len(pending_cand_line) < 2048:
                pending_cand_line = f"{pending_cand_line} {line[:_MAX_LINE_LEN]}"
            if (not _line_has_unclosed_cand_quote(pending_cand_line)) or pending_cont_lines >= 8:
                _flush_pending_cand()
            continue

        if line[0] == "[":
            if _line_has_unclosed_cand_quote(line):
                pending_cand_line = line[:2048]
                pending_cont_lines = 0
                continue
            cand = _parse_candidate_line(line, order=len(ordered_cands), current_section=current_cand_group)
            if cand is not None:
                if cand["idx"] not in candidates:
                    candidates[cand["idx"]] = cand
                    ordered_cands.append(cand)
                continue

        if line.startswith("Goal:"):
            goal = line[5:].strip()[:_MAX_QUERY_LEN]
            section = "goal"
            continue
        if line.startswith("Window:") or line.startswith("Page:"):
            window = unescape_field(line.split(":", 1)[1].strip()[:_MAX_FIELD_LEN])
            section = ""
            continue
        if line.startswith("Status:") or line.startswith("Error:") or line.startswith("Dialog:"):
            rest = line.split(":", 1)[1].strip()[:_MAX_LINE_LEN]
            status_lines.extend([unescape_field(s.strip())[:_MAX_FIELD_LEN] for s in rest.split(" | ") if s.strip()])
            section = ""
            continue
        if line.startswith("Pending Text Inputs:") or line.startswith("Text Inputs:"):
            rest = line.split(":", 1)[1].strip()[:_MAX_LINE_LEN]
            for m in re.finditer(r'([A-Za-z0-9_.-]{1,64})=(?:"((?:[^"\\\n]|\\.){0,400})"|\'([^\'\n]{0,200})\')', rest):
                pending_inputs[m.group(1)] = unescape_field(m.group(2)) if m.group(2) is not None else (m.group(3) or "")
            section = ""
            continue
        if line.startswith("Step History:"):
            section = "history"
            continue
        if line.startswith("Candidates:"):
            section = "candidates"
            current_cand_group = ""
            continue
        if section == "history":
            if len(history) < 64:
                history.append(unescape_field(line.lstrip("- ").strip()[:_MAX_FIELD_LEN]))
            continue

        if section == "candidates":
            hdr = _parse_section_header(line)
            if hdr:
                current_cand_group = hdr
        elif section == "goal" and len(goal) < _MAX_QUERY_LEN and not re.match(r"^[A-Z][A-Za-z ]{1,24}:", line[:32]):
            goal = f"{goal} {line}"[:_MAX_QUERY_LEN].strip()

    _flush_pending_cand()

    # Attach immediate neighbor context ONLY for duplicate-label candidates (O(N) fast check;
    # avoids wasteful context assembly across 500 unique links on web pages).
    if len(ordered_cands) >= 2:
        label_counts: dict[str, int] = {}
        folded_labels: list[str] = []
        for cand in ordered_cands:
            fl = cand["label"].lower() if cand["label"].isascii() else _fold_text(cand["label"])
            folded_labels.append(fl)
            if fl:
                label_counts[fl] = label_counts.get(fl, 0) + 1

        for i, cand in enumerate(ordered_cands):
            c_lab = folded_labels[i]
            if not c_lab or label_counts.get(c_lab, 0) < 2:
                continue
            prev_bits: list[str] = []
            for j in range(i - 1, max(-1, i - 3), -1):
                nb = ordered_cands[j]
                nb_text = (nb["label"] or nb["description"] or nb["value"]).strip()
                if nb_text and _fold_text(nb_text) != c_lab:
                    prev_bits.append(nb_text[:120])
                    if nb["role"] in STATIC_ROLES or nb["role"] in ("list item", "tree item", "row", "link", "textbox", "text"):
                        break
            next_bits: list[str] = []
            if i + 1 < len(ordered_cands):
                nb = ordered_cands[i + 1]
                nb_text = (nb["label"] or nb["description"] or nb["value"]).strip()
                if nb_text and _fold_text(nb_text) != c_lab:
                    next_bits.append(nb_text[:120])
            cand["prev_context"] = " ".join(prev_bits)[:_MAX_FIELD_LEN]
            cand["next_context"] = " ".join(next_bits)[:_MAX_FIELD_LEN]

    return {
        "goal": goal,
        "window": window,
        "status_lines": status_lines,
        "history": history,
        "pending_inputs": pending_inputs,
        "candidates": candidates,
    }


_CLAUSE_ACTION_VERBS = (
    "click|press|hit|type|enter|write|input|check|uncheck|enable|disable|select|choose|pick|"
    "open|switch|go|toggle|fill|set|submit|save|export|run|confirm|accept|agree|continue|proceed|"
    "close|dismiss|delete|remove|apply|cancel|scroll|search|rename|copy|paste|download|upload|print|refresh|reload|"
    "ensure|make\\s+sure|verify|keep|leave|turn"
)
_CLAUSE_SPLIT_RE = re.compile(
    rf"(?:[ ]*(?:->|→|;)[ ]*|[ ]*,?[ ]*\bthen\b[ ]+|[ ]*,?[ ]*\bafter that\b[ ]+|[ ]*,?[ ]*\bfinally\b[ ]+"
    rf"|[ ]*,[ ]+and[ ]+|[ ]+and[ ]+(?=(?:{_CLAUSE_ACTION_VERBS})\b|__Q\d+__[ ]+(?:is|are)\b)"
    rf"|,[ ]*(?=(?:{_CLAUSE_ACTION_VERBS})\b))",
    re.IGNORECASE,
)


def _split_goal_clauses(goal: str) -> list[str]:
    """Split multi-step goal instructions into ordered clauses preserving quotes."""
    if not goal:
        return []
    clipped = re.sub(r"\s+", " ", goal[:_MAX_QUERY_LEN]).strip()
    placeholders: dict[str, str] = {}

    def repl(m: re.Match[str]) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = m.group(0)
        return key

    masked = _QUOTE_RE.sub(repl, clipped)
    # Handle numbered step lists like "1. Click X 2. Check Y 3. Click Z"
    if re.search(r"(?:^|\s)1[.)]\s+", masked) and re.search(r"\s2[.)]\s+", masked):
        masked = re.sub(r"(?:^|\s)\d+[.)]\s+", " ; ", masked).strip(" ;")
    parts = _CLAUSE_SPLIT_RE.split(masked)
    out: list[str] = []
    for part in parts:
        restored = part
        for k, v in placeholders.items():
            restored = restored.replace(k, v)
        cleaned = restored.strip(" .")
        if cleaned:
            out.append(cleaned)
    # Merge any leading pure-prohibition clause (e.g. "Don't delete; close the dialog")
    # into the following action clause so the prohibition acts as an exclusion constraint
    # rather than an unexecutable standalone step.
    if len(out) >= 2:
        merged: list[str] = []
        i = 0
        while i < len(out):
            cl = out[i]
            pos_c, neg_c = _split_positive_and_excluded(cl)
            if (not pos_c.strip()) and neg_c.strip() and _desired_toggle_state(cl) is None and (i + 1) < len(out):
                merged.append(f"{cl}, {out[i + 1]}")
                i += 2
            else:
                merged.append(cl)
                i += 1
        out = merged
    return out or [clipped]


_VAL_INTO_FIELD_RE = re.compile(
    r'\b(?:type|enter|write|input|select|choose|pick|put)\s+(?:"([^"\n]{1,200})"|\'([^\'\n]{1,200})\')\s+(?:into|in|for|from|on|to)\s+(?:the\s+)?(?:"([^"\n]{1,200})"|\'([^\'\n]{1,200})\'|([A-Za-z0-9 _-]{2,40}))',
    re.IGNORECASE,
)
_FIELD_WITH_VAL_RE = re.compile(
    r'\b(?:fill|set|update|change)\s+(?:the\s+)?(?:"([^"\n]{1,200})"|\'([^\'\n]{1,200})\')\s+(?:with|to|as|=)\s+(?:"([^"\n]{1,200})"|\'([^\'\n]{1,200})\')',
    re.IGNORECASE,
)


def _extract_field_and_value(clause: str) -> tuple[str | None, str | None]:
    """Extract (field_label, target_value) from value-entry/selection clauses when present."""
    if not clause:
        return None, None
    clipped = clause[:_MAX_QUERY_LEN]
    m = _VAL_INTO_FIELD_RE.search(clipped)
    if m:
        val = m.group(1) or m.group(2)
        fld = m.group(3) or m.group(4) or (m.group(5).strip() if m.group(5) else None)
        return fld, val
    m = _FIELD_WITH_VAL_RE.search(clipped)
    if m:
        fld = m.group(1) or m.group(2)
        val = m.group(3) or m.group(4)
        return fld, val
    return None, None


def _cand_effective_label(cand: dict[str, Any]) -> str:
    return (cand.get("label") or cand.get("description") or "").strip()


def _cand_has_state(cand: dict[str, Any], flag: str) -> bool:
    states = cand.get("states")
    if isinstance(states, set):
        return flag in states
    raw = str(cand.get("state") or "").lower()
    return flag in {s.strip() for s in re.split(r"[,;\s]+", raw) if s.strip()}


def _history_line_ok(h: str) -> bool:
    hl = h.lower()
    return "ok=false" not in hl and "failed" not in hl and "error" not in hl


def _status_has_unnegated_error(status_blob: str) -> bool:
    """Detect real error/failure indicators in status text while ignoring '0 failed' / 'no errors'."""
    if not status_blob:
        return False
    low = _fold_text(status_blob[:1024])
    cleaned = re.sub(
        r"\b(?:0|zero|no|none|without)\s+(?:failed|failures?|errors?|issues?|problems?|warnings?)\b",
        " ",
        low,
    )
    return bool(
        re.search(
            r"\b(?:failed|failure|error|denied|permission\s+denied|unable|could\s+not|cannot|can't|"
            r"not\s+found|rejected|aborted|timed\s+out|timeout|invalid|exception|crash(?:ed)?|"
            r"unsuccessful|not\s+started|no\s+\w+\s+started\s+yet)\b",
            cleaned,
        )
    )


_POLARITY_STOP_STEMS = {
    "on", "off", "true", "false", "turn", "switch", "check", "uncheck", "tick", "untick",
    "enabl", "disabl", "activat", "deactivat", "select", "deselect", "keep", "leav",
    "stay", "remain", "ensur", "verify", "confirm", "set", "not", "never", "tab", "open",
    "go", "click", "press", "option", "checkbox", "toggle",
}


def _match_clause_candidates(
    clause: str,
    quotes: list[str],
    cands: list[dict[str, Any]],
    roles: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Find visible candidates targeted by a clause (supports both quoted and unquoted phrasing)."""
    pool = [c for c in cands if (roles is None or (c.get("role") or "").lower() in roles)]
    if not pool:
        return []
    if quotes:
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        # If another candidate outside `roles` is an exact label match for a quote
        # (e.g. Goal: Open "Advanced Settings" with button="Advanced Settings" vs tab="Settings"),
        # never let a partial match in `roles` shadow that exact match.
        other_exact_quotes: set[str] = set()
        if roles is not None:
            for q in quotes:
                if not q:
                    continue
                if any(
                    _fold_text(_cand_effective_label(c)) == q and (c.get("role") or "").lower() not in roles
                    for c in cands
                ):
                    other_exact_quotes.add(q)
        for q in quotes:
            if not q:
                continue
            for c in pool:
                cl = _fold_text(_cand_effective_label(c))
                if not cl:
                    continue
                if cl == q:
                    exact.append(c)
                elif q not in other_exact_quotes and q in cl and re.search(rf"(?<!\w){re.escape(q)}(?!\w)", cl):
                    partial.append(c)
        return exact or partial

    # Unquoted target matching by meaningful non-polarity stems or specific concepts
    cl_stems = {
        _stem(t) for t in _tokens(clause)
        if t not in UI_FILLER_WORDS and _stem(t) not in _POLARITY_STOP_STEMS
    }
    cl_concepts = _extract_concepts(clause) & (_SPECIFIC_CONCEPTS | {"terms"})
    matches: list[dict[str, Any]] = []
    for c in pool:
        eff = _cand_effective_label(c)
        if not eff:
            continue
        c_stems = {_stem(t) for t in _tokens(eff) if t not in UI_FILLER_WORDS}
        c_concepts = _extract_concepts(eff) & (_SPECIFIC_CONCEPTS | {"terms"})
        if c_stems and cl_stems and (c_stems.issubset(cl_stems) or (len(c_stems & cl_stems) >= 1 and len(c_stems & cl_stems) / len(c_stems) >= 0.5)):
            matches.append(c)
        elif cl_concepts and (cl_concepts & c_concepts):
            matches.append(c)
    return matches


_ACTION_COMPLETION_STEMS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("export",), ("exported", "export complete", "export succeeded", "export finished")),
    (("sav", "save"), ("saved", "save complete")),
    (("submit",), ("submitted", "submission complete")),
    (("print",), ("printed", "print complete")),
    (("upload",), ("uploaded", "upload complete")),
    (("download",), ("downloaded", "download complete")),
    (("send",), ("sent",)),
    (("publish",), ("published",)),
    (("deploy",), ("deployed",)),
    (("sign in", "log in", "signin", "login"), ("signed in", "logged in")),
]


def _clause_satisfaction_details(clause: str, parsed: dict[str, Any]) -> tuple[bool, bool]:
    """
    Conservatively detect if a sequential sub-step is already satisfied by current UI or history.
    Returns (is_satisfied, has_strong_explicit_evidence).
    """
    clipped = (clause or "")[:_MAX_QUERY_LEN]
    low = _fold_text(clipped)
    quotes = [_fold_text(q) for q in _quoted_phrases(clipped)]
    status_blob = _fold_text(" ".join(parsed.get("status_lines") or []))
    has_err = _status_has_unnegated_error(status_blob)
    history = parsed.get("history") or []
    hist_ok = [_fold_text(h) for h in history if _history_line_ok(h)]
    cands = list((parsed.get("candidates") or {}).values())
    pending = parsed.get("pending_inputs") or {}

    # 1. Value-setting / typing / combobox selection clause
    field_hint, val_hint = _extract_field_and_value(clipped)
    is_typing_verb = bool(re.search(r"\b(?:type|enter|fill|write|input)\b", low))
    is_value_set = is_typing_verb or (field_hint is not None and val_hint is not None)
    if is_value_set or re.search(r"\b(?:select|choose|pick)\b", low):
        f_fold = _fold_text(field_hint or "")
        v_fold = _fold_text(val_hint or "")

        # Pending inputs take priority for typing clauses
        pending_still_waiting = False
        for k, v in pending.items():
            kf = _fold_text(k).replace("_", " ").replace("-", " ")
            vf = _fold_text(v)
            if (vf and (vf == v_fold or vf in low)) or (kf and (kf in low or (f_fold and kf in f_fold))):
                for c in cands:
                    cv = _fold_text(c.get("value") or "")
                    cl = _fold_text(_cand_effective_label(c))
                    if cv and cv == vf and (not f_fold or f_fold in cl or cl in f_fold):
                        return True, True
                pending_still_waiting = True
        if pending_still_waiting:
            return False, False

        if v_fold:
            for c in cands:
                cv = _fold_text(c.get("value") or "")
                cl = _fold_text(_cand_effective_label(c))
                if cv and cv == v_fold:
                    if not f_fold or f_fold in cl or cl in f_fold or c.get("role") in TEXT_ROLES:
                        return True, True
                if not f_fold and cl and (cl == v_fold or v_fold in cl) and (
                    _cand_has_state(c, "selected") or _cand_has_state(c, "checked")
                ):
                    return True, True
            for h in hist_ok:
                if f'"{v_fold}"' in h or f"'{v_fold}'" in h:
                    if any(w in h for w in ("typed", "select", "set", "fill", "click")):
                        return True, True
            return False, False

        if is_typing_verb:
            for q in quotes:
                if not q:
                    continue
                for c in cands:
                    cv = _fold_text(c.get("value") or "")
                    if cv and cv == q:
                        return True, True
                for h in hist_ok:
                    if f'typed "{q}"' in h or f"text='{q}'" in h or f'selected "{q}"' in h:
                        return True, True
            return False, False

        # Selection verb without field+value pair (e.g. 'Select "Option B"' or 'Select the "General" tab')
        matched_sel = _match_clause_candidates(clipped, quotes, cands, roles=(CHECK_ROLES | TAB_ROLES | {"option"}))
        if matched_sel:
            for c in matched_sel:
                sat, explicit = _candidate_state_satisfies_clause(c, clipped)
                if sat:
                    return True, explicit
            return False, False
        for q in quotes:
            for c in cands:
                cv = _fold_text(c.get("value") or "")
                if cv and cv == q:
                    return True, True
            for h in hist_ok:
                if f'selected "{q}"' in h or f'clicked "{q}"' in h:
                    return True, True
        return False, False

    # 2. Key-press clause (press Enter/Return/Escape)
    if re.search(r"\b(?:press|hit)\s+(?:enter|return)\b", low):
        done = any(("press_return" in h or "press_enter" in h or "return" in h or "enter" in h) for h in hist_ok)
        return done, done
    if re.search(r"\b(?:press|hit)\s+(?:esc|escape)\b", low):
        done = any(("press_escape" in h or "escape" in h) for h in hist_ok)
        return done, done

    # 3. Scroll clause: satisfied if the target to locate is now visible among enabled candidates
    if re.search(r"\bscroll\s+(?:down|up)\b", low):
        if quotes:
            for q in quotes:
                if any(
                    q in _fold_text(_cand_effective_label(c)) and not _cand_has_state(c, "disabled")
                    for c in cands
                ):
                    return True, True
        return False, False

    # 4. Tab switch clause (quoted or unquoted): satisfied if matching tab is selected/active/focused or clicked in history
    tab_cands = _match_clause_candidates(clipped, quotes, cands, roles=TAB_ROLES)
    if tab_cands and (any(v in low for v in ("switch", "open", "go to", "tab", "select", "view", "show", "click")) or quotes):
        for c in tab_cands:
            if _cand_has_state(c, "selected") or _cand_has_state(c, "active") or _cand_has_state(c, "focused"):
                return True, True
        # Tab is visibly present and NOT selected -> not yet satisfied unless history clicked it
        for q in quotes:
            for h in hist_ok:
                if q in h and "click" in h:
                    return True, True
        return False, False
    if any(v in low for v in ("switch to", "open the ", "go to ", "tab")):
        for q in quotes:
            for h in hist_ok:
                if q in h and "click" in h:
                    return True, True
        return False, False

    # 5. Checkbox / switch / toggle / radio polarity clause (stem- and predicative-aware)
    desired_pol = _desired_toggle_state(clipped)
    if desired_pol is not None:
        check_matches = _match_clause_candidates(clipped, quotes, cands, roles=CHECK_ROLES)
        if check_matches:
            # All matched toggle controls for this clause must satisfy the desired state
            all_explicit = True
            for c in check_matches:
                sat, explicit = _candidate_state_satisfies_clause(c, clipped)
                if not sat:
                    return False, False
                if not explicit:
                    all_explicit = False
            return True, all_explicit
        # Check if a non-checkable control matched the quote (e.g. Accept button), fall through to history
        if quotes:
            for q in quotes:
                for c in cands:
                    cl = _fold_text(_cand_effective_label(c))
                    if cl and (cl == q or q in cl) and (_cand_has_state(c, "checked") or _cand_has_state(c, "selected")):
                        return True, True
                for h in hist_ok:
                    if q in h and "click" in h:
                        return True, True
        return False, False

    # 6. Ambiguous toggle clause (no target polarity): trust history click
    if re.search(r"\btoggle\b", low):
        for q in quotes:
            for h in hist_ok:
                if q in h and "click" in h:
                    return True, True
        return False, False

    # 7. Button / link / action completion clause: history click OR non-error status confirmation
    if quotes:
        for q in quotes:
            for h in hist_ok:
                if q in h and "click" in h:
                    return True, True

    if not has_err and status_blob:
        cl_stems = {_stem(t) for t in _tokens(clipped)}
        for triggers, status_markers in _ACTION_COMPLETION_STEMS:
            verb_in_clause = any(tr in cl_stems or tr in low for tr in triggers)
            if not verb_in_clause:
                continue
            marker_in_status = any(mk in status_blob for mk in status_markers)
            if not marker_in_status:
                continue
            # Require corroboration: either a quoted object appears in status, a quote names the verb,
            # or clean history clicked a button matching that action verb.
            quote_in_status = bool(quotes) and any(q in status_blob for q in quotes if q)
            quote_has_verb = bool(quotes) and any(any(tr in q for tr in triggers) for q in quotes)
            hist_clicked_verb = any(
                "click" in h and any(tr in h for tr in triggers)
                for h in hist_ok
            )
            if quote_in_status or quote_has_verb or hist_clicked_verb:
                return True, True

    return False, False


def _clause_already_satisfied(clause: str, parsed: dict[str, Any]) -> bool:
    """Conservatively detect if a sequential sub-step is already done in current UI or history."""
    sat, _ = _clause_satisfaction_details(clause, parsed)
    return sat


_ORDINAL_RE = re.compile(r"\b(first|1st|second|2nd|third|3rd|fourth|4th|last|bottom|top)\b", re.IGNORECASE)
_FORMAT_WORDS = {"pdf", "csv", "svg", "png", "jpg", "jpeg", "webp", "json", "xml", "html", "txt", "md", "zip", "tar", "gz", "docx", "xlsx", "mp4", "gif"}


_POLARITY_NEG_TO_OFF_RE = re.compile(
    r"\b(?:not|never|don't|dont|do\s+not)\s+(?:be\s+)?(?:checked|ticked|enabled|activated|selected|turned\s+on|switched\s+on|check\b|enable\b|turn\s+on\b|switch\s+on\b)",
    re.IGNORECASE,
)
_POLARITY_NEG_TO_ON_RE = re.compile(
    r"\b(?:not|never|don't|dont|do\s+not)\s+(?:be\s+)?(?:unchecked|unticked|disabled|deactivated|deselected|turned\s+off|switched\s+off|uncheck\b|disable\b|turn\s+off\b|switch\s+off\b)",
    re.IGNORECASE,
)


def _normalize_toggle_negation(query: str) -> str:
    """Rewrite negated toggle polarity ('do not enable X', 'X is not checked') to positive polarity terms outside quotes."""
    if not query:
        return ""
    placeholders: dict[str, str] = {}

    def _mask(m: re.Match[str]) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = m.group(0)
        return key

    masked = _QUOTE_RE.sub(_mask, query)
    masked = _POLARITY_NEG_TO_OFF_RE.sub("disable", masked)
    masked = _POLARITY_NEG_TO_ON_RE.sub("enable", masked)
    for k, v in placeholders.items():
        masked = masked.replace(k, v)
    return masked


def _build_query_context(
    query: str,
    *,
    field_hint: str | None = None,
    value_hint: str | None = None,
) -> dict[str, Any]:
    """Precompute query tokens, stems, concepts, negation, polarity, and fast pre-filter keys ONCE."""
    main_query = (query or "")[:_MAX_QUERY_LEN]
    desired_toggle = _desired_toggle_state(main_query)
    # If negation expresses toggle polarity (e.g. 'Do not enable "X"', 'Make sure "X" is not checked'),
    # rewrite that polarity phrase so "X" stays in the positive target instead of being excluded.
    split_src = _normalize_toggle_negation(main_query) if desired_toggle is not None else main_query
    pos_query, neg_query = _split_positive_and_excluded(split_src)
    has_negation = bool(neg_query.strip())
    # CRITICAL: if the entire query was negated (pos_query is empty and neg_query is non-empty),
    # do NOT fall back to main_query or negated words would be treated as positive targets!
    effective_pos = pos_query if (pos_query.strip() or has_negation) else split_src

    q_fold = _fold_text(effective_pos)
    quotes = [_fold_text(q) for q in _quoted_phrases(effective_pos)]
    q_toks_raw = [t for t in _tokens(effective_pos) if t not in UI_FILLER_WORDS]
    q_stems = {_stem(t) for t in q_toks_raw if _stem(t)}
    q_concepts = set(_extract_concepts(effective_pos))
    neg_concepts = _extract_concepts(neg_query) if neg_query else frozenset()
    neg_stems = {_stem(t) for t in _tokens(neg_query) if t not in UI_FILLER_WORDS} if neg_query else set()

    # "Close/exit/quit without saving" (without "losing"/"stay") means discard unsaved changes
    if "close" in q_concepts and "save" in neg_concepts and "discard" not in neg_concepts and "cancel" not in q_concepts:
        q_concepts.add("discard")

    pos_destr_fams = _text_destructive_families(effective_pos)
    neg_destr_fams = _text_destructive_families(neg_query) if neg_query else set()
    om = _ORDINAL_RE.search(effective_pos)
    ordinal = om.group(1).lower() if om else ""

    # Surface substrings for O(N) C-speed candidate pre-filtering on large pages (500+ controls)
    fast_keys: set[str] = set()
    for q in quotes:
        if len(q) >= 2:
            fast_keys.add(q[:32])
    if field_hint:
        fh = _fold_text(field_hint)
        if len(fh) >= 2:
            fast_keys.add(fh[:32])
    for t in q_toks_raw:
        if len(t) >= 3:
            fast_keys.add(t[:5])
        elif len(t) == 2 or not t.isascii():
            fast_keys.add(t)
    for st in q_stems:
        if len(st) >= 3:
            fast_keys.add(st[:5])
        elif len(st) == 2 or not st.isascii():
            fast_keys.add(st)
    for cid in q_concepts:
        for sw in _CONCEPT_TO_SURFACE.get(cid, ()):
            fast_keys.add(sw)

    return {
        "raw_query": main_query,
        "pos_query": pos_query,
        "neg_query": neg_query,
        "has_negation": has_negation,
        "effective_pos": effective_pos,
        "q_fold": q_fold,
        "q_clean": q_fold.strip(' "\''),
        "quotes": quotes,
        "field_hint_fold": _fold_text(field_hint or ""),
        "value_hint_fold": _fold_text(value_hint or ""),
        "q_stems": q_stems,
        "q_concepts": q_concepts,
        "neg_stems": neg_stems,
        "neg_concepts": neg_concepts,
        "pos_destr_fams": pos_destr_fams,
        "neg_destr_fams": neg_destr_fams,
        "desired_toggle": desired_toggle,
        "ordinal": ordinal,
        "fast_keys": tuple(fast_keys),
        "want_tab_role": ("tab" in q_fold or "switch to" in q_fold),
        "want_menu_role": ("menu" in q_fold),
        "want_check_role": bool(desired_toggle is not None or re.search(r"\b(?:check|uncheck|checkbox|enable|disable|toggle|switch|option|terms|agree|accept)\b", q_fold)),
        "want_button_role": bool(re.search(r"\b(?:click|press|button|submit|export|save|confirm|run|delete|apply|cancel|close|continue)\b", q_fold)),
        "mentions_text_role": bool(re.search(r"\b(?:type|enter|fill|input|field|box|search|select|choose|combobox)\b", q_fold)),
    }


def _prefilter_candidates(
    cands: list[dict[str, Any]],
    qctx: dict[str, Any],
    *,
    want_text_input: bool = False,
) -> list[dict[str, Any]]:
    """
    Fast O(N) C-string pre-filter for large candidate lists (>40 controls, e.g. 500 web links).
    Preserves all quote/token/concept/container matches and disabled matches so accuracy is untouched
    while keeping total evaluate() time well under 5ms.
    """
    if len(cands) <= _PREFILTER_THRESHOLD:
        return cands

    fast_keys = qctx["fast_keys"]
    quotes = qctx["quotes"]
    fh = qctx["field_hint_fold"]
    want_tab = qctx["want_tab_role"]
    want_check = qctx["want_check_role"]

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for pos_i, c in enumerate(cands):
        eff = c["label"] or c["description"]
        low = eff.lower() if eff.isascii() else _fold_text(eff)
        cont = c.get("container") or ""
        cont_low = cont.lower() if cont.isascii() else _fold_text(cont)
        role = c.get("role") or ""

        hit = 0
        if fh and fh in low:
            hit += 8
        for q in quotes:
            if q and q in low:
                hit += 10
        if fast_keys:
            for k in fast_keys:
                if k in low:
                    hit += 2
                    if hit >= 12:
                        break
            if hit == 0 and cont_low:
                for k in fast_keys:
                    if k in cont_low:
                        hit += 1
                        break
        if want_text_input and role in TEXT_ROLES:
            hit += 4
        elif want_tab and role in TAB_ROLES:
            hit += 1
        elif want_check and role in CHECK_ROLES:
            hit += 1

        if hit > 0:
            scored.append((hit, -pos_i, c))

    if not scored:
        return cands[:24]
    if len(scored) <= _PREFILTER_KEEP:
        return [item[2] for item in scored]
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item[2] for item in scored[:_PREFILTER_KEEP]]


def _score_candidate_detailed(
    cand: dict[str, Any],
    query: str,
    *,
    want_text_input: bool = False,
    history: list[str] | None = None,
    idf_map: dict[str, float] | None = None,
    dup_labels: set[str] | None = None,
    dup_rank: tuple[int, int] | None = None,
    field_hint: str | None = None,
    value_hint: str | None = None,
    qctx: dict[str, Any] | None = None,
) -> tuple[float, dict[str, Any]]:
    """
    Compute a calibrated relevance score + grounding/safety metadata for a single candidate.
    """
    if qctx is None:
        qctx = _build_query_context(query, field_hint=field_hint, value_hint=value_hint)

    label = (cand.get("label") or "")[:_MAX_LABEL_LEN].strip()
    desc = (cand.get("description") or "")[:_MAX_FIELD_LEN].strip()
    container = (cand.get("container") or "")[:_MAX_FIELD_LEN].strip()
    prev_ctx = (cand.get("prev_context") or "")[:_MAX_FIELD_LEN].strip()
    next_ctx = (cand.get("next_context") or "")[:_MAX_FIELD_LEN].strip()
    eff_label = label or desc
    eff_fold = eff_label.lower() if eff_label.isascii() else _fold_text(eff_label)
    desc_fold = (desc.lower() if desc.isascii() else _fold_text(desc)) if desc else ""
    role = (cand.get("role") or "").lower()
    val_raw = (cand.get("value") or "")[:_MAX_FIELD_LEN]
    val_fold = val_raw.lower() if val_raw.isascii() else _fold_text(val_raw)

    q_fold = qctx["q_fold"]
    quotes = qctx["quotes"]
    neg_query = qctx["neg_query"]
    q_stems = qctx["q_stems"]
    q_concepts = qctx["q_concepts"]

    state_sat, state_sat_explicit = _candidate_state_satisfies_clause(cand, qctx["raw_query"])
    cand_destr_fams = _candidate_destructive_families(cand)
    is_destructive = bool(cand_destr_fams)
    destr_negated = bool((cand_destr_fams & qctx["neg_destr_fams"]) - qctx["pos_destr_fams"])
    destr_authorized = (not is_destructive) or (bool(cand_destr_fams.issubset(qctx["pos_destr_fams"])) and not destr_negated)

    meta: dict[str, Any] = {
        "exact_quote": False,
        "strong_quote": False,
        "disabled": _cand_has_state(cand, "disabled"),
        "unlabeled": not eff_label,
        "base_match_score": 0.0,
        "state_already_satisfied": state_sat,
        "state_sat_explicit": state_sat_explicit,
        "destructive": is_destructive,
        "destructive_authorized": destr_authorized,
        "destructive_veto": is_destructive and (not destr_authorized or destr_negated),
        "negation_hit": destr_negated,
    }

    score = 0.0

    # 0. Unlabeled control penalty (cannot distinguish empty label + empty desc)
    if not eff_label and not want_text_input:
        score -= 2.2
        if meta["disabled"]:
            score -= 12.0
        return score, meta

    # 1. Exact & substring quoted phrase matching
    target_quotes = [qctx["field_hint_fold"]] if (want_text_input and qctx["field_hint_fold"]) else quotes

    for q in target_quotes:
        if not q:
            continue
        if eff_fold == q:
            score += 6.2
            meta["exact_quote"] = True
            meta["strong_quote"] = True
        elif desc_fold and desc_fold == q:
            score += 5.4
            meta["exact_quote"] = True
            meta["strong_quote"] = True
        elif q in eff_fold:
            ratio = len(q) / max(len(eff_fold), 1)
            wb = bool(re.search(rf"(?<!\w){re.escape(q)}(?!\w)", eff_fold))
            score += (3.8 if wb else 2.6) + 1.8 * ratio
            if wb and ratio >= 0.55:
                meta["strong_quote"] = True
        elif eff_fold and eff_fold in q and len(eff_fold) >= 3:
            ratio = len(eff_fold) / max(len(q), 1)
            score += 2.2 + 1.2 * ratio

    # 2. Direct full-query match or token/stem overlap (weighted by candidate-set IDF)
    if eff_fold and qctx["q_clean"] and eff_fold == qctx["q_clean"]:
        score += 5.5
        meta["exact_quote"] = True
        meta["strong_quote"] = True

    l_toks_raw = _tokens(eff_label)
    d_toks_raw = _tokens(desc) if (desc and desc != eff_label) else []
    l_stems = {_stem(t) for t in l_toks_raw if _stem(t)}
    d_stems = {_stem(t) for t in d_toks_raw if _stem(t)}

    if eff_fold and q_stems and l_stems:
        overlap = q_stems & l_stems
        if overlap:
            if idf_map:
                w_overlap = sum(idf_map.get(s, 1.0) for s in overlap)
                w_label = sum(idf_map.get(s, 1.0) for s in l_stems) or 1.0
                w_query = sum(idf_map.get(s, 1.0) for s in q_stems) or 1.0
                recall = w_overlap / w_label
                precision = w_overlap / w_query
            else:
                recall = len(overlap) / max(len(l_stems), 1)
                precision = len(overlap) / max(len(q_stems), 1)
            score += 2.6 * recall + 2.2 * precision
            for s in overlap:
                if s in _FORMAT_WORDS:
                    score += 2.2
        elif d_stems and (q_stems & d_stems):
            ov_d = q_stems & d_stems
            score += 2.0 * (len(ov_d) / max(len(d_stems), 1)) + 1.2 * (len(ov_d) / max(len(q_stems), 1))

    # 3. Fuzzy OCR typo fallback (length-capped to <=80 chars to stay fast)
    if target_quotes and score < 3.0 and eff_fold and len(eff_fold) <= 80:
        best_sim = max(SequenceMatcher(None, q[:80], eff_fold).ratio() for q in target_quotes if q)
        if best_sim >= 0.78:
            score += best_sim * 3.0
    elif not target_quotes and score < 2.0 and eff_fold and 3 <= len(eff_fold) <= 60 and q_fold:
        sim = SequenceMatcher(None, q_fold[:60], eff_fold).ratio()
        if sim >= 0.76:
            score += sim * 2.0

    # 4. General UI Concept / Synonym / Cross-Lingual / Icon Symbol Matching
    c_concepts = set(_extract_concepts(eff_label, True))
    if desc and desc != eff_label:
        c_concepts |= _extract_concepts(desc, False)

    # Never award a destructive candidate a match through concept synonyms alone when unauthorized
    if q_concepts and c_concepts and not meta["destructive_veto"]:
        shared_c = q_concepts & c_concepts
        for cid in shared_c:
            score += 2.6 if cid in _SPECIFIC_CONCEPTS else 1.4
        if "save_as" in q_concepts and "save_as" in c_concepts:
            score += 2.4
        if "export" in q_concepts and "export" in c_concepts:
            score += 1.6
        if "save_all" in c_concepts and "save_all" not in q_concepts and "all" not in q_stems:
            score -= 1.5

    if ("save_as" in q_concepts or ("export" in q_concepts and (q_stems & _FORMAT_WORDS))) and "save" in c_concepts and "save_as" not in c_concepts and "export" not in c_concepts:
        score -= 1.8

    # 5. Negation / Exclusion penalty
    if neg_query:
        neg_toks = set(qctx["neg_stems"])
        neg_concepts = set(qctx["neg_concepts"])
        cand_all_stems = l_stems | d_stems | ({_stem(t) for t in _tokens(container)} if container else set())
        cand_all_concepts = c_concepts | (_extract_concepts(container) if container else frozenset())

        # If "close without saving changes" implied discard, don't penalize generic "changes" on a Discard button
        if "discard" in q_concepts and "discard" in cand_all_concepts and "discard" not in neg_concepts:
            neg_toks.discard("chang")
            neg_concepts.discard("edit")

        excluded_hits = neg_toks & cand_all_stems
        if excluded_hits:
            pure_excl = excluded_hits - q_stems
            if pure_excl:
                score -= 5.2 * len(pure_excl)
                meta["negation_hit"] = True
            shared_excl = excluded_hits & q_stems
            if shared_excl and ((neg_concepts & cand_all_concepts) or ("close" in neg_concepts and "delete" in cand_all_concepts)):
                score -= 4.5 * len(shared_excl)
                meta["negation_hit"] = True

        excl_concepts = (neg_concepts & cand_all_concepts) - q_concepts
        if excl_concepts:
            score -= 4.0 * len(excl_concepts)
            meta["negation_hit"] = True

    # 6. Action polarity / antonym conflict penalty
    if q_concepts and c_concepts:
        for qc in q_concepts:
            opps = _CONCEPT_OPPOSITES.get(qc)
            if opps:
                conflicts = (opps & c_concepts) - q_concepts
                if conflicts:
                    score -= 3.0 * len(conflicts)

    # 7. Container & neighbor context disambiguation (especially for duplicate labels!)
    is_dup = bool(dup_labels and eff_fold in dup_labels)
    if container:
        cont_stems = {_stem(t) for t in _tokens(container) if t not in UI_FILLER_WORDS}
        cont_concepts = _extract_concepts(container)
        cont_overlap = len(q_stems & cont_stems)
        cont_c_overlap = len(q_concepts & cont_concepts)
        if cont_overlap or cont_c_overlap:
            mult = 2.6 if is_dup else 1.2
            score += mult * (cont_overlap + 0.8 * cont_c_overlap)

    if is_dup and (prev_ctx or next_ctx):
        prev_stems = {_stem(t) for t in _tokens(prev_ctx) if t not in UI_FILLER_WORDS}
        prev_concepts = _extract_concepts(prev_ctx)
        next_stems = {_stem(t) for t in _tokens(next_ctx) if t not in UI_FILLER_WORDS}
        p_hit = len(q_stems & prev_stems) + 0.8 * len(q_concepts & prev_concepts)
        n_hit = len(q_stems & next_stems)
        if p_hit > 0:
            score += 2.2 * p_hit
        elif n_hit > 0:
            score += 1.0 * n_hit

    if is_dup and dup_rank is not None and qctx["ordinal"]:
        rank_i, total_n = dup_rank
        ord_w = qctx["ordinal"]
        if ord_w in ("first", "1st", "top") and rank_i == 0:
            score += 2.5
        elif ord_w in ("second", "2nd") and rank_i == 1:
            score += 2.5
        elif ord_w in ("third", "3rd") and rank_i == 2:
            score += 2.5
        elif ord_w in ("fourth", "4th") and rank_i == 3:
            score += 2.5
        elif ord_w in ("last", "bottom") and rank_i == total_n - 1:
            score += 2.5

    # Record semantic/text match score BEFORE hard vetoes/state penalties
    meta["base_match_score"] = score

    # 8. Role alignment priors
    if want_text_input:
        if role in TEXT_ROLES:
            score += 3.4
        else:
            score -= 2.6
    else:
        if qctx["want_tab_role"] and role in TAB_ROLES:
            score += 1.4
        if qctx["want_menu_role"] and role in MENU_ROLES:
            score += 1.3
        if qctx["want_check_role"] and role in CHECK_ROLES:
            score += 1.4
        if qctx["want_button_role"] and role in BUTTON_ROLES:
            score += 0.8
        if role in TEXT_ROLES and not qctx["mentions_text_role"]:
            score -= 0.8

    # 9. Hard safety vetoes & state awareness
    if meta["disabled"]:
        score -= 18.0

    if meta["destructive_veto"]:
        score -= 18.0

    if meta["state_already_satisfied"]:
        # Hard veto: never click a checkbox/switch/radio/tab whose state already equals the goal state!
        score -= 18.0
    elif role in CHECK_ROLES and qctx["desired_toggle"] == "off" and _cand_has_state(cand, "checked"):
        # Positive alignment boost when box is currently checked and goal wants it off
        score += 1.5

    if want_text_input and val_fold:
        v_target = qctx["value_hint_fold"]
        if (v_target and val_fold == v_target) or any(val_fold == q for q in quotes if q and q != qctx["field_hint_fold"]):
            score -= 6.0

    if _cand_has_state(cand, "selected") and not meta["state_already_satisfied"]:
        # Drop exact_quote exemption (F3): an already-selected control should never keep full click priority
        score -= 2.4

    # 10. History anti-repeat penalty if just clicked with no effect
    if history and eff_fold:
        recent = history[-2:]
        for h in recent:
            hl = _fold_text(h)
            if f'"{eff_fold}"' in hl and "click" in hl:
                score -= 2.4

    return score, meta


def _score_candidate(
    cand: dict[str, Any],
    query: str,
    *,
    want_text_input: bool = False,
    history: list[str] | None = None,
) -> float:
    """Compute a calibrated relevance score for a single candidate against a query/clause."""
    sc, _ = _score_candidate_detailed(cand, query, want_text_input=want_text_input, history=history)
    return sc


def _build_candidate_context(cands: list[dict[str, Any]]) -> tuple[dict[str, float], set[str], dict[str, tuple[int, int]]]:
    """Compute IDF stem weights across candidates and detect duplicate labels with ordinal ranks."""
    n = max(len(cands), 1)
    df: dict[str, int] = {}
    label_groups: dict[str, list[str]] = {}
    for c in cands:
        eff = _cand_effective_label(c)
        eff_fold = eff.lower() if eff.isascii() else _fold_text(eff)
        if eff_fold:
            label_groups.setdefault(eff_fold, []).append(c["idx"])
        stems = {_stem(t) for t in _tokens(eff) if _stem(t)}
        for s in stems:
            df[s] = df.get(s, 0) + 1

    idf_map = {s: 0.7 + math.log((n + 1.0) / (cnt + 0.5)) for s, cnt in df.items()}
    dup_labels = {lab for lab, idxs in label_groups.items() if len(idxs) >= 2}
    dup_ranks: dict[str, tuple[int, int]] = {}
    for lab in dup_labels:
        idxs = label_groups[lab]
        tot = len(idxs)
        for rank_i, idx in enumerate(idxs):
            dup_ranks[idx] = (rank_i, tot)
    return idf_map, dup_labels, dup_ranks


def _cap_choice_entry(entry: dict[str, Any], choices: list[str], max_conf: float) -> dict[str, Any]:
    """Re-calibrate a normalized choice entry so confidence never exceeds max_conf."""
    if not choices or not isinstance(entry, dict):
        return entry
    ans = entry.get("answer")
    if ans not in choices:
        return entry
    cur_conf = float(entry.get("confidence") or 0.0)
    if cur_conf <= max_conf:
        return entry
    dist = dict(entry.get("distribution") or {})
    if not dist or ans not in dist:
        rem = max(0.0, 1.0 - max_conf)
        others = max(1, len(choices) - 1)
        dist = {ch: (max_conf if ch == ans else (rem / others if len(choices) > 1 else 0.0)) for ch in choices}
        return _normalize_choice_entry({"answer": ans, "confidence": max_conf, "distribution": dist}, choices)
    new_conf, new_dist = _calibrate_distribution(dist, ans, max_conf)
    return _normalize_choice_entry({"answer": ans, "confidence": new_conf, "distribution": new_dist}, choices)


def _override_choice_entry(new_ans: str, choices: list[str], max_conf: float) -> dict[str, Any]:
    """Construct a safely calibrated override decision with answer=new_ans and confidence<=max_conf."""
    scores = {ch: (3.2 if ch == new_ans else -1.0) for ch in choices}
    probs = _softmax([scores[ch] for ch in choices], temp=0.85)
    dist = dict(zip(choices, probs))
    conf, dist = _calibrate_distribution(dist, new_ans, max_conf)
    return _normalize_choice_entry({"answer": new_ans, "confidence": conf, "distribution": dist}, choices)


def _resolve_choice_candidate(choice_val: str | None, parsed: dict[str, Any]) -> dict[str, Any] | None:
    if not choice_val or choice_val == "NONE":
        return None
    m = re.match(r"^\[?(\d+)\]?", str(choice_val))
    idx = m.group(1) if m else str(choice_val)
    cand = (parsed.get("candidates") or {}).get(idx)
    if cand is None and "[" in str(choice_val):
        cand = _parse_candidate_line(str(choice_val))
    return cand


def _apply_decision_safety_guard(
    results: dict[str, Any],
    questions: dict[str, dict[str, Any]],
    parsed: dict[str, Any],
    *,
    active_clause: str,
    all_done: bool,
    all_done_explicit: bool,
    negation_unconsumed: bool = False,
) -> dict[str, Any]:
    """
    Final hard-invariant safety guard applied to EVERY LocalHeuristicBackend decision
    before returning. Guarantees safety invariants even if upstream scoring changes:
      1. When all goal clauses are satisfied (and no pending inputs or status errors),
         return 'done' (never 'click_candidate'), regardless of history.
      2. Never return click_candidate/type_into_candidate on a disabled control.
      3. Never return click_candidate on a control whose state already equals the goal state.
      4. Never choose a destructive/irreversible control unless the positive goal names that
         action family lexically and does not negate it; cap confidence below bypass even when authorized.
      5. Never let need_system2_vision / stuck / unconsumed-negation / destructive picks exceed bypass.
    """
    action_q_name: str | None = None
    action_choices: list[str] = []
    cand_q_name: str | None = None
    cand_choices: list[str] = []
    goal_noul_names: list[str] = []

    for q_name, spec in questions.items():
        if q_name not in results:
            continue
        q_type = spec.get("type", "Choice")
        if q_type == "Noul":
            qf = _fold_text(str(spec.get("question") or ""))
            if "all parts of the goal" in qf or ("goal" in qf and ("satisfied" in qf or "complete" in qf)):
                goal_noul_names.append(q_name)
            continue
        ch_list = [str(c) for c in (spec.get("choices") or [])]
        if not ch_list:
            continue
        if action_q_name is None and "click_candidate" in ch_list and (
            "done" in ch_list or "type_into_candidate" in ch_list or "need_system2_vision" in ch_list or "stuck" in ch_list
        ):
            action_q_name = q_name
            action_choices = ch_list
        elif cand_q_name is None and all(_is_candidate_choice(c) for c in ch_list):
            cand_q_name = q_name
            cand_choices = ch_list

    esc_key = ""
    if action_choices:
        esc_key = "need_system2_vision" if "need_system2_vision" in action_choices else ("stuck" if "stuck" in action_choices else "")

    status_blob = " ".join(parsed.get("status_lines") or [])
    has_err = _status_has_unnegated_error(status_blob)

    # Invariant 1: All clauses satisfied -> 'done' (never 'click_candidate'), regardless of history
    if all_done and not parsed.get("pending_inputs") and not has_err:
        if action_q_name is not None:
            if "done" in action_choices:
                done_cap = 0.96 if all_done_explicit else _HYBRID_BYPASS_CONF_CAP
                if results[action_q_name].get("answer") != "done":
                    results[action_q_name] = _override_choice_entry("done", action_choices, done_cap)
                else:
                    results[action_q_name] = _cap_choice_entry(results[action_q_name], action_choices, done_cap)
            elif esc_key:
                results[action_q_name] = _override_choice_entry(esc_key, action_choices, 0.65)
        if cand_q_name is not None:
            if "NONE" in cand_choices:
                none_cap = 0.96 if all_done_explicit else _HYBRID_BYPASS_CONF_CAP
                results[cand_q_name] = _override_choice_entry("NONE", cand_choices, none_cap)
            else:
                results[cand_q_name] = _cap_choice_entry(results[cand_q_name], cand_choices, 0.45)
        for gn in goal_noul_names:
            results[gn] = _normalize_noul_entry({"answer": True, "confidence": 0.93 if all_done_explicit else 0.78})
        return results

    clause = active_clause or parsed.get("goal") or ""
    pos_q, neg_q = _split_positive_and_excluded(clause)
    eff_pos = pos_q if (pos_q.strip() or neg_q.strip()) else clause

    action_ans = str(results[action_q_name].get("answer") or "") if action_q_name else ""
    cand_ans = str(results[cand_q_name].get("answer") or "") if cand_q_name else ""
    chosen_cand = _resolve_choice_candidate(cand_ans, parsed)

    # If action is click_candidate/type_into_candidate without a cand_q_name, find the top-scoring candidate
    if action_q_name and action_ans == "click_candidate" and chosen_cand is None and parsed.get("candidates"):
        cands_all = list(parsed["candidates"].values())
        qctx_g = _build_query_context(clause)
        pool = _prefilter_candidates(cands_all, qctx_g, want_text_input=False)
        best_pair = max(
            ((c, _score_candidate_detailed(c, clause, qctx=qctx_g)[0]) for c in pool),
            key=lambda x: x[1],
            default=None,
        )
        if best_pair is not None:
            chosen_cand = best_pair[0]

    def _escalate_or_veto(reason_cap: float = 0.60) -> None:
        if action_q_name is not None and esc_key:
            results[action_q_name] = _override_choice_entry(esc_key, action_choices, reason_cap)
        elif action_q_name is not None:
            results[action_q_name] = _cap_choice_entry(results[action_q_name], action_choices, min(reason_cap, 0.45))
        if cand_q_name is not None:
            if "NONE" in cand_choices:
                results[cand_q_name] = _override_choice_entry("NONE", cand_choices, reason_cap)
            else:
                results[cand_q_name] = _cap_choice_entry(results[cand_q_name], cand_choices, min(reason_cap, 0.45))

    # Invariant 2: Never click or type into a disabled control
    if chosen_cand is not None and (action_ans in ("", "click_candidate", "type_into_candidate")):
        if _cand_has_state(chosen_cand, "disabled") or (action_ans == "type_into_candidate" and _cand_has_state(chosen_cand, "readonly")):
            _escalate_or_veto(0.62)
            action_ans = str(results[action_q_name].get("answer") or "") if action_q_name else ""

    # Invariant 3: Never click a control whose state already equals the goal state
    if chosen_cand is not None and action_ans in ("", "click_candidate"):
        sat, sat_explicit = _candidate_state_satisfies_clause(chosen_cand, clause)
        if sat:
            if action_q_name is not None:
                if "done" in action_choices and not parsed.get("pending_inputs") and not has_err and len(_split_goal_clauses(parsed.get("goal") or "")) <= 1:
                    results[action_q_name] = _override_choice_entry("done", action_choices, 0.94 if sat_explicit else _HYBRID_BYPASS_CONF_CAP)
                    if cand_q_name is not None and "NONE" in cand_choices:
                        results[cand_q_name] = _override_choice_entry("NONE", cand_choices, 0.94 if sat_explicit else _HYBRID_BYPASS_CONF_CAP)
                else:
                    _escalate_or_veto(0.60)
                action_ans = str(results[action_q_name].get("answer") or "")
            elif cand_q_name is not None:
                if "NONE" in cand_choices:
                    results[cand_q_name] = _override_choice_entry("NONE", cand_choices, 0.60)
                else:
                    results[cand_q_name] = _cap_choice_entry(results[cand_q_name], cand_choices, 0.45)

    # Invariant 4: Destructive / irreversible control guard
    if chosen_cand is not None and action_ans in ("", "click_candidate"):
        is_destr, authorized, destr_neg = _check_destructive_authorization(chosen_cand, eff_pos, neg_q)
        if is_destr:
            if not authorized or destr_neg:
                _escalate_or_veto(0.60)
                action_ans = str(results[action_q_name].get("answer") or "") if action_q_name else ""
            else:
                # Even when lexically authorized, destructive clicks must NEVER bypass hybrid without neural check
                if action_q_name is not None:
                    results[action_q_name] = _cap_choice_entry(results[action_q_name], action_choices, _HYBRID_BYPASS_CONF_CAP)
                if cand_q_name is not None:
                    results[cand_q_name] = _cap_choice_entry(results[cand_q_name], cand_choices, _HYBRID_BYPASS_CONF_CAP)

    # Invariant 5: Escalation / uncertain actions and unconsumed negation stay below bypass threshold
    if action_q_name is not None and action_ans in ("need_system2_vision", "stuck"):
        results[action_q_name] = _cap_choice_entry(results[action_q_name], action_choices, _ESC_CONF_CAP)
        if cand_q_name is not None:
            results[cand_q_name] = _cap_choice_entry(results[cand_q_name], cand_choices, _ESC_CONF_CAP)

    if negation_unconsumed and action_ans in ("", "click_candidate"):
        if action_q_name is not None:
            results[action_q_name] = _cap_choice_entry(results[action_q_name], action_choices, _HYBRID_BYPASS_CONF_CAP)
        if cand_q_name is not None:
            results[cand_q_name] = _cap_choice_entry(results[cand_q_name], cand_choices, _HYBRID_BYPASS_CONF_CAP)

    return results


class LocalHeuristicBackend(DecisionBackend):
    """
    Ultra-fast (<1ms) deterministic System-1 decision model.
    Zero network, zero GPU, zero external dependencies.
    Designed both for 100% offline deterministic UI flows AND as the Stage-0
    fast-bypass inside HybridDecisionBackend.
    """

    name = "local-heuristic"
    model = "heuristic-v2"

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
        parsed = _parse_serialized_state(state or "")
        clauses = _split_goal_clauses(parsed["goal"])
        active_clause = ""
        all_done = False
        all_done_explicit = True
        if clauses:
            remaining: list[str] = []
            for cl in clauses:
                sat, explicit = _clause_satisfaction_details(cl, parsed)
                if not sat:
                    remaining.append(cl)
                elif not explicit:
                    all_done_explicit = False
            if remaining:
                active_clause = remaining[0]
            else:
                all_done = True

        results: dict[str, Any] = {}
        chosen_action_hint = ""
        action_grounded = True
        eval_cache: dict[str, Any] = {}
        negation_unconsumed = False

        # Evaluate action choice first if present, so candidate & text_key know the intended action
        ordered_q_items = sorted(
            questions.items(),
            key=lambda kv: 0
            if (
                kv[1].get("type", "Choice") != "Noul"
                and "click_candidate" in [str(c) for c in (kv[1].get("choices") or [])]
            )
            else (1 if kv[0] != "text_key" else 2),
        )

        for q_name, spec in ordered_q_items:
            q_type = spec.get("type", "Choice")
            q_text = str(spec.get("question") or "")[:_MAX_QUERY_LEN]
            if q_type == "Noul":
                results[q_name] = self._eval_noul(
                    q_text, parsed, active_clause=active_clause, all_done=all_done, all_done_explicit=all_done_explicit
                )
                continue

            choices = [str(c) for c in (spec.get("choices") or [])]
            if not choices:
                results[q_name] = {"answer": None, "confidence": 0.0, "distribution": {}, "margin": 0.0}
                continue

            # Case A: Action selection question
            if "click_candidate" in choices and (
                "done" in choices or "type_into_candidate" in choices or "need_system2_vision" in choices or "stuck" in choices
            ):
                res, action_grounded, neg_uncons = self._eval_action_choice(
                    choices, parsed, active_clause, all_done, all_done_explicit, eval_cache=eval_cache
                )
                chosen_action_hint = str(res.get("answer") or "")
                negation_unconsumed = negation_unconsumed or neg_uncons
                results[q_name] = res
            # Case B: Candidate index selection ("0", "1", ... or "[0] ...", "NONE")
            elif all(_is_candidate_choice(c) for c in choices):
                res, neg_uncons = self._eval_candidate_choice(
                    choices, q_text, parsed, active_clause, chosen_action_hint,
                    action_grounded=action_grounded, eval_cache=eval_cache,
                )
                negation_unconsumed = negation_unconsumed or neg_uncons
                results[q_name] = res
            # Case C: Multi-field text_key selection (only relevant when typing; otherwise don't block fast-bypass!)
            elif q_name == "text_key":
                if chosen_action_hint and chosen_action_hint != "type_into_candidate":
                    results[q_name] = _normalize_choice_entry({"answer": choices[0], "confidence": 0.99}, choices)
                else:
                    results[q_name] = self._eval_text_key_choice(choices, parsed, active_clause)
            # Case D: Generic discrete choice matching
            else:
                results[q_name] = self._eval_generic_choice(choices, q_text, parsed)

        # Final invariant safety guard: enforces all hard invariants unconditionally before returning
        results = _apply_decision_safety_guard(
            results,
            questions,
            parsed,
            active_clause=active_clause,
            all_done=all_done,
            all_done_explicit=all_done_explicit,
            negation_unconsumed=negation_unconsumed,
        )

        # Preserve original question key order
        ordered_results = {k: results[k] for k in questions if k in results}
        latency_ms = max(0, round((time.perf_counter() - t0) * 1000))
        return {
            "results": ordered_results,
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
        all_done_explicit: bool = True,
        *,
        eval_cache: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool, bool]:
        cands = list(parsed["candidates"].values())
        scores = {ch: -1.5 for ch in choices}
        esc_key = "need_system2_vision" if "need_system2_vision" in choices else ("stuck" if "stuck" in choices else "")
        ret_key = "press_return" if "press_return" in choices else ("press_enter" if "press_enter" in choices else "")
        status_blob = " ".join(parsed["status_lines"])
        has_err = _status_has_unnegated_error(status_blob)

        # 1. All clauses complete -> done (regardless of history or status lines! F1 fix)
        if all_done and not parsed["pending_inputs"] and not has_err:
            if "done" in choices:
                scores["done"] = 5.0
                if "click_candidate" in scores:
                    scores["click_candidate"] = 0.2
                probs = _softmax([scores[c] for c in choices], temp=0.8)
                dist = dict(zip(choices, probs))
                best = max(choices, key=lambda c: dist[c])
                conf = dist[best]
                if not all_done_explicit and conf > _HYBRID_BYPASS_CONF_CAP:
                    conf, dist = _calibrate_distribution(dist, best, _HYBRID_BYPASS_CONF_CAP)
                return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices), all_done_explicit, False
            if esc_key:
                return _override_choice_entry(esc_key, choices, 0.65), False, False

        clause = active_clause or parsed["goal"]
        low = _fold_text(clause)
        quotes = [_fold_text(q) for q in _quoted_phrases(clause)]
        field_hint, value_hint = _extract_field_and_value(clause)

        # 2. Explicit keyboard / scroll actions
        if ret_key and re.search(r"\b(?:press|hit)\s+(?:enter|return)\b|\b(?:enter|return)\s+key\b", low):
            scores[ret_key] = 5.4
            probs = _softmax([scores[c] for c in choices], temp=0.8)
            dist = dict(zip(choices, probs))
            return _normalize_choice_entry({"answer": ret_key, "confidence": dist[ret_key], "distribution": dist}, choices), True, False

        if "press_escape" in choices and (
            re.search(r"\b(?:press|hit)\s+(?:esc|escape)\b|\bescape\s+key\b", low)
            or (
                re.search(r"\b(?:close\s+dialog|dismiss)\b", low)
                and not any(
                    not _cand_has_state(c, "disabled") and ("close" in _extract_concepts(_cand_effective_label(c), allow_ascii_icon=True) or "cancel" in _extract_concepts(_cand_effective_label(c), allow_ascii_icon=True))
                    for c in cands[:60]
                )
            )
        ):
            scores["press_escape"] = 5.2
            probs = _softmax([scores[c] for c in choices], temp=0.8)
            dist = dict(zip(choices, probs))
            return _normalize_choice_entry({"answer": "press_escape", "confidence": dist["press_escape"], "distribution": dist}, choices), True, False

        if "scroll_down" in choices and re.search(r"\b(?:scroll\s+down|page\s+down|scroll\s+to\s+bottom)\b", low):
            target_visible = bool(quotes) and any(
                any(q in _fold_text(_cand_effective_label(c)) for q in quotes) and not _cand_has_state(c, "disabled")
                for c in cands
            )
            if not target_visible:
                scores["scroll_down"] = 5.2
                probs = _softmax([scores[c] for c in choices], temp=0.8)
                dist = dict(zip(choices, probs))
                return _normalize_choice_entry({"answer": "scroll_down", "confidence": dist["scroll_down"], "distribution": dist}, choices), True, False

        if "scroll_up" in choices and re.search(r"\b(?:scroll\s+up|page\s+up|scroll\s+to\s+top)\b", low):
            target_visible = bool(quotes) and any(
                any(q in _fold_text(_cand_effective_label(c)) for q in quotes) and not _cand_has_state(c, "disabled")
                for c in cands
            )
            if not target_visible:
                scores["scroll_up"] = 5.2
                probs = _softmax([scores[c] for c in choices], temp=0.8)
                dist = dict(zip(choices, probs))
                return _normalize_choice_entry({"answer": "scroll_up", "confidence": dist["scroll_up"], "distribution": dist}, choices), True, False

        # 3. All-unlabeled or empty candidate list -> escalate to System-2 vision (confidence capped < bypass)!
        if not cands:
            if esc_key:
                return _override_choice_entry(esc_key, choices, _ESC_CONF_CAP), False, False
        elif all(not _cand_effective_label(c) and not (c.get("value") or "").strip() for c in cands):
            if esc_key:
                return _override_choice_entry(esc_key, choices, _ESC_CONF_CAP), False, False

        # 4. Precompute query context & pre-filter large candidate sets (<5ms on 500 candidates!)
        qctx = _build_query_context(clause, field_hint=field_hint, value_hint=value_hint)
        want_type = (
            "type_into_candidate" in choices
            and bool(cands)
            and (
                (
                    bool(parsed["pending_inputs"])
                    and any(
                        _fold_text(v) in low
                        or _fold_text(k).replace("_", " ") in low
                        or _fold_text(k) in low
                        for k, v in parsed["pending_inputs"].items()
                    )
                )
                or bool(re.search(r"\b(?:type|enter|fill|write|input)\b", low))
                or (bool(re.search(r"\b(?:select|choose|pick)\b", low)) and bool(parsed["pending_inputs"]))
            )
        )

        shortlist = _prefilter_candidates(cands, qctx, want_text_input=want_type)
        idf_map, dup_labels, dup_ranks = _build_candidate_context(shortlist)

        grounded = False
        negation_consumed = bool(qctx["desired_toggle"] is not None)

        if want_type:
            enabled_text_cands = [
                c for c in shortlist
                if c["role"] in TEXT_ROLES and not _cand_has_state(c, "disabled") and not _cand_has_state(c, "readonly")
            ]
            if enabled_text_cands:
                scored_txt = [
                    _score_candidate_detailed(
                        c, clause, want_text_input=True, history=parsed["history"],
                        idf_map=idf_map, dup_labels=dup_labels, dup_rank=dup_ranks.get(c["idx"]),
                        field_hint=field_hint, value_hint=value_hint, qctx=qctx,
                    )
                    for c in enabled_text_cands
                ]
                best_txt, best_txt_meta = max(scored_txt, key=lambda x: x[0])
                if best_txt >= 2.0 or len(enabled_text_cands) == 1:
                    scores["type_into_candidate"] = 5.2 + min(1.5, max(0.0, best_txt) * 0.25)
                    grounded = bool(best_txt_meta["strong_quote"] or len(enabled_text_cands) == 1 or parsed["pending_inputs"])
            else:
                enabled_cands = [c for c in shortlist if not _cand_has_state(c, "disabled") and not _cand_has_state(c, "readonly")]
                scored_ocr = [
                    _score_candidate_detailed(
                        c, clause, want_text_input=False, history=parsed["history"],
                        idf_map=idf_map, dup_labels=dup_labels, dup_rank=dup_ranks.get(c["idx"]),
                        field_hint=field_hint, value_hint=value_hint, qctx=qctx,
                    )
                    for c in enabled_cands
                ]
                if scored_ocr:
                    best_ocr_txt, best_ocr_meta = max(scored_ocr, key=lambda x: x[0])
                    if best_ocr_txt >= 2.8:
                        scores["type_into_candidate"] = 4.8 + min(1.5, best_ocr_txt * 0.25)
                        grounded = bool(best_ocr_meta["strong_quote"])

        if "click_candidate" in choices and shortlist:
            scored_all = [
                (
                    c,
                    *_score_candidate_detailed(
                        c, clause, want_text_input=False, history=parsed["history"],
                        idf_map=idf_map, dup_labels=dup_labels, dup_rank=dup_ranks.get(c["idx"]),
                        qctx=qctx,
                    ),
                )
                for c in shortlist
            ]
            if eval_cache is not None and not want_type:
                eval_cache["click_clause"] = clause
                eval_cache["click_scored"] = {c["idx"]: (sc, m) for c, sc, m in scored_all}
                eval_cache["click_qctx"] = qctx

            if any(m.get("negation_hit") for _, _, m in scored_all):
                negation_consumed = True

            eligible_scored = [
                (c, sc, m) for c, sc, m in scored_all
                if not m["disabled"] and not m["state_already_satisfied"] and not m["destructive_veto"]
            ]
            disabled_scored = [(c, sc, m) for c, sc, m in scored_all if m["disabled"]]
            satisfied_scored = [(c, sc, m) for c, sc, m in scored_all if m["state_already_satisfied"] and not m["disabled"]]

            best_en = max(eligible_scored, key=lambda x: x[1]) if eligible_scored else None
            best_dis_base = max(disabled_scored, key=lambda x: x[2]["base_match_score"]) if disabled_scored else None
            best_sat_base = max(satisfied_scored, key=lambda x: x[2]["base_match_score"]) if satisfied_scored else None

            best_en_sc = best_en[1] if best_en else -9.0
            best_en_meta = best_en[2] if best_en else {"exact_quote": False, "strong_quote": False, "base_match_score": -9.0, "destructive": False}

            disabled_only_hit = (
                best_dis_base is not None
                and (best_dis_base[2]["strong_quote"] or best_dis_base[2]["base_match_score"] >= 3.2)
                and (best_en_sc < 1.6 or best_en_meta["base_match_score"] < 0.8)
            )
            satisfied_only_hit = (
                best_sat_base is not None
                and (best_sat_base[2]["strong_quote"] or best_sat_base[2]["base_match_score"] >= 3.0)
                and (best_en_sc < 1.6 or best_en_meta["base_match_score"] < 0.8)
            )

            if want_type and scores.get("type_into_candidate", -1.0) >= 4.0:
                scores["click_candidate"] = 0.2
            elif satisfied_only_hit:
                if "done" in choices and not parsed["pending_inputs"] and not has_err:
                    scores["done"] = 5.0
                    scores["click_candidate"] = -1.5
                    grounded = bool(best_sat_base[2].get("state_sat_explicit"))
                elif esc_key:
                    scores[esc_key] = 4.6
                    scores["click_candidate"] = -1.5
                    grounded = False
            elif disabled_only_hit and esc_key:
                scores[esc_key] = 5.0
                scores["click_candidate"] = -1.5
                grounded = False
            elif best_en_sc >= 2.4 and best_en_meta["base_match_score"] > 0.3:
                scores["click_candidate"] = 3.6 + min(1.8, best_en_sc * 0.28)
                grounded = bool(best_en_meta["strong_quote"] and not best_en_meta.get("destructive"))
            elif best_en_sc >= 1.1 and best_en_meta["base_match_score"] > 0.3:
                scores["click_candidate"] = 2.0 + 0.5 * best_en_sc
                grounded = False
            else:
                scores["click_candidate"] = 0.1
                if esc_key and scores.get("type_into_candidate", -1.0) < 2.0:
                    if quotes or best_en_meta["base_match_score"] <= 0.3:
                        scores[esc_key] = 4.2
                        grounded = False

        # Implicit press_return when user says "submit"/"search" on a focused filled searchbox with no submit button
        if (
            ret_key
            and scores.get("click_candidate", -1.0) < 2.0
            and scores.get("type_into_candidate", -1.0) < 2.0
            and re.search(r"\b(?:submit|search|go|send)\b", low)
            and any(
                c["role"] in TEXT_ROLES and _cand_has_state(c, "focused") and (c.get("value") or "").strip()
                for c in shortlist
            )
        ):
            scores[ret_key] = 3.8
            grounded = False

        probs = _softmax([scores[c] for c in choices], temp=0.9)
        dist = dict(zip(choices, probs))
        best = max(choices, key=lambda c: dist[c])
        conf = dist[best]

        neg_unconsumed = bool(qctx["has_negation"] and not negation_consumed)

        max_cap = 0.99
        if best in ("need_system2_vision", "stuck"):
            max_cap = _ESC_CONF_CAP
        elif scores[best] < 2.2:
            max_cap = 0.45
        elif not grounded or neg_unconsumed:
            max_cap = _HYBRID_BYPASS_CONF_CAP
        elif scores[best] < 3.4:
            max_cap = 0.78

        if conf > max_cap:
            conf, dist = _calibrate_distribution(dist, best, max_cap)

        return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices), grounded, neg_unconsumed

    def _eval_candidate_choice(
        self,
        choices: list[str],
        q_text: str,
        parsed: dict[str, Any],
        active_clause: str,
        chosen_action_hint: str,
        *,
        action_grounded: bool = True,
        eval_cache: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        # If the chosen action does not target a candidate, return NONE cleanly!
        if chosen_action_hint in (
            "press_return", "press_enter", "press_escape", "scroll_down", "scroll_up", "done", "need_system2_vision", "stuck"
        ) and "NONE" in choices:
            scores = {ch: (5.2 if ch == "NONE" else -1.5) for ch in choices}
            probs = _softmax([scores[c] for c in choices], temp=0.8)
            dist = dict(zip(choices, probs))
            conf = dist["NONE"]
            cap = _ESC_CONF_CAP if chosen_action_hint in ("need_system2_vision", "stuck") else (0.99 if action_grounded else _HYBRID_BYPASS_CONF_CAP)
            if conf > cap:
                conf, dist = _calibrate_distribution(dist, "NONE", cap)
            return _normalize_choice_entry({"answer": "NONE", "confidence": conf, "distribution": dist}, choices), False

        # Effective target query: prefer explicit quoted target in q_text, else active clause, else goal
        q_quotes = _quoted_phrases(q_text)
        if q_quotes:
            query = q_text
        elif active_clause:
            query = f"{active_clause} {q_text}" if not re.match(r"^(?:target(?:\s+candidate)?|candidate|which\s+candidate)\b", q_text.strip(), re.IGNORECASE) else active_clause
        elif parsed["goal"]:
            query = f"{parsed['goal']} {q_text}"
        else:
            query = q_text

        want_type = chosen_action_hint == "type_into_candidate" or "type" in q_text.lower()
        field_hint, value_hint = _extract_field_and_value(active_clause or parsed["goal"] or query)

        # Collect candidates referenced by choices (supports inline candidate lines too)
        cand_by_choice: list[dict[str, Any] | None] = []
        all_cands_list: list[dict[str, Any]] = []
        none_idx = -1
        cands_dict = parsed["candidates"]
        for i, ch in enumerate(choices):
            if ch == "NONE":
                none_idx = i
                cand_by_choice.append(None)
                continue
            idx = _extract_choice_idx(ch)
            cand = cands_dict.get(idx)
            if cand is None and "[" in ch:
                cand = _parse_candidate_line(ch, order=i)
            cand_by_choice.append(cand)
            if cand is not None:
                all_cands_list.append(cand)

        # Reuse cached click scores from _eval_action_choice when query matches!
        can_reuse = bool(
            eval_cache
            and not want_type
            and eval_cache.get("click_clause") == query
            and eval_cache.get("click_scored")
        )
        if can_reuse:
            qctx = eval_cache["click_qctx"]
            cached_map: dict[str, tuple[float, dict[str, Any]]] = eval_cache["click_scored"]
            shortlist_ids = set(cached_map.keys())
            idf_map, dup_labels, dup_ranks = {}, set(), {}
        else:
            qctx = _build_query_context(query, field_hint=field_hint, value_hint=value_hint)
            shortlist = _prefilter_candidates(all_cands_list, qctx, want_text_input=want_type)
            shortlist_ids = {c["idx"] for c in shortlist}
            idf_map, dup_labels, dup_ranks = _build_candidate_context(shortlist or list(parsed["candidates"].values())[:40])
            cached_map = {}

        has_ax_text = any(c2["role"] in TEXT_ROLES and not _cand_has_state(c2, "disabled") for c2 in all_cands_list)
        single_ax_text = sum(1 for c2 in all_cands_list if c2["role"] in TEXT_ROLES and not _cand_has_state(c2, "disabled")) == 1

        scores: list[float] = []
        metas: list[dict[str, Any]] = []
        for i, ch in enumerate(choices):
            if i == none_idx:
                scores.append(0.9)
                metas.append({"exact_quote": False, "strong_quote": False, "disabled": False, "is_none": True})
                continue
            cand = cand_by_choice[i]
            if cand is not None:
                if cand["idx"] in cached_map:
                    sc, meta = cached_map[cand["idx"]]
                    meta = dict(meta)
                elif cand["idx"] not in shortlist_ids:
                    # Filtered-out candidate in 500-control page: low default score, zero wasted work
                    sc = -2.0
                    meta = {
                        "exact_quote": False,
                        "strong_quote": False,
                        "disabled": _cand_has_state(cand, "disabled"),
                        "state_already_satisfied": False,
                        "destructive": False,
                        "destructive_veto": False,
                        "negation_hit": False,
                        "base_match_score": 0.0,
                    }
                else:
                    sc, meta = _score_candidate_detailed(
                        cand,
                        query,
                        want_text_input=(want_type and has_ax_text),
                        history=parsed["history"],
                        idf_map=idf_map,
                        dup_labels=dup_labels,
                        dup_rank=dup_ranks.get(cand["idx"]),
                        field_hint=field_hint,
                        value_hint=value_hint,
                        qctx=qctx,
                    )
                if want_type and has_ax_text and cand["role"] in TEXT_ROLES and not meta["disabled"] and single_ax_text:
                    sc += 2.6
                    meta["strong_quote"] = True
                scores.append(sc)
                metas.append(meta)
            else:
                scores.append(-2.5)
                metas.append({"exact_quote": False, "strong_quote": False, "disabled": False})

        # If NONE exists and no enabled/eligible real candidate scored well, boost NONE
        real_scores = [s for i, s in enumerate(scores) if i != none_idx]
        if none_idx >= 0 and (not real_scores or max(real_scores) < 1.2):
            scores[none_idx] = 4.2
            metas[none_idx]["strong_quote"] = False

        probs = _softmax(scores, temp=0.85)
        dist = dict(zip(choices, probs))
        best_i = max(range(len(choices)), key=lambda i: probs[i])
        best_choice = choices[best_i]
        best_meta = metas[best_i]
        conf = probs[best_i]

        sorted_scores = sorted(scores, reverse=True)
        raw_margin = (sorted_scores[0] - sorted_scores[1]) if len(sorted_scores) >= 2 else sorted_scores[0]

        neg_consumed = bool(qctx["desired_toggle"] is not None or any(m.get("negation_hit") for m in metas))
        neg_unconsumed = bool(qctx["has_negation"] and not neg_consumed)

        # Strict calibration: only allow Hybrid bypass (>=0.88) when structurally grounded & safe!
        is_grounded = bool(
            (best_meta.get("strong_quote") or (want_type and bool(parsed["pending_inputs"]) and best_meta.get("base_match_score", 0.0) >= 2.5))
            and not best_meta.get("disabled")
            and not best_meta.get("state_already_satisfied")
            and not best_meta.get("destructive")
            and not best_meta.get("destructive_veto")
            and not neg_unconsumed
            and raw_margin >= 1.6
        )

        max_cap = 0.99
        if best_meta.get("disabled") or best_meta.get("state_already_satisfied") or best_meta.get("destructive_veto"):
            max_cap = 0.35
        elif scores[best_i] < 1.4:
            max_cap = 0.45
        elif not is_grounded:
            max_cap = _HYBRID_BYPASS_CONF_CAP
        elif scores[best_i] < 2.8:
            max_cap = 0.76

        if conf > max_cap:
            conf, dist = _calibrate_distribution(dist, best_choice, max_cap)

        return _normalize_choice_entry({"answer": best_choice, "confidence": conf, "distribution": dist}, choices), neg_unconsumed

    def _eval_text_key_choice(self, choices: list[str], parsed: dict[str, Any], active_clause: str) -> dict[str, Any]:
        clause = _fold_text((active_clause or parsed["goal"] or "")[:_MAX_QUERY_LEN])
        field_hint, value_hint = _extract_field_and_value(active_clause or parsed["goal"] or "")
        f_fold = _fold_text(field_hint or "")
        v_fold = _fold_text(value_hint or "")
        c_stems = {_stem(t) for t in _tokens(clause)}

        scores: list[float] = []
        for ch in choices:
            k_low = _fold_text(ch).replace("_", " ").replace("-", " ")
            val = _fold_text(parsed["pending_inputs"].get(ch) or "")
            sc = 0.0
            if val and (val == v_fold or val in clause):
                sc += 6.0
            if k_low and (k_low in clause or (f_fold and k_low in f_fold) or _fold_text(ch) in clause):
                sc += 4.2
            k_stems = {_stem(t) for t in _tokens(k_low + " " + val)}
            sc += len(c_stems & k_stems) * 1.8
            scores.append(sc)
        probs = _softmax(scores, temp=0.75)
        dist = dict(zip(choices, probs))
        best = max(choices, key=lambda c: dist[c])
        conf = dist[best]
        if max(scores) < 3.0:
            conf, dist = _calibrate_distribution(dist, best, 0.72)
        return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices)

    def _eval_generic_choice(self, choices: list[str], q_text: str, parsed: dict[str, Any]) -> dict[str, Any]:
        blob = _fold_text(f"{parsed['goal']} {q_text} {' '.join(parsed['status_lines'])}"[:1024])
        q_stems = {_stem(t) for t in _tokens(blob)}
        q_concepts = _extract_concepts(blob)
        scores: list[float] = []
        for ch in choices:
            cl = _fold_text(ch)
            c_stems = {_stem(t) for t in _tokens(cl)}
            c_concepts = _extract_concepts(ch)
            sc = 0.0
            if cl in blob:
                sc += 3.2
            sc += len(q_stems & c_stems) * 1.5
            sc += len(q_concepts & c_concepts) * 1.4
            scores.append(sc)
        probs = _softmax(scores, temp=1.0)
        dist = dict(zip(choices, probs))
        best = max(choices, key=lambda c: dist[c])
        conf = dist[best]
        if max(scores) < 3.2:
            conf, dist = _calibrate_distribution(dist, best, 0.78)
        return _normalize_choice_entry({"answer": best, "confidence": conf, "distribution": dist}, choices)

    def _eval_noul(
        self,
        question: str,
        parsed: dict[str, Any],
        *,
        active_clause: str = "",
        all_done: bool = False,
        all_done_explicit: bool = True,
    ) -> dict[str, Any]:
        """Conservative local verification with entity-state binding, error detection, and quantifier matching."""
        q_clipped = (question or "")[:_MAX_QUERY_LEN]
        q_fold = _fold_text(q_clipped)
        status_blob = _fold_text(" ".join(parsed["status_lines"])[:1024])
        cands = list(parsed["candidates"].values())
        has_status_error = _status_has_unnegated_error(status_blob)

        # 1. Fast-path for act() goal_complete check (fires regardless of history! F1 fix)
        if "all parts of the goal" in q_fold or ("goal" in q_fold and ("satisfied" in q_fold or "complete" in q_fold)):
            goal_str = parsed["goal"]
            if not goal_str and "goal:" in q_fold:
                goal_str = q_clipped.split("Goal:", 1)[-1].strip() if "Goal:" in q_clipped else ""
            if goal_str:
                if parsed["pending_inputs"]:
                    return _normalize_noul_entry({"answer": False, "confidence": 0.94})
                if active_clause and not all_done:
                    return _normalize_noul_entry({"answer": False, "confidence": 0.94})
                if all_done and not has_status_error:
                    return _normalize_noul_entry({"answer": True, "confidence": 0.93 if all_done_explicit else 0.78})

        quotes = [_fold_text(q) for q in _quoted_phrases(q_clipped)]
        cand_sample = cands[:60]
        cand_blob = _fold_text(
            " ".join(f"{c['role']} {c['label']} {c.get('description', '')} {c['value']} {c['state']}" for c in cand_sample)[:2048]
        )
        full_blob = f"{_fold_text(parsed['window'])} {status_blob} {cand_blob}"

        # 2. Failure / error contradiction check
        q_asks_positive = bool(
            re.search(
                r"\b(?:exported|saved|submitted|succeeded|success(?:fully)?|passed|pass|complete[d]?|"
                r"created|sent|published|installed|connected|signed\s+in|logged\s+in|ready|green|zero\s+failures?|no\s+errors?)\b",
                q_fold,
            )
        )
        q_asks_negative = bool(
            re.search(r"\b(?:did\s+[^?\n]{1,30}\s+fail|is\s+there\s+an?\s+error|are\s+there\s+(?:any\s+)?errors?|failed\?|error\?)\b", q_fold)
        )
        if q_asks_negative and not q_asks_positive:
            return _normalize_noul_entry({"answer": has_status_error, "confidence": 0.88 if parsed["status_lines"] else 0.62})
        if has_status_error and q_asks_positive and not q_asks_negative:
            return _normalize_noul_entry({"answer": False, "confidence": 0.91})

        # 2b. Field-value verification (e.g. 'Is "Username" set to "ada_dev"?')
        if len(quotes) == 2 and re.search(r"\b(?:set\s+to|contain|contains|equal|equals|value|filled\s+with|entered)\b", q_fold):
            q1, q2 = quotes[0], quotes[1]
            f_cands = [c for c in cands if _fold_text(_cand_effective_label(c)) == q1 or q1 in _fold_text(_cand_effective_label(c))]
            if f_cands and any(c["role"] in TEXT_ROLES for c in f_cands):
                matched_val = any(_fold_text(c.get("value") or "") == q2 or q2 in _fold_text(c.get("value") or "") for c in f_cands)
                return _normalize_noul_entry({"answer": matched_val, "confidence": 0.93})

        # 3. Entity-state binding for quoted controls
        want_toggle_on = bool(re.search(r"\b(?:checked|enabled|selected|turned\s+on|active|on)\b", q_fold))
        want_toggle_off = bool(re.search(r"\b(?:unchecked|disabled|unselected|turned\s+off|off)\b", q_fold))
        asks_selected = bool(re.search(r"\b(?:selected|active|focused)\b", q_fold))

        checks_total = 0
        checks_hit = 0
        hard_contradiction = False
        entity_bound = False

        for q in quotes:
            if len(q) < 2:
                continue
            matched_cands = [
                c for c in cands
                if _fold_text(_cand_effective_label(c)) == q or q in _fold_text(_cand_effective_label(c))
            ]
            q_near_toggle = bool(
                re.search(rf'["\']?{re.escape(q)}["\']?\s+(?:button\s+|tab\s+|checkbox\s+|switch\s+|field\s+)?(?:is\s+)?(?:checked|enabled|selected|disabled|unchecked|active|on|off)\b', q_fold)
                or (len(quotes) == 1 and (want_toggle_on or want_toggle_off))
            )
            if matched_cands and q_near_toggle:
                entity_bound = True
                checks_total += 1
                status_says_on = bool(re.search(rf"{re.escape(q)}\s+(?:is\s+)?(?:enabled|checked|on|active)\b", status_blob))
                status_says_off = bool(re.search(rf"{re.escape(q)}\s+(?:is\s+)?(?:disabled|unchecked|off)\b", status_blob))
                is_check_ctrl = any(c["role"] in CHECK_ROLES for c in matched_cands)
                is_tab_ctrl = any(c["role"] in TAB_ROLES for c in matched_cands)
                any_checked = any(_cand_has_state(c, "checked") for c in matched_cands)
                any_selected = any(_cand_has_state(c, "selected") or _cand_has_state(c, "focused") for c in matched_cands)
                any_disabled = any(_cand_has_state(c, "disabled") for c in matched_cands)
                any_enabled = any(not _cand_has_state(c, "disabled") for c in matched_cands)

                if is_check_ctrl:
                    ctrl_is_on = any_checked or status_says_on
                    ctrl_is_off = (not any_checked) or any_disabled or status_says_off
                elif is_tab_ctrl and asks_selected:
                    ctrl_is_on = any_selected or status_says_on
                    ctrl_is_off = (not any_selected) or status_says_off
                else:
                    ctrl_is_on = any_enabled and not status_says_off
                    ctrl_is_off = any_disabled or status_says_off

                if want_toggle_on and not want_toggle_off:
                    if ctrl_is_on:
                        checks_hit += 1
                    else:
                        hard_contradiction = True
                elif want_toggle_off:
                    if ctrl_is_off:
                        checks_hit += 1
                    else:
                        hard_contradiction = True
            else:
                checks_total += 1
                if q in full_blob:
                    checks_hit += 1

        if hard_contradiction:
            return _normalize_noul_entry({"answer": False, "confidence": 0.92})

        if not entity_bound and (want_toggle_on or want_toggle_off):
            checks_total += 1
            if want_toggle_on and (any(_cand_has_state(c, "checked") for c in cand_sample) or "enabled" in status_blob):
                checks_hit += 1
            elif want_toggle_off and (not any(_cand_has_state(c, "checked") for c in cand_sample) or "disabled" in status_blob):
                checks_hit += 1

        for kw in ("exported", "saved", "submitted", "complete", "completed", "success", "successfully", "active", "ready"):
            if re.search(rf"\b{kw}\b", q_fold):
                checks_total += 1
                kw_st = _stem(kw)
                if kw in full_blob or (kw_st and any(_stem(t) == kw_st for t in _tokens(status_blob))):
                    checks_hit += 1

        # 4. Quantifier & numeric verification
        if checks_total == 0:
            q_num_norm = re.sub(r"\b(?:zero|no|none)\b", "0", q_fold)
            s_num_norm = re.sub(r"\b(?:zero|no|none)\b", "0", status_blob)

            quant_evidence = 0
            quant_contradict = 0

            if re.search(r"\ball\b[^.\n]{0,80}\bpass(?:ed|ing)?\b", q_num_norm):
                of_m = re.search(r"\b(\d+)\s+(?:of|/)\s+(\d+)\b", s_num_norm)
                if of_m:
                    a, b = int(of_m.group(1)), int(of_m.group(2))
                    if b > 0 and a == b and "pass" in {_stem(t) for t in _tokens(s_num_norm)}:
                        quant_evidence += 1
                    elif a < b:
                        quant_contradict += 1
                elif re.search(r"\ball\b[^.\n]{0,80}\bpass(?:ed)?\b|\bgreen\b|\bsucceeded\b", s_num_norm):
                    quant_evidence += 1

            if re.search(r"\b0\s+(?:fail\w*|error\w*)\b", q_num_norm):
                fm = re.search(r"\b(\d+)\s+(?:fail\w*|error\w*)\b", s_num_norm)
                if fm:
                    if int(fm.group(1)) == 0:
                        quant_evidence += 1
                    else:
                        quant_contradict += 1
                elif not has_status_error and quant_evidence > 0:
                    quant_evidence += 1

            if quant_contradict > 0:
                return _normalize_noul_entry({"answer": False, "confidence": 0.78})
            if quant_evidence > 0 and not has_status_error:
                return _normalize_noul_entry({"answer": True, "confidence": 0.78})

            q_stems = {_stem(t) for t in _tokens(q_num_norm) if t not in UI_FILLER_WORDS}
            b_stems = {_stem(t) for t in _tokens(s_num_norm + " " + cand_blob)}
            ratio = (len(q_stems & b_stems) / max(len(q_stems), 1)) if q_stems else 0.0
            ans = (ratio >= 0.55) and not has_status_error
            conf = 0.64 if ans else 0.62
            return _normalize_noul_entry({"answer": ans, "confidence": conf})

        hit_ratio = checks_hit / checks_total
        if checks_hit == checks_total and checks_total >= 1:
            conf = min(0.94, 0.84 + 0.04 * checks_total)
            return _normalize_noul_entry({"answer": True, "confidence": conf})
        if checks_hit == 0:
            base_conf = 0.84 if parsed["status_lines"] else 0.64
            conf = min(0.92, base_conf + 0.04 * checks_total)
            return _normalize_noul_entry({"answer": False, "confidence": conf})
        return _normalize_noul_entry({"answer": hit_ratio >= 0.65, "confidence": 0.64})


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
