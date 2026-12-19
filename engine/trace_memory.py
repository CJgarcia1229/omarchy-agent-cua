"""
Muscle memory (learned semantic replay cache) for omarchy-agent-cua.

Records verified `cua_act` runs as reusable, privacy-safe, semantic UI recipes
and replays them on repeated goals with zero decider calls, falling back safely
to the normal System-1 loop on the first resolution or verification mismatch.

Design guarantees:
  - Pure Python stdlib; zero live GUI dependencies.
  - Semantic targeting only (role + accessible name + container path + nth +
    state preconditions + browser CDP selector); NEVER persists raw pixel
    coordinates as targets or stale snapshot element_tokens / browser refs.
  - Parameterised slots: typed values become named slots and are NEVER stored
    on disk (neither in goal templates, steps, nor post-conditions).
  - Privacy-safe storage under XDG state dir: 0700 dir, 0600 files, atomic
    writes, symlink refusal, flock concurrency safety, and corrupt-file recovery.
  - Safety gate: destructive goals are never auto-replayed unless explicitly
    opted in via `allow_destructive_replay=True`.
"""

from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import STATE_DIR
from .decision_models import _quoted_phrases, _split_goal_clauses
from .perception import parse_ax_elements, parse_browser_refs
from .telemetry import read_telemetry, record_decision_event, write_telemetry

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]

SCHEMA_VERSION = 1
VALID_MEMORY_MODES = ("auto", "off", "record-only", "replay-only")

DEFAULT_STORE_DIR = STATE_DIR / "memory"
DEFAULT_STORE_FILE = DEFAULT_STORE_DIR / "recipes.json"
DEFAULT_MAX_RECIPES = 256
DEFAULT_QUARANTINE_FAILURES = 3
DEFAULT_FUZZY_MIN_JACCARD = 0.72
DEFAULT_FUZZY_MIN_SEQ = 0.78
DEFAULT_FUZZY_MIN_SCORE = 0.76
DEFAULT_FUZZY_MIN_MARGIN = 0.06

MAX_GOAL_LEN = 2048
MAX_LABEL_LEN = 256
MAX_URL_LEN = 4096
MAX_DESTRUCTIVE_SCAN_LEN = 4096
MAX_SLOTS = 12
MAX_STORE_BYTES = 16 * 1024 * 1024
MAX_CORRUPT_BACKUPS = 5

_TELEMETRY_LOCK = threading.Lock()
_PROCESS_STORE_LOCK = threading.Lock()

# Canonical role families so AX / AT-SPI / ARIA / browser roles match reliably
ROLE_ALIASES: dict[str, str] = {
    "push button": "button",
    "button": "button",
    "toggle button": "toggle",
    "switch": "toggle",
    "check box": "checkbox",
    "checkbox": "checkbox",
    "radio button": "radio",
    "radio": "radio",
    "page tab": "tab",
    "tab": "tab",
    "text": "textbox",
    "text box": "textbox",
    "textbox": "textbox",
    "entry": "textbox",
    "searchbox": "textbox",
    "spin button": "spinbutton",
    "spinbutton": "spinbutton",
    "combo box": "combobox",
    "combobox": "combobox",
    "select": "combobox",
    "listbox": "listbox",
    "menu item": "menuitem",
    "menuitem": "menuitem",
    "check menu item": "menuitem",
    "radio menu item": "menuitem",
    "link": "link",
    "list item": "listitem",
    "listitem": "listitem",
    "tree item": "treeitem",
    "treeitem": "treeitem",
    "table cell": "cell",
    "cell": "cell",
    "ocr_text": "ocr_text",
}

# Roles whose labels are top-level window/document titles (MUST NOT enter container_path)
TOP_LEVEL_TITLE_ROLES = {
    "frame",
    "window",
    "application",
    "document frame",
    "root pane",
    "desktop frame",
}

# Roles that commonly carry arbitrary user content (email subjects, chat rows, medical rows, etc.)
CONTENT_ROLES = {"listitem", "treeitem", "cell", "link"}

# Browser desktop apps: MUST NOT share one desktop:<app_id> identity across sites
KNOWN_BROWSER_APP_IDS = {
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "google-chrome-beta",
    "google-chrome-unstable",
    "chrome",
    "brave",
    "brave-browser",
    "firefox",
    "firefox-esr",
    "firefox-developer-edition",
    "librewolf",
    "waterfox",
    "zen",
    "zen-browser",
    "vivaldi",
    "vivaldi-stable",
    "opera",
    "microsoft-edge",
    "edge",
    "epiphany",
    "gnome-web",
    "qutebrowser",
    "floorp",
    "thorium",
    "thorium-browser",
    "ungoogled-chromium",
    "helium",
    "helium-browser",
    "arc",
    "safari",
    "falkon",
    "midori",
    "nyxt",
}
_BROWSER_ID_TOKENS = ("chromium", "chrome", "firefox", "brave", "vivaldi", "librewolf", "qutebrowser", "msedge", "waterfox", "floorp", "thorium")

# Read-only / non-mutating cua-driver tools that TracingExecutor may safely ignore
READ_ONLY_TOOLS = {
    "get_window_state",
    "get_browser_state",
    "get_desktop_state",
    "get_accessibility_tree",
    "list_windows",
    "list_apps",
    "list_sessions",
    "get_session",
    "get_session_state",
    "get_cursor_position",
    "get_screen_size",
    "get_config",
    "get_guide",
    "get_recording_state",
    "get_agent_cursor_state",
    "health_report",
    "check_permissions",
    "check_for_update",
    "verify_state",
    "parse_visual_regions",
    "zoom",
    "start_session",
    "end_session",
    "set_agent_cursor_enabled",
    "set_agent_cursor_motion",
    "set_agent_cursor_theme",
    "browser_prepare",
}

SENSITIVE_ROLES = {"password text", "password"}
SENSITIVE_FIELD_RE = re.compile(
    r"\b(?:password|passwd|passphrase|secret|api[_ -]?key|access[_ -]?token|auth[_ -]?token|private[_ -]?key|otp|2fa|pin|cvv|cvc|ssn|card[_ -]?number)\b",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}$")
_SECRET_TOKEN_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|ts_[A-Za-z0-9_-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b")

_SENSITIVE_URL_PREFIX_SEGMENTS = {
    "token",
    "tokens",
    "reset",
    "reset-password",
    "verify",
    "confirm",
    "invite",
    "invitation",
    "magic",
    "auth",
    "oauth",
    "callback",
    "session",
    "key",
    "secret",
    "unsubscribe",
    "share",
    "shared",
}

# Destructive verbs/phrases that MUST NOT be auto-replayed (or auto-recorded) without explicit opt-in.
# Every regex is strictly linear-time (no nested quantifiers or overlapping alternations).
DESTRUCTIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("delete", re.compile(r"\b(?:delete|deleting|deleted|deletion|del)\b", re.IGNORECASE)),
    ("remove", re.compile(r"\b(?:remove|removing|removed|removal)\b", re.IGNORECASE)),
    ("destroy", re.compile(r"\b(?:destroy|destroying|destroyed|destruction)\b", re.IGNORECASE)),
    ("drop", re.compile(r"\bdrop\s+(?:table|database|schema|index|collection|column)\b", re.IGNORECASE)),
    ("purge", re.compile(r"\b(?:purge|purging|purged)\b", re.IGNORECASE)),
    ("wipe", re.compile(r"\b(?:wipe|wiping|wiped)\b", re.IGNORECASE)),
    ("erase", re.compile(r"\b(?:erase|erasing|erased|erasure)\b", re.IGNORECASE)),
    ("format", re.compile(r"\b(?:format\s+(?:disk|drive|partition|volume|card|usb|filesystem)|reformat)\b|\bformat\b(?!\s+(?:as|to|into|code|json|xml|text|date|time|table|cell))", re.IGNORECASE)),
    ("overwrite", re.compile(r"\b(?:overwrite|overwriting|overwritten)\b", re.IGNORECASE)),
    ("truncate", re.compile(r"\b(?:truncate|truncating|truncated)\b", re.IGNORECASE)),
    ("shred", re.compile(r"\b(?:shred|shredding|shredded)\b", re.IGNORECASE)),
    ("trash", re.compile(r"\b(?:trash|trashing|trashed)\b", re.IGNORECASE)),
    ("discard", re.compile(r"\b(?:discard|discarding|discarded)\b", re.IGNORECASE)),
    ("clear", re.compile(r"\b(?:clear|clearing|cleared)\s+(?:all|browsing|history|cache|cookies|data|logs|messages|inbox|trash|bin|chat|session|storage|records|entries|files|list|queue|table|database)\b|\bclear\s+all\b", re.IGNORECASE)),
    ("empty", re.compile(r"\b(?:empty|emptying|emptied)\s+(?:the\s+)?(?:trash|bin|recycle|folder|inbox|cart|queue)\b", re.IGNORECASE)),
    ("nuke", re.compile(r"\b(?:nuke|nuking|nuked|eliminate|eliminating|eliminated|obliterate|expunge|unlink)\b", re.IGNORECASE)),
    ("rm_cmd", re.compile(r"\brm\s+-[a-z]*[rf]\b", re.IGNORECASE)),
    ("uninstall", re.compile(r"\b(?:uninstall|uninstalling|uninstalled)\b", re.IGNORECASE)),
    ("revoke", re.compile(r"\b(?:revoke|revoking|revoked)\b", re.IGNORECASE)),
    ("terminate", re.compile(r"\b(?:terminate|terminating|terminated)\b", re.IGNORECASE)),
    ("kill", re.compile(r"\b(?:kill|killing|killed)\b", re.IGNORECASE)),
    ("reset", re.compile(r"\b(?:factory\s+reset|reset|resetting)\s+(?:all|settings|defaults|to\s+defaults|password|token|key|account|device|network|config|preferences)\b|\bfactory\s+reset\b", re.IGNORECASE)),
    ("cancel", re.compile(r"\b(?:cancel|cancelling|canceling|cancelled|canceled)\s+(?:my\s+|the\s+)?(?:order|subscription|account|membership|plan|booking|reservation|transfer|payment|invoice)\b", re.IGNORECASE)),
    ("sign_out", re.compile(r"\b(?:sign\s+out|log\s+out|logout|signout|unsubscribe|unsubscribing|unsubscribed)\b", re.IGNORECASE)),
    ("block_user", re.compile(r"\b(?:block|blocking|blocked|ban|banning|banned|kick|kicking|kicked|suspend|suspending|suspended)\s+(?:user|sender|contact|account|member|domain|ip)\b", re.IGNORECASE)),
    ("shutdown", re.compile(r"\b(?:shutdown|shut\s+down|reboot|power\s+off)\b", re.IGNORECASE)),
    ("send", re.compile(r"\b(?:send|sending|sent|email|emailing|emailed|forward|forwarding|forwarded|reply\s+all)\b", re.IGNORECASE)),
    ("post", re.compile(r"\b(?:post|posting|posted)\s+(?:tweet|comment|message|reply|status|update|publicly)\b|\b(?:tweet|tweeting|tweeted)\b", re.IGNORECASE)),
    ("vcs_mutate", re.compile(r"\b(?:merge|merging|merged)\s+(?:the\s+)?(?:pull\s+request|pr|mr|branch)\b|\b(?:git\s+push|force[- ]push|push\s+--force|push\s+-f)\b", re.IGNORECASE)),
    ("transfer", re.compile(r"\b(?:transfer|transferring|transferred|wire\s+(?:funds|money))\b", re.IGNORECASE)),
    ("pay", re.compile(r"\b(?:pay|paying|paid|payment|payout)\b", re.IGNORECASE)),
    ("purchase", re.compile(r"\b(?:purchase|purchasing|purchased|buy|buying|bought|checkout|place\s+order|confirm\s+order)\b", re.IGNORECASE)),
    ("submit_payment", re.compile(r"\bsubmit\s+(?:payment|order|transfer|charge|wire|invoice)\b", re.IGNORECASE)),
    ("charge", re.compile(r"\b(?:charge|charging|charged|refund|refunding|refunded|withdraw|withdrawing|donate|donating)\b", re.IGNORECASE)),
    ("publish", re.compile(r"\b(?:publish|publishing|published|deploy|deploying|deployed|broadcast|broadcasting)\b", re.IGNORECASE)),
    ("deactivate", re.compile(r"\b(?:deactivate|deactivating|deactivated|close\s+account|disable\s+account)\b", re.IGNORECASE)),
    # Multi-language destructive verbs (Spanish, French, German, Portuguese, Italian)
    ("destructive_es", re.compile(r"\b(?:borrar|eliminar|suprimir|vaciar|enviar|pagar|comprar|cancelar|desinstalar|restablecer|bloquear|publicar|transferir|descartar)\b", re.IGNORECASE)),
    ("destructive_fr", re.compile(r"\b(?:supprimer|effacer|vider|envoyer|payer|acheter|annuler|desinstaller|reinitialiser|deconnecter|bloquer|publier|transferer|rejeter)\b", re.IGNORECASE)),
    ("destructive_de", re.compile(r"\b(?:loeschen|entfernen|leeren|senden|abschicken|bezahlen|kaufen|stornieren|deinstallieren|zuruecksetzen|abmelden|blockieren|veroeffentlichen|ueberweisen|verwerfen)\b", re.IGNORECASE)),
    ("destructive_pt", re.compile(r"\b(?:excluir|apagar|remover|esvaziar|redefinir|sair)\b", re.IGNORECASE)),
    ("destructive_it", re.compile(r"\b(?:eliminare|cancellare|rimuovere|svuotare|inviare|pagare|acquistare|disinstallare|ripristinare|pubblicare)\b", re.IGNORECASE)),
]

# Antonym / polarity pairs that MUST block fuzzy matching
ANTONYM_PAIRS: tuple[tuple[set[str], set[str]], ...] = (
    ({"export", "save", "download"}, {"import", "load", "upload", "open"}),
    ({"check", "enable", "enabled", "on", "activate", "show", "expand", "public", "allow"}, {"uncheck", "disable", "disabled", "off", "deactivate", "hide", "collapse", "private", "deny", "block"}),
    ({"add", "create", "new", "insert"}, {"delete", "remove", "clear", "close"}),
    ({"confirm", "accept", "ok", "apply", "save", "submit"}, {"cancel", "discard", "reject", "abort", "dismiss"}),
    ({"next", "forward", "redo"}, {"prev", "previous", "back", "undo"}),
    ({"up", "increase", "zoom"}, {"down", "decrease"}),
    ({"start", "run", "play", "resume"}, {"stop", "pause", "halt", "abort"}),
    ({"lock", "mute", "pin"}, {"unlock", "unmute", "unpin"}),
    ({"yes", "true", "include"}, {"no", "not", "never", "false", "exclude", "without"}),
)

# Pure grammatical / filler stop words ONLY (never polarity words like 'on'/'off'/'not'/'no' and never UI control nouns)
_STOP_WORDS = {
    "the", "a", "an", "to", "of", "in", "at", "for", "with", "into",
    "then", "and", "please", "now", "just", "kindly",
}

# Narrow safe UI verb equivalences for fuzzy matching (never polarity or destructive verbs)
_FUZZY_VERB_SYNONYMS: dict[str, str] = {
    "tap": "click",
    "choose": "select",
    "pick": "select",
}

_NEGATION_OR_POLARITY_TOKENS = {
    "on", "off", "not", "no", "never", "without", "non", "none", "neither", "nor",
    "true", "false", "yes", "public", "private", "enable", "disable", "enabled",
    "disabled", "check", "uncheck", "show", "hide", "lock", "unlock", "mute",
    "unmute", "pin", "unpin", "all", "only",
}

_NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty",
    "hundred", "thousand", "first", "second", "third", "fourth", "fifth", "sixth",
    "seventh", "eighth", "ninth", "tenth", "once", "twice", "thrice", "single",
    "double", "triple", "half", "quarter",
}

_SLOT_TOKEN_RE = re.compile(r"\{slot:([a-z0-9_]+)\}")
_VALID_RECIPE_ID_RE = re.compile(r"^rcp_[0-9a-f]{12}$")
_SAFE_ID_RE = re.compile(r"[^a-z0-9._-]+")
_SAFE_TEXT_RE = re.compile(r"[\x00-\x1f\x7f]+")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HEX_TOKEN_RE = re.compile(r"^[0-9a-f]{8,}$", re.IGNORECASE)
_FORBIDDEN_ENV_PREFIXES = ("/etc", "/proc", "/sys", "/dev", "/bin", "/sbin", "/usr", "/boot", "/root")


# ---------------------------------------------------------------------------
# Normalization, identity & safety helpers
# ---------------------------------------------------------------------------

def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, bool):
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if isinstance(val, bool):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def is_valid_recipe_id(recipe_id: Any) -> bool:
    return isinstance(recipe_id, str) and bool(_VALID_RECIPE_ID_RE.match(recipe_id))


def validate_store_path(raw: str | Path) -> Path:
    """
    Validate a store file path (especially from OMARCHY_CUA_MEMORY_FILE).
    Rejects null bytes, '..' traversal components, trailing slashes, and system dirs.
    """
    raw_str = str(raw or "").strip()
    if not raw_str or "\x00" in raw_str:
        raise ValueError("Invalid memory store path.")
    if raw_str.endswith(("/", os.sep)):
        raise ValueError("Memory store path must be a file path, not a directory.")
    raw_path = Path(raw_str)
    if ".." in raw_path.parts:
        raise ValueError(f"Refusing path traversal in memory store path: {raw_str}")
    expanded = raw_path.expanduser()
    # Check normalized posix prefix against sensitive system directories
    norm_str = os.path.normpath(str(expanded))
    for prefix in _FORBIDDEN_ENV_PREFIXES:
        if norm_str == prefix or norm_str.startswith(prefix + "/"):
            raise ValueError(f"Refusing memory store path under system directory: {prefix}")
    if not expanded.name or expanded.name in (".", ".."):
        raise ValueError("Invalid memory store filename.")
    return expanded


def canonical_role(role: str | None) -> str:
    r = re.sub(r"\s+", " ", str(role or "").strip().lower()[:64])
    return ROLE_ALIASES.get(r, r)


def sanitize_slot_name(name: str, fallback: str = "value_0") -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", (name or "").strip().lower()[:80]).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"slot_{cleaned}" if cleaned else fallback
    return cleaned[:40]


def sanitize_app_id(raw: str | None) -> str:
    s = _SAFE_ID_RE.sub("-", str(raw or "").strip().lower()[:128]).strip("-")
    return s[:64]


def sanitize_short_label(raw: str | None, max_len: int = 80) -> str:
    s = _SAFE_TEXT_RE.sub(" ", str(raw or "")[: max_len * 4]).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:max_len]


def _hash_label(label: str) -> str:
    norm = sanitize_short_label(label, MAX_LABEL_LEN).lower()
    return "sha256:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def _looks_like_opaque_token(seg: str) -> bool:
    """Linear-time check for opaque/secret URL path segments (no backtracking regex)."""
    if not seg:
        return False
    if _HEX_TOKEN_RE.match(seg) or _JWT_RE.match(seg):
        return True
    if _EMAIL_RE.search(seg):
        return True
    # Base64 / signed tokens with padding or high-entropy length
    if len(seg) >= 24 and ("=" in seg or "+" in seg or "_" in seg or (any(c.isupper() for c in seg) and any(c.islower() for c in seg))):
        return True
    # Mixed alphanumeric token (>= 10 chars with both letters and digits)
    if len(seg) >= 10 and any(c.isalpha() for c in seg) and any(c.isdigit() for c in seg):
        if all(c.isalnum() or c in "_-." for c in seg):
            return True
    return False


def normalize_browser_url(url: str | None) -> tuple[str, str]:
    """
    Strip query strings, fragments, and credentials from a URL and return
    (origin, normalized_path_pattern). Local file:// paths and path tokens
    (IDs, UUIDs, dates, JWTs, hex/opaque tokens, emails) are redacted.
    """
    raw = str(url or "").strip()
    if not raw or len(raw) > MAX_URL_LEN:
        return "", ""
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return "", ""

    scheme = (parsed.scheme or "").lower()
    if scheme == "file":
        return "file://local", "/:file"
    if scheme not in ("http", "https"):
        return "", ""

    host = (parsed.hostname or "").lower()
    if not host:
        return "", ""
    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    origin = f"{scheme}://{host}" if (port is None or default_port) else f"{scheme}://{host}:{port}"

    raw_path = parsed.path or "/"
    segments: list[str] = []
    redact_next = False
    for raw_seg in raw_path.split("/"):
        if not raw_seg:
            continue
        seg = urllib.parse.unquote(raw_seg)[:160]
        seg_low = seg.lower()
        if redact_next:
            segments.append(":token")
            redact_next = False
            continue
        if seg.isdigit():
            segments.append(":id")
        elif _UUID_RE.match(seg):
            segments.append(":uuid")
        elif _DATE_RE.match(seg):
            segments.append(":date")
        elif _EMAIL_RE.search(seg):
            segments.append(":email")
        elif _looks_like_opaque_token(seg) or _looks_like_opaque_token(raw_seg):
            segments.append(":token")
        else:
            segments.append(seg_low[:48])
            if seg_low in _SENSITIVE_URL_PREFIX_SEGMENTS:
                redact_next = True
    path_pattern = "/" + "/".join(segments) if segments else "/"
    return origin, path_pattern


def is_browser_desktop_app(app_id: str | None, structured: dict[str, Any] | None = None) -> bool:
    """
    Return True if `app_id` is a known web browser or `structured` exposes
    web document state. Desktop-path recipes on browser windows are refused
    to prevent cross-site recipe poisoning (use CDP target_id/tab_id instead).
    """
    aid = sanitize_app_id(app_id)
    if aid:
        if aid in KNOWN_BROWSER_APP_IDS:
            return True
        if any(tok in aid for tok in _BROWSER_ID_TOKENS):
            return True
    if isinstance(structured, dict):
        if structured.get("url") or structured.get("document_url"):
            return True
        for el in (structured.get("elements") or [])[:64]:
            if isinstance(el, dict):
                role = str(el.get("role") or "").strip().lower()
                if role in ("document web", "web area"):
                    return True
    return False


def build_desktop_identity(app_id: str | None) -> dict[str, Any]:
    clean = sanitize_app_id(app_id)
    if not clean or is_browser_desktop_app(clean):
        return {}
    return {"kind": "desktop", "app_id": clean}


def build_browser_identity(url: str | None, app_id: str = "browser") -> dict[str, Any]:
    origin, path_pattern = normalize_browser_url(url)
    if not origin:
        return {}
    return {
        "kind": "browser",
        "app_id": sanitize_app_id(app_id) or "browser",
        "origin": origin,
        "path_pattern": path_pattern,
    }


def app_identity_key(identity: dict[str, Any] | None) -> str:
    if not isinstance(identity, dict) or not identity:
        return ""
    kind = str(identity.get("kind") or "").lower()
    if kind == "desktop":
        aid = sanitize_app_id(identity.get("app_id"))
        if not aid or is_browser_desktop_app(aid):
            return ""
        return f"desktop:{aid}"
    if kind == "browser":
        origin = str(identity.get("origin") or "").lower().strip()
        path_pat = str(identity.get("path_pattern") or "").strip()
        return f"browser:{origin}{path_pat}" if origin else ""
    return ""


def _has_non_ascii_letters(text: str) -> bool:
    """Detect non-ASCII letters (non-English/non-ASCII scripts) while permitting common English typography."""
    cleaned = (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2026", "...")
        .replace("\u00a0", " ")
    )
    return any(ord(ch) > 127 and ch.isalpha() for ch in cleaned)


def detect_destructive_goal(goal: str, *, text_inputs: dict[str, Any] | None = None) -> list[str]:
    """
    Return list of matched destructive categories (empty if safe).
    Checks the goal text AND any supplied slot/text_input values, covers
    English synonyms/inflections and common European languages, and fails
    closed on oversized inputs or non-ASCII scripts.
    """
    texts: list[str] = []
    raw_goal = str(goal or "").strip()
    if raw_goal:
        texts.append(raw_goal)
    if isinstance(text_inputs, dict):
        for v in text_inputs.values():
            sv = str(v or "").strip()
            if sv:
                texts.append(sv)
    elif isinstance(text_inputs, list):
        for v in text_inputs:
            sv = str(v or "").strip()
            if sv:
                texts.append(sv)
    elif isinstance(text_inputs, str) and text_inputs.strip():
        texts.append(text_inputs.strip())

    if not texts:
        return []

    hits: list[str] = []
    for text in texts:
        if len(text) > MAX_DESTRUCTIVE_SCAN_LEN:
            if "oversized_input" not in hits:
                hits.append("oversized_input")
            continue
        if _has_non_ascii_letters(text):
            if "non_ascii_language" not in hits:
                hits.append("non_ascii_language")
        for name, pat in DESTRUCTIVE_PATTERNS:
            if pat.search(text) and name not in hits:
                hits.append(name)
    return hits


def detect_destructive_steps(
    steps: list[dict[str, Any]] | None,
    post_condition: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Scan recorded step targets, container paths, clauses, expects, and post_conditions."""
    hits: list[str] = []
    strings: list[str] = []
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        if st.get("clause"):
            strings.append(str(st["clause"]))
        tgt = st.get("target")
        if isinstance(tgt, dict):
            if tgt.get("name"):
                strings.append(str(tgt["name"]))
            for cp in tgt.get("container_path") or []:
                strings.append(str(cp))
        for ex in st.get("expect") or []:
            if isinstance(ex, dict):
                for k in ("name", "text"):
                    if ex.get(k):
                        strings.append(str(ex[k]))
    for pc in post_condition or []:
        if isinstance(pc, dict):
            for k in ("name", "text"):
                if pc.get(k):
                    strings.append(str(pc[k]))

    for s in strings:
        for h in detect_destructive_goal(s):
            if h not in hits:
                hits.append(h)
    return hits


def detect_destructive_recipe(
    recipe: dict[str, Any] | None,
    bound_slots: dict[str, str] | None = None,
) -> list[str]:
    """Check a stored recipe (flag, template, steps, post_conditions, and bound slot values)."""
    if not isinstance(recipe, dict):
        return []
    hits: list[str] = []
    if recipe.get("destructive"):
        hits.append("recipe_marked_destructive")
    for h in detect_destructive_goal(str(recipe.get("goal_template") or ""), text_inputs=bound_slots):
        if h not in hits:
            hits.append(h)
    for h in detect_destructive_steps(recipe.get("steps"), recipe.get("post_condition")):
        if h not in hits:
            hits.append(h)
    return hits


def _normalize_whitespace_and_quotes(text: str) -> str:
    s = _SAFE_TEXT_RE.sub(" ", str(text or "")[: MAX_GOAL_LEN + 64])
    s = s.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    s = re.sub(r"\s+", " ", s).strip()
    s = s.rstrip(" .")
    return s[:MAX_GOAL_LEN]


def normalize_text_inputs(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {sanitize_slot_name(str(k), f"text_{i}"): str(v) for i, (k, v) in enumerate(raw.items())}
    if isinstance(raw, list):
        return {f"text_{i}": str(v) for i, v in enumerate(raw)}
    if isinstance(raw, str) and raw:
        return {"text_0": raw}
    return {}


# ---------------------------------------------------------------------------
# Parameterisation (goal <-> template + slot extraction)
# ---------------------------------------------------------------------------

def _replace_value_in_goal(goal_norm: str, value: str, slot_name: str) -> tuple[str, bool]:
    """Replace occurrences of a literal value (quoted or token-bounded, including 1-char inputs) with {slot:<name>}."""
    if not value:
        return goal_norm, False
    placeholder = f"{{slot:{slot_name}}}"
    escaped = re.escape(value)

    # 1. Quoted match first ("value" or 'value') — works for any length including 1 char
    quoted_pat = re.compile(rf'(?:"{escaped}"|\'{escaped}\')', re.IGNORECASE)
    new_goal, count = quoted_pat.subn(placeholder, goal_norm)
    if count > 0:
        return new_goal, True

    # 2. Unquoted token-bounded match for values >= 2 chars
    if len(value) >= 2:
        unquoted_pat = re.compile(rf"(?<![A-Za-z0-9_./-]){escaped}(?![A-Za-z0-9_./-])", re.IGNORECASE)
        new_goal, count = unquoted_pat.subn(placeholder, goal_norm)
        if count > 0:
            return new_goal, True

    # 3. 1-char unquoted value: replace in explicit input/value positions or standalone digit tokens
    if len(value) == 1:
        verb_pat = re.compile(
            rf"\b(type|enter|fill|write|input)\s+{escaped}(?=\s|$|[,;])",
            re.IGNORECASE,
        )
        new_goal, count = verb_pat.subn(rf"\1 {placeholder}", goal_norm)
        if count > 0:
            return new_goal, True

        set_pat = re.compile(
            rf"\b(set|change)\s+([a-z][a-z0-9 _-]{{0,24}}?)\s+to\s+{escaped}(?=\s|$|[,;])",
            re.IGNORECASE,
        )
        new_goal, count = set_pat.subn(rf"\1 \2 to {placeholder}", goal_norm)
        if count > 0:
            return new_goal, True

        if value.isdigit():
            digit_pat = re.compile(rf"(?<![A-Za-z0-9_./-]){escaped}(?![A-Za-z0-9_./-])")
            new_goal, count = digit_pat.subn(placeholder, goal_norm)
            if count > 0:
                return new_goal, True

    return goal_norm, False


def parameterize_goal(
    goal: str,
    text_inputs: dict[str, str] | None = None,
    observed_typed: list[tuple[str, str]] | None = None,
) -> tuple[str, dict[str, str]]:
    """
    Convert a concrete goal into a normalised lowercased template with
    `{slot:<name>}` placeholders and return `(goal_template, extracted_slots)`.
    Slot values are returned in-memory only and never persisted in recipes.
    """
    working = _normalize_whitespace_and_quotes(goal)
    slots: dict[str, str] = {}
    used_names: set[str] = set()

    def alloc_slot(preferred: str, value: str) -> str:
        base = sanitize_slot_name(preferred)
        name = base
        n = 1
        while name in used_names and slots.get(name) != value:
            name = f"{base}_{n}"
            n += 1
        used_names.add(name)
        slots[name] = value
        return name

    # 1. Parameterise explicit text_inputs (longest values first to prevent partial overlap)
    if text_inputs:
        for k, v in sorted(text_inputs.items(), key=lambda kv: len(kv[1]), reverse=True):
            sname = alloc_slot(k, v)
            working, _ = _replace_value_in_goal(working, v, sname)

    # 2. Parameterise any values observed being typed during execution (back-propagation)
    if observed_typed:
        for preferred_name, val in sorted(observed_typed, key=lambda kv: len(kv[1]), reverse=True):
            if not val:
                continue
            existing = next((k for k, ev in slots.items() if ev == val), None)
            sname = existing or alloc_slot(preferred_name, val)
            working, _ = _replace_value_in_goal(working, val, sname)

    # 3. Extract implicit typed values directly from common natural-language goal patterns
    # 3a. `type/enter/fill/write "VALUE" into/in "Field"` or `type "VALUE"`
    def _repl_type_quoted(m: re.Match[str]) -> str:
        verb = m.group(1)
        val = m.group(2) if m.group(2) is not None else m.group(3)
        tail = m.group(4) or ""
        field_hint = m.group(5) or m.group(6) or ""
        if not val or _SLOT_TOKEN_RE.search(val):
            return m.group(0)
        pref = sanitize_slot_name(field_hint, "value") if field_hint else "value"
        sname = alloc_slot(pref, val)
        return f"{verb} {{slot:{sname}}}{tail}"

    working = re.sub(
        r'\b(type|enter|fill|write|input)\s+(?:"([^"]+)"|\'([^\']+)\')(\s+(?:into|in|to)\s+(?:"([^"]+)"|\'([^\']+)\'))?',
        _repl_type_quoted,
        working,
        flags=re.IGNORECASE,
    )

    # 3b. `export/save/rename/download [file|image|document|it] as "VALUE" | filename.ext | bare_name`
    def _repl_export_as(m: re.Match[str]) -> str:
        prefix = m.group(1)
        val = m.group(2) or m.group(3) or m.group(4) or ""
        if not val or _SLOT_TOKEN_RE.search(val):
            return m.group(0)
        sname = alloc_slot("filename", val)
        return f"{prefix}{{slot:{sname}}}"

    working = re.sub(
        r'\b((?:export|save|rename|download)\s+(?:(?:file|image|document|output|asset|it)\s+)?as\s+)(?:"([^"]+)"|\'([^\']+)\'|([A-Za-z0-9_.-]+))(?=\s|$|[,;])',
        _repl_export_as,
        working,
        flags=re.IGNORECASE,
    )

    # 3c. `set <field> to "VALUE"`
    def _repl_set_to(m: re.Match[str]) -> str:
        verb = m.group(1)
        field = m.group(2).strip()
        val = m.group(3) if m.group(3) is not None else m.group(4)
        if not val or _SLOT_TOKEN_RE.search(val):
            return m.group(0)
        sname = alloc_slot(field, val)
        return f"{verb} {field} to {{slot:{sname}}}"

    working = re.sub(
        r'\b(set|change)\s+([a-z][a-z0-9 _-]{0,24}?)\s+to\s+(?:"([^"]+)"|\'([^\']+)\')',
        _repl_set_to,
        working,
        flags=re.IGNORECASE,
    )

    # 3d. `search/find/filter [for] "VALUE"`
    def _repl_search(m: re.Match[str]) -> str:
        prefix = m.group(1)
        val = m.group(2) if m.group(2) is not None else m.group(3)
        if not val or _SLOT_TOKEN_RE.search(val):
            return m.group(0)
        sname = alloc_slot("query", val)
        return f"{prefix}{{slot:{sname}}}"

    working = re.sub(
        r'\b((?:search|find|filter)\s+(?:for\s+)?)(?:"([^"]+)"|\'([^\']+)\')',
        _repl_search,
        working,
        flags=re.IGNORECASE,
    )

    # Final canonicalization: lowercase outside slot names, unify single quotes to double quotes
    def _canon_template(s: str) -> str:
        s = s.replace("'", '"')
        s = re.sub(r"\s+", " ", s).strip().lower()
        return s

    return _canon_template(working), slots


def extract_slots_from_template(goal: str, goal_template: str) -> dict[str, str] | None:
    """
    Attempt an exact structural match of `goal` against a stored `goal_template`
    containing `{slot:<name>}` placeholders. Returns extracted `{slot: value}`
    on exact match, or None otherwise.
    """
    if len(str(goal or "")) > MAX_GOAL_LEN or len(str(goal_template or "")) > MAX_GOAL_LEN:
        return None
    norm_goal = _normalize_whitespace_and_quotes(goal).replace("'", '"')
    parts = _SLOT_TOKEN_RE.split(goal_template)
    # parts alternates: literal, slot_name, literal, slot_name, ...
    if len(parts) == 1:
        return {} if norm_goal.lower() == goal_template.lower() else None
    if (len(parts) // 2) > MAX_SLOTS:
        return None

    regex_parts: list[str] = ["^"]
    seen_groups: set[str] = set()
    slot_order: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 0:
            # Literal segment: allow flexible whitespace
            lit = re.escape(part)
            lit = re.sub(r"\\ ", r"\\s+", lit)
            regex_parts.append(lit)
        else:
            sname = part
            if sname in seen_groups:
                regex_parts.append(rf"(?P={sname})")
            else:
                seen_groups.add(sname)
                slot_order.append(sname)
                # Match either quoted string or bounded unquoted value (1..5 tokens)
                regex_parts.append(rf'(?:"(?P<q_{sname}>[^"]+)"|(?P<u_{sname}>[^\s,;"]+(?:\s+[^\s,;"]+){{0,4}}?))')
    regex_parts.append("$")
    try:
        pat = re.compile("".join(regex_parts), re.IGNORECASE)
    except re.error:
        return None
    m = pat.match(norm_goal)
    if not m:
        return None
    out: dict[str, str] = {}
    for sname in slot_order:
        val = m.group(f"q_{sname}")
        if val is None:
            val = m.group(f"u_{sname}")
        if val is None or not val.strip():
            return None
        out[sname] = val.strip()
    return out


def _content_tokens(template: str) -> list[str]:
    """
    Extract content tokens from a normalized template, preserving ALL
    alphanumeric tokens including 1-character digits and letters.
    """
    clean = _SLOT_TOKEN_RE.sub(" __slot__ ", (template or "")[:MAX_GOAL_LEN].lower())
    raw_toks = re.findall(r"__slot__|[a-z0-9_+#.-]+", clean)
    out: list[str] = []
    for t in raw_toks:
        if t == "__slot__":
            out.append(t)
            continue
        t_strip = t.strip("._+-")
        if not t_strip or not any(c.isalnum() for c in t_strip):
            continue
        if t_strip in _STOP_WORDS:
            continue
        out.append(t_strip)
    return out


def _normalize_fuzzy_tokens(tokens: list[str]) -> list[str]:
    return [_FUZZY_VERB_SYNONYMS.get(t, t) for t in tokens]


def _extract_number_tokens(tokens: list[str]) -> list[str]:
    """Extract digit-bearing tokens and number words in order for hard-gate comparison."""
    nums: list[str] = []
    for t in tokens:
        if t == "__slot__":
            continue
        if any(c.isdigit() for c in t) or t in _NUMBER_WORDS:
            nums.append(t)
    return nums


def _has_polarity_or_negation_diff(toks_a: set[str], toks_b: set[str]) -> bool:
    diff = toks_a ^ toks_b
    for tok in diff:
        if tok in _NEGATION_OR_POLARITY_TOKENS:
            return True
        if len(tok) >= 4 and (tok.startswith("un") or tok.startswith("dis") or tok.startswith("non")):
            return True
    return False


def _non_slot_quoted_labels(template: str) -> set[str]:
    out: set[str] = set()
    for q in _quoted_phrases((template or "")[:MAX_GOAL_LEN]):
        q_clean = q.strip().lower()
        if q_clean and not _SLOT_TOKEN_RE.search(q_clean):
            out.add(q_clean)
    return out


def _has_antonym_conflict(toks_a: set[str], toks_b: set[str]) -> bool:
    for left, right in ANTONYM_PAIRS:
        a_left = bool(toks_a & left)
        a_right = bool(toks_a & right)
        b_left = bool(toks_b & left)
        b_right = bool(toks_b & right)
        if (a_left and b_right and not a_right and not b_left) or (a_right and b_left and not a_left and not b_right):
            return True
    return False


def bind_slots_for_recipe(
    recipe: dict[str, Any],
    incoming_slots: dict[str, str],
    explicit_text_inputs: dict[str, str],
    template_extracted: dict[str, str] | None = None,
) -> dict[str, str] | None:
    """
    Resolve all required slots of `recipe` from explicit text_inputs, exact
    template extraction, or goal parameterisation. Returns None if any required
    slot cannot be unambiguously bound (fail closed).
    """
    required = list(recipe.get("slots") or [])
    if not required:
        return {}

    merged: dict[str, str] = {}
    merged.update(incoming_slots)
    if template_extracted:
        merged.update(template_extracted)
    merged.update(explicit_text_inputs)

    bound: dict[str, str] = {}
    missing: list[str] = []
    for s in required:
        if s in merged and merged[s] != "":
            bound[s] = merged[s]
        else:
            missing.append(s)

    if not missing:
        return bound

    # Safe single-slot fallback: if exactly 1 required slot is missing and
    # exactly 1 unused value was supplied, bind it unambiguously.
    unused = {k: v for k, v in merged.items() if k not in bound and v != ""}
    if len(missing) == 1 and len(unused) == 1:
        bound[missing[0]] = next(iter(unused.values()))
        return bound

    # Positional fallback if counts match exactly (e.g. text_0 / text_1)
    if len(missing) == len(unused) and len(missing) > 0:
        # Only bind positionally if all unused keys look generic (text_N / value_N / slot_N)
        if all(re.match(r"^(?:text|value|slot)_\d+$", k) for k in unused):
            for s, v in zip(missing, unused.values()):
                bound[s] = v
            return bound

    return None


# ---------------------------------------------------------------------------
# Privacy scrubbing & recipe validation
# ---------------------------------------------------------------------------

def _looks_like_sensitive_or_content_label(label: str, role: str = "") -> bool:
    """
    Identify on-screen labels that carry personal/sensitive data or arbitrary
    user content (email subjects, chat/medical rows, tokens, etc.).
    """
    s = sanitize_short_label(label, MAX_LABEL_LEN)
    if not s:
        return False
    if _EMAIL_RE.search(s) or _SECRET_TOKEN_RE.search(s) or SENSITIVE_FIELD_RE.search(s):
        return True
    if "?" in s and ("=" in s or "http://" in s.lower() or "https://" in s.lower()):
        return True
    role_c = canonical_role(role)
    if role_c in CONTENT_ROLES:
        if len(s) > 32:
            return True
        if "@" in s or any(c.isdigit() for c in s):
            return True
        if ("\u2013" in s or "\u2014" in s or " - " in s) and len(s.split()) >= 3:
            return True
        if len(s.split()) > 4:
            return True
    return False


def _matches_forbidden_string(text: str, forbidden_multi: list[str], forbidden_single_pats: list[tuple[str, re.Pattern[str]]]) -> str | None:
    low = text.lower()
    for val in forbidden_multi:
        if val in low:
            return val
    for val, pat in forbidden_single_pats:
        if pat.search(low):
            return val
    return None


_STRUCTURAL_VALUE_KEYS = frozenset({"role", "source", "action", "type", "route", "kind", "direction", "slot", "slots", "key", "keys"})


def _contains_forbidden_value(
    obj: Any,
    forbidden_multi: list[str],
    forbidden_single_pats: list[tuple[str, re.Pattern[str]]] | None = None,
) -> str | None:
    """Recursively check if any forbidden typed value (including 1-char) leaked into obj."""
    single_pats = forbidden_single_pats or []
    if not forbidden_multi and not single_pats:
        return None
    if isinstance(obj, str):
        return _matches_forbidden_string(obj, forbidden_multi, single_pats)
    if isinstance(obj, dict):
        for k, v in obj.items():
            # Never compare hash digests against 1-char literals
            if k in ("id", "app_key", "name_hash", "schema_version"):
                if forbidden_multi and isinstance(v, str):
                    low = v.lower()
                    for val in forbidden_multi:
                        if val in low:
                            return val
                continue
            # Dict keys and closed-vocabulary values (role/source/action/type/route/kind/...) are schema, never user
            # text. Scanning them made a typed value such as "bob" refuse every recipe with a `combobox` target.
            if k in _STRUCTURAL_VALUE_KEYS:
                continue
            hit = _contains_forbidden_value(v, forbidden_multi, single_pats)
            if hit:
                return hit
        return None
    if isinstance(obj, list):
        for item in obj:
            hit = _contains_forbidden_value(item, forbidden_multi, single_pats)
            if hit:
                return hit
        return None
    return None


def _scrub_forbidden_from_recipe(
    recipe: dict[str, Any], forbidden_raw: list[str], *, require_final_effect: bool = False
) -> dict[str, Any]:
    """
    Ensure NO typed value (including 1-char inputs), URL query string, or
    sensitive/content-bearing row label is ever persisted in plaintext on disk.
    """
    forbidden_multi = [v.strip().lower() for v in forbidden_raw if isinstance(v, str) and len(v.strip()) >= 2]
    forbidden_single_vals = sorted({v.strip().lower() for v in forbidden_raw if isinstance(v, str) and len(v.strip()) == 1})
    forbidden_single_pats: list[tuple[str, re.Pattern[str]]] = [
        (val, re.compile(rf"(?<![a-z0-9_]){re.escape(val)}(?![a-z0-9_])", re.IGNORECASE))
        for val in forbidden_single_vals
    ]

    def _is_forbidden_text(s: str) -> bool:
        return _matches_forbidden_string(s, forbidden_multi, forbidden_single_pats) is not None

    def _clean_container_path(items: list[str]) -> list[str]:
        cleaned: list[str] = []
        for entry in items:
            s = str(entry)
            if _is_forbidden_text(s):
                continue
            role_part, _, label_part = s.partition(":")
            if label_part:
                if _looks_like_sensitive_or_content_label(label_part, role_part):
                    continue
            elif _looks_like_sensitive_or_content_label(s, ""):
                continue
            cleaned.append(s)
        return cleaned

    redacted_content_labels: list[str] = []

    # Scrub step targets, expectations, clauses, and container paths
    for step in recipe.get("steps") or []:
        tgt = step.get("target")
        if isinstance(tgt, dict):
            if isinstance(tgt.get("container_path"), list):
                tgt["container_path"] = _clean_container_path(tgt["container_path"])
            raw_name = str(tgt.get("name") or "")
            role_c = canonical_role(tgt.get("role"))
            if raw_name:
                if _is_forbidden_text(raw_name):
                    tgt["name"] = ""
                elif _looks_like_sensitive_or_content_label(raw_name, role_c):
                    # Store a one-way hash instead of raw personal/content text
                    tgt["name_hash"] = _hash_label(raw_name)
                    tgt["name"] = ""
                    redacted_content_labels.append(raw_name.strip().lower())
        if isinstance(step.get("expect"), list):
            clean_exp = []
            for ex in step["expect"]:
                if _contains_forbidden_value(ex, forbidden_multi, forbidden_single_pats) is not None:
                    continue
                if isinstance(ex, dict) and ex.get("name") and _looks_like_sensitive_or_content_label(str(ex["name"]), str(ex.get("role") or "")):
                    continue
                if isinstance(ex, dict) and ex.get("text") and _looks_like_sensitive_or_content_label(str(ex["text"]), ""):
                    continue
                clean_exp.append(ex)
            step["expect"] = clean_exp
        if step.get("clause") and _is_forbidden_text(str(step["clause"])):
            step.pop("clause", None)

    # Scrub post_condition
    if isinstance(recipe.get("post_condition"), list):
        clean_pc = []
        for pc in recipe["post_condition"]:
            if _contains_forbidden_value(pc, forbidden_multi, forbidden_single_pats) is not None:
                continue
            if isinstance(pc, dict) and pc.get("name") and _looks_like_sensitive_or_content_label(str(pc["name"]), str(pc.get("role") or "")):
                continue
            if isinstance(pc, dict) and pc.get("text") and _looks_like_sensitive_or_content_label(str(pc["text"]), ""):
                continue
            clean_pc.append(pc)
        recipe["post_condition"] = clean_pc

    # Never allow query strings in app_identity
    ai = recipe.get("app_identity")
    if isinstance(ai, dict) and ai.get("kind") == "browser":
        if "?" in str(ai.get("path_pattern") or ""):
            ai["path_pattern"] = str(ai["path_pattern"]).split("?", 1)[0]
        if "#" in str(ai.get("path_pattern") or ""):
            ai["path_pattern"] = str(ai["path_pattern"]).split("#", 1)[0]

    # Verify every targeted step still has a valid identifier (name, name_hash, or cdp_selector)
    for step in recipe.get("steps") or []:
        act = str(step.get("action") or "")
        if act in ("click", "set_value", "type_text", "browser_click", "browser_type", "browser_select"):
            tgt = step.get("target")
            if not isinstance(tgt, dict) or (
                not str(tgt.get("name") or "").strip()
                and not str(tgt.get("name_hash") or "").strip()
                and not str(tgt.get("cdp_selector") or "").strip()
            ):
                raise ValueError("Refusing to persist recipe step with empty target after scrubbing.")

    # The final step must still carry at least one effect check after scrubbing (see TracingExecutor.finalize...)
    steps_after = recipe.get("steps") or []
    if require_final_effect and steps_after and not steps_after[-1].get("expect"):
        raise ValueError("Refusing to persist recipe whose final step has no effect check.")

    # Refuse if a redacted content label leaked into goal_template
    gtpl_low = str(recipe.get("goal_template") or "").lower()
    for content_lbl in redacted_content_labels:
        if len(content_lbl) >= 4 and content_lbl in gtpl_low:
            raise ValueError("Refusing to persist recipe containing redacted content in goal_template.")

    # Final hard assertion: never persist any forbidden literal typed value (including 1-char)
    leaked = _contains_forbidden_value(recipe, forbidden_multi, forbidden_single_pats)
    if leaked is not None:
        raise ValueError("Refusing to persist recipe containing a literal typed value.")
    return recipe


def _recipe_id_for(app_key: str, goal_template: str) -> str:
    h = hashlib.sha256(f"{app_key}\n{goal_template}".encode("utf-8")).hexdigest()[:12]
    return f"rcp_{h}"


# ---------------------------------------------------------------------------
# Persistent atomic store (0700 dir, 0600 file, flock, LRU, quarantine)
# ---------------------------------------------------------------------------

class MemoryStore:
    """
    Thread-safe and multi-process-safe persistent recipe store.

    - Newly created directory mode: 0o700 (never chmods pre-existing user dirs)
    - Store & lock file mode: 0o600 (O_NOFOLLOW + fstat symlink refusal)
    - Writes: atomic temp file + fsync + os.replace under fcntl.flock
    - Recovery: corrupt JSON files are moved aside uniquely (bounded count)
    """

    def __init__(
        self,
        store_path: Path | str | None = None,
        *,
        max_recipes: int | None = None,
        quarantine_threshold: int | None = None,
        fuzzy_min_jaccard: float = DEFAULT_FUZZY_MIN_JACCARD,
        fuzzy_min_seq: float = DEFAULT_FUZZY_MIN_SEQ,
        fuzzy_min_score: float = DEFAULT_FUZZY_MIN_SCORE,
        fuzzy_min_margin: float = DEFAULT_FUZZY_MIN_MARGIN,
    ):
        env_path = os.environ.get("OMARCHY_CUA_MEMORY_FILE", "").strip()
        if store_path is not None:
            self.path = validate_store_path(store_path)
        elif env_path:
            self.path = validate_store_path(env_path)
        else:
            self.path = DEFAULT_STORE_FILE
        self.dir = self.path.parent
        self.lock_path = self.dir / f"{self.path.name}.lock"

        env_max = os.environ.get("OMARCHY_CUA_MEMORY_MAX_RECIPES", "").strip()
        self.max_recipes = max(
            1,
            _safe_int(max_recipes if max_recipes is not None else (env_max if env_max.isdigit() else DEFAULT_MAX_RECIPES), DEFAULT_MAX_RECIPES),
        )
        env_q = os.environ.get("OMARCHY_CUA_MEMORY_QUARANTINE_FAILURES", "").strip()
        self.quarantine_threshold = max(
            1,
            _safe_int(quarantine_threshold if quarantine_threshold is not None else (env_q if env_q.isdigit() else DEFAULT_QUARANTINE_FAILURES), DEFAULT_QUARANTINE_FAILURES),
        )
        self.fuzzy_min_jaccard = float(fuzzy_min_jaccard)
        self.fuzzy_min_seq = float(fuzzy_min_seq)
        self.fuzzy_min_score = float(fuzzy_min_score)
        self.fuzzy_min_margin = float(fuzzy_min_margin)

    def _ensure_secure_dir(self) -> None:
        # Walk missing directories and create ONLY missing ones with 0o700; never chmod pre-existing dirs (e.g. $HOME)
        missing: list[Path] = []
        cur = self.dir
        while not cur.exists() and not cur.is_symlink():
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        if cur.is_symlink() and cur == self.dir:
            raise PermissionError(f"Refusing symlink memory directory: {self.dir}")
        for d in reversed(missing):
            try:
                os.mkdir(d, 0o700)
                os.chmod(d, 0o700)
            except FileExistsError:
                pass

        # TOCTOU-safe verification that self.dir is a real directory, not a symlink
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            dfd = os.open(str(self.dir), dir_flags)
            try:
                st = os.fstat(dfd)
                if not stat.S_ISDIR(st.st_mode):
                    raise PermissionError(f"Memory directory is not a directory: {self.dir}")
            finally:
                os.close(dfd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PermissionError(f"Refusing symlink memory directory: {self.dir}") from exc
            raise

        # Check store file isn't a symlink
        try:
            st_p = os.lstat(self.path)
            if stat.S_ISLNK(st_p.st_mode):
                raise PermissionError(f"Refusing symlink recipe store file: {self.path}")
        except FileNotFoundError:
            pass

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self._ensure_secure_dir()
        with _PROCESS_STORE_LOCK:
            lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(str(self.lock_path), lock_flags, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PermissionError(f"Refusing symlink recipe lock file: {self.lock_path}") from exc
                raise
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise PermissionError(f"Refusing non-regular recipe lock file: {self.lock_path}")
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _empty_doc(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "updated_at": round(time.time(), 3),
            "access_seq": 0,
            "recipes": {},
        }

    def _quarantine_corrupt_file_unlocked(self) -> None:
        try:
            st = os.lstat(self.path)
            if stat.S_ISREG(st.st_mode):
                backup = self.dir / f"{self.path.name}.corrupt.{time.time_ns()}.{secrets.token_hex(3)}"
                os.replace(self.path, backup)
                try:
                    os.chmod(backup, 0o600)
                except OSError:
                    pass
                # Prune oldest corrupt backups to stay bounded
                backups = sorted(
                    self.dir.glob(f"{self.path.name}.corrupt.*"),
                    key=lambda p: p.name,
                )
                if len(backups) > MAX_CORRUPT_BACKUPS:
                    for old in backups[: len(backups) - MAX_CORRUPT_BACKUPS]:
                        try:
                            old.unlink()
                        except OSError:
                            pass
        except OSError:
            pass

    def _load_unlocked(self) -> dict[str, Any]:
        read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(self.path), read_flags)
        except FileNotFoundError:
            return self._empty_doc()
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PermissionError(f"Refusing symlink recipe store file: {self.path}") from exc
            raise

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError(f"Refusing non-regular recipe store file: {self.path}")
            if st.st_size > MAX_STORE_BYTES:
                os.close(fd)
                fd = -1
                self._quarantine_corrupt_file_unlocked()
                return self._empty_doc()
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                fd = -1
                raw = fh.read(MAX_STORE_BYTES + 1)
            data = json.loads(raw)
        except PermissionError:
            if fd >= 0:
                os.close(fd)
            raise
        except Exception:
            if fd >= 0:
                os.close(fd)
            self._quarantine_corrupt_file_unlocked()
            return self._empty_doc()

        if not isinstance(data, dict) or not isinstance(data.get("recipes"), dict):
            self._quarantine_corrupt_file_unlocked()
            return self._empty_doc()

        # Filter out individually malformed entries rather than dropping valid recipes
        clean_recipes: dict[str, dict[str, Any]] = {}
        for rid, rec in data["recipes"].items():
            if (
                is_valid_recipe_id(rid)
                and isinstance(rec, dict)
                and isinstance(rec.get("goal_template"), str)
                and isinstance(rec.get("app_identity"), dict)
                and isinstance(rec.get("steps"), list)
                and all(isinstance(st_item, dict) for st_item in rec["steps"])
                and isinstance(rec.get("stats"), dict)
            ):
                clean_recipes[rid] = rec
        return {
            "schema_version": SCHEMA_VERSION,
            "updated_at": _safe_float(data.get("updated_at"), round(time.time(), 3)),
            "access_seq": max(0, _safe_int(data.get("access_seq"), 0)),
            "recipes": clean_recipes,
        }

    def _next_seq(self, doc: dict[str, Any]) -> int:
        seq = _safe_int(doc.get("access_seq"), 0) + 1
        doc["access_seq"] = seq
        return seq

    def _save_unlocked(self, doc: dict[str, Any]) -> None:
        self._ensure_secure_dir()
        doc["schema_version"] = SCHEMA_VERSION
        doc["updated_at"] = round(time.time(), 3)

        # LRU eviction if over cap (uses monotonic access_seq + timestamp)
        recipes: dict[str, dict[str, Any]] = doc.get("recipes") or {}
        if len(recipes) > self.max_recipes:
            ranked = sorted(
                recipes.items(),
                key=lambda kv: (
                    _safe_int((kv[1].get("stats") or {}).get("last_used_seq"), 0),
                    _safe_float((kv[1].get("stats") or {}).get("last_used_at"), 0.0),
                    0 if (kv[1].get("stats") or {}).get("quarantined") else 1,
                ),
            )
            excess = len(recipes) - self.max_recipes
            for rid, _ in ranked[:excess]:
                recipes.pop(rid, None)

        fd, tmp_name = tempfile.mkstemp(prefix=".recipes-", suffix=".tmp", dir=str(self.dir))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            # Refuse to replace an existing symlink
            try:
                if stat.S_ISLNK(os.lstat(self.path).st_mode):
                    raise PermissionError(f"Refusing symlink recipe store file: {self.path}")
            except FileNotFoundError:
                pass
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------
    # Public CRUD + lookup + hygiene operations
    # ------------------------------------------------------------------

    def record(
        self,
        *,
        goal: str,
        app_identity: dict[str, Any],
        steps: list[dict[str, Any]],
        post_condition: list[dict[str, Any]],
        text_inputs: dict[str, str] | None = None,
        observed_typed: list[tuple[str, str]] | None = None,
        baseline_elapsed_ms: int = 0,
        baseline_decider_ms: int = 0,
        goal_template_override: str | None = None,
        require_final_effect: bool = False,
    ) -> dict[str, Any]:
        """Store or replace a verified recipe (scrubbing all typed values).

        `require_final_effect`: refuse a recipe whose final step has no effect check left after scrubbing (replay could
        not confirm the last action). The live recorder always sets it."""
        if len(str(goal or "")) > MAX_GOAL_LEN:
            raise ValueError("Goal exceeds maximum supported length for recording.")
        akey = app_identity_key(app_identity)
        if not akey:
            raise ValueError("Valid app_identity is required to record a recipe.")
        if not steps:
            raise ValueError("At least one semantic step is required to record a recipe.")

        goal_template, extracted_slots = parameterize_goal(
            goal,
            text_inputs=text_inputs,
            observed_typed=observed_typed,
        )
        if goal_template_override:
            goal_template = goal_template_override

        # Collect slot names referenced by template or steps
        slot_names: list[str] = []
        for s in _SLOT_TOKEN_RE.findall(goal_template):
            if s not in slot_names:
                slot_names.append(s)
        for st in steps:
            s = st.get("slot")
            if isinstance(s, str) and s and s not in slot_names:
                slot_names.append(s)

        # Strip forbidden ephemeral fields (tokens, refs, raw pixel coords, literal values)
        sanitized_steps: list[dict[str, Any]] = []
        for idx, st in enumerate(steps):
            clean_st: dict[str, Any] = {
                "index": idx,
                "action": str(st.get("action") or ""),
            }
            if st.get("slot"):
                clean_st["slot"] = sanitize_slot_name(str(st["slot"]))
            if st.get("key"):
                clean_st["key"] = sanitize_short_label(str(st["key"]), 32)
            if isinstance(st.get("keys"), list):
                clean_st["keys"] = [sanitize_short_label(str(k), 24) for k in st["keys"][:6]]
            if st.get("direction"):
                clean_st["direction"] = str(st["direction"])
            if st.get("amount") is not None:
                clean_st["amount"] = _safe_int(st["amount"], 4)
            if st.get("clause"):
                clean_st["clause"] = sanitize_short_label(str(st["clause"]), 120)
            if st.get("route"):
                clean_st["route"] = sanitize_short_label(str(st["route"]), 32)
            if isinstance(st.get("target"), dict):
                t = st["target"]
                clean_t: dict[str, Any] = {
                    "source": str(t.get("source") or "ax"),
                    "role": canonical_role(t.get("role")),
                    "name": sanitize_short_label(t.get("name"), 100),
                }
                if t.get("name_hash"):
                    clean_t["name_hash"] = sanitize_short_label(str(t["name_hash"]), 80)
                if isinstance(t.get("container_path"), list) and t["container_path"]:
                    clean_t["container_path"] = [
                        sanitize_short_label(str(c), 60) for c in t["container_path"][:6] if str(c).strip()
                    ]
                if t.get("nth") is not None:
                    clean_t["nth"] = max(0, _safe_int(t["nth"], 0))
                if t.get("cdp_selector"):
                    clean_t["cdp_selector"] = sanitize_short_label(str(t["cdp_selector"]), 160)
                if isinstance(t.get("preconditions"), dict) and t["preconditions"]:
                    clean_pre: dict[str, Any] = {}
                    for pk in ("enabled", "checked", "selected"):
                        if pk in t["preconditions"] and t["preconditions"][pk] is not None:
                            clean_pre[pk] = bool(t["preconditions"][pk])
                    if clean_pre:
                        clean_t["preconditions"] = clean_pre
                clean_st["target"] = clean_t
            if isinstance(st.get("expect"), list) and st["expect"]:
                clean_st["expect"] = st["expect"][:4]
            sanitized_steps.append(clean_st)

        rid = _recipe_id_for(akey, goal_template)
        now = round(time.time(), 3)

        # Evaluate destructiveness across goal, slot values, steps, and post_conditions
        destructive_hits = detect_destructive_goal(goal, text_inputs=text_inputs)
        for h in detect_destructive_steps(sanitized_steps, post_condition):
            if h not in destructive_hits:
                destructive_hits.append(h)

        forbidden_vals: list[str] = []
        for v in (text_inputs or {}).values():
            forbidden_vals.append(str(v))
        for _, v in (observed_typed or []):
            forbidden_vals.append(str(v))
        for v in extracted_slots.values():
            forbidden_vals.append(str(v))

        with self._locked():
            doc = self._load_unlocked()
            prev = doc["recipes"].get(rid)
            prev_stats = (prev.get("stats") or {}) if isinstance(prev, dict) else {}
            was_quarantined = bool(prev_stats.get("quarantined"))
            seq = self._next_seq(doc)

            recipe: dict[str, Any] = {
                "id": rid,
                "schema_version": SCHEMA_VERSION,
                "app_identity": dict(app_identity),
                "app_key": akey,
                "goal_template": goal_template,
                "slots": slot_names,
                "destructive": bool(destructive_hits),
                "steps": sanitized_steps,
                "post_condition": list(post_condition or [])[:8],
                "stats": {
                    "success_count": 0 if was_quarantined else _safe_int(prev_stats.get("success_count"), 0),
                    "failure_count": 0 if was_quarantined else _safe_int(prev_stats.get("failure_count"), 0),
                    "consecutive_failures": 0,
                    "quarantined": False,
                    "quarantined_reason": "",
                    "baseline_elapsed_ms": max(0, _safe_int(baseline_elapsed_ms, 0)),
                    "baseline_decider_ms": max(0, _safe_int(baseline_decider_ms, 0)),
                    "avg_replay_ms": _safe_int(prev_stats.get("avg_replay_ms"), 0),
                    "total_time_saved_ms": _safe_int(prev_stats.get("total_time_saved_ms"), 0),
                    "created_at": _safe_float(prev_stats.get("created_at"), now) if not was_quarantined else now,
                    "updated_at": now,
                    "last_used_at": now,
                    "last_used_seq": seq,
                },
            }
            recipe = _scrub_forbidden_from_recipe(recipe, forbidden_vals, require_final_effect=require_final_effect)
            doc["recipes"][rid] = recipe
            self._save_unlocked(doc)
            return recipe

    def match(
        self,
        goal: str,
        app_identity: dict[str, Any],
        text_inputs: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """
        Match `goal` + `app_identity` against non-quarantined recipes.
        Pass 1: Exact normalized match (direct or template-pattern).
        Pass 2: Conservative fuzzy match (same app identity, exact content-token
        multiset modulo pure filler stop words / safe UI verb synonyms, no
        polarity/negation/antonym/number/label conflict, unambiguous margin).
        Returns `{recipe, match_type, score, bound_slots}` or None.
        """
        if not goal or len(str(goal)) > MAX_GOAL_LEN:
            return None
        akey = app_identity_key(app_identity)
        if not akey:
            return None

        explicit_inputs = normalize_text_inputs(text_inputs)
        incoming_template, incoming_slots = parameterize_goal(goal, text_inputs=explicit_inputs)

        with self._locked():
            doc = self._load_unlocked()
            candidates = [
                r
                for r in (doc.get("recipes") or {}).values()
                if r.get("app_key") == akey and not (r.get("stats") or {}).get("quarantined")
            ]

        if not candidates:
            return None

        # Pass 1: Exact normalized match (direct equality or template regex capture)
        exact_matches: list[tuple[dict[str, Any], dict[str, str]]] = []
        for rec in candidates:
            tpl = str(rec.get("goal_template") or "")
            if tpl == incoming_template:
                bound = bind_slots_for_recipe(rec, incoming_slots, explicit_inputs)
                if bound is not None:
                    exact_matches.append((rec, bound))
                    continue
            extracted = extract_slots_from_template(goal, tpl)
            if extracted is not None:
                bound = bind_slots_for_recipe(rec, incoming_slots, explicit_inputs, template_extracted=extracted)
                if bound is not None:
                    exact_matches.append((rec, bound))

        if exact_matches:
            exact_matches.sort(
                key=lambda rb: (
                    _safe_int((rb[0].get("stats") or {}).get("success_count"), 0),
                    _safe_float((rb[0].get("stats") or {}).get("last_used_at"), 0.0),
                ),
                reverse=True,
            )
            best_rec, best_bound = exact_matches[0]
            return {
                "recipe": best_rec,
                "match_type": "exact",
                "score": 1.0,
                "bound_slots": best_bound,
            }

        # Pass 2: Conservative fuzzy match (same app_identity already enforced)
        in_toks = _content_tokens(incoming_template)
        in_norm_toks = _normalize_fuzzy_tokens(in_toks)
        in_tok_set = set(in_toks)
        in_norm_counter = Counter(in_norm_toks)
        in_nums = _extract_number_tokens(in_toks)
        in_skel = " ".join(in_norm_toks)
        in_quotes = _non_slot_quoted_labels(incoming_template)
        if not in_tok_set:
            return None

        scored: list[tuple[float, dict[str, Any], dict[str, str]]] = []
        for rec in candidates:
            tpl = str(rec.get("goal_template") or "")
            bound = bind_slots_for_recipe(rec, incoming_slots, explicit_inputs)
            if bound is None:
                continue

            rec_toks = _content_tokens(tpl)
            rec_norm_toks = _normalize_fuzzy_tokens(rec_toks)
            rec_tok_set = set(rec_toks)
            if not rec_tok_set:
                continue

            # Hard gate 1: antonym / negation / polarity conflict -> reject immediately
            if _has_antonym_conflict(in_tok_set, rec_tok_set) or _has_polarity_or_negation_diff(in_tok_set, rec_tok_set):
                continue

            # Hard gate 2: number tokens & number words MUST match identically
            if in_nums != _extract_number_tokens(rec_toks):
                continue

            # Hard gate 3: no differing content tokens or token counts (modulo pure stop words & narrow safe UI verbs)
            # This guarantees different target objects, adjectives, values, or counts NEVER fuzzy-match!
            if in_norm_counter != Counter(rec_norm_toks):
                continue

            # Hard gate 4: quoted UI label preservation
            rec_quotes = _non_slot_quoted_labels(tpl)
            step_names = {
                str((st.get("target") or {}).get("name") or "").strip().lower()
                for st in (rec.get("steps") or [])
                if (st.get("target") or {}).get("name")
            }
            known_rec_labels = rec_quotes | step_names
            if in_quotes and not all(
                any(q == rl or q in rl or rl in q for rl in known_rec_labels) for q in in_quotes
            ):
                continue
            if rec_quotes and in_quotes and not all(
                any(rq == iq or rq in iq or iq in rq for iq in in_quotes) for rq in rec_quotes
            ):
                continue

            # Hard gate 5: slot count compatibility
            in_slot_count = len(_SLOT_TOKEN_RE.findall(incoming_template))
            rec_slot_count = len(_SLOT_TOKEN_RE.findall(tpl))
            if (in_slot_count == 0) != (rec_slot_count == 0) and not explicit_inputs:
                continue

            # Similarity scores
            in_norm_set = set(in_norm_toks)
            rec_norm_set = set(rec_norm_toks)
            inter = len(in_norm_set & rec_norm_set)
            union = len(in_norm_set | rec_norm_set)
            jaccard = inter / max(union, 1)
            rec_skel = " ".join(rec_norm_toks)
            seq_ratio = SequenceMatcher(None, in_skel, rec_skel).ratio()
            combined = 0.55 * jaccard + 0.45 * seq_ratio

            if (
                jaccard >= self.fuzzy_min_jaccard
                and seq_ratio >= self.fuzzy_min_seq
                and combined >= self.fuzzy_min_score
            ):
                scored.append((combined, rec, bound))

        if not scored:
            return None

        scored.sort(key=lambda x: x[0], reverse=True)
        # Hard gate 6: ambiguity margin check — when in doubt, do not match!
        if len(scored) >= 2 and (scored[0][0] - scored[1][0]) < self.fuzzy_min_margin:
            return None

        best_score, best_rec, best_bound = scored[0]
        return {
            "recipe": best_rec,
            "match_type": "fuzzy",
            "score": round(best_score, 4),
            "bound_slots": best_bound,
        }

    def mark_replay_success(self, recipe_id: str, replay_ms: int) -> dict[str, Any] | None:
        rid = str(recipe_id or "").strip()
        if not is_valid_recipe_id(rid):
            return None
        with self._locked():
            doc = self._load_unlocked()
            rec = doc["recipes"].get(rid)
            if not rec:
                return None
            stats = rec.setdefault("stats", {})
            prev_succ = _safe_int(stats.get("success_count"), 0)
            prev_avg = _safe_int(stats.get("avg_replay_ms"), 0)
            new_succ = prev_succ + 1
            new_avg = round(((prev_avg * prev_succ) + max(0, _safe_int(replay_ms, 0))) / new_succ)
            baseline = _safe_int(stats.get("baseline_elapsed_ms"), 0)
            saved = max(0, baseline - max(0, _safe_int(replay_ms, 0)))
            now = round(time.time(), 3)
            stats["success_count"] = new_succ
            stats["consecutive_failures"] = 0
            stats["quarantined"] = False
            stats["quarantined_reason"] = ""
            stats["avg_replay_ms"] = new_avg
            stats["total_time_saved_ms"] = _safe_int(stats.get("total_time_saved_ms"), 0) + saved
            stats["last_used_at"] = now
            stats["last_used_seq"] = self._next_seq(doc)
            self._save_unlocked(doc)
            return rec

    def mark_replay_failure(self, recipe_id: str, reason: str = "") -> dict[str, Any] | None:
        rid = str(recipe_id or "").strip()
        if not is_valid_recipe_id(rid):
            return None
        with self._locked():
            doc = self._load_unlocked()
            rec = doc["recipes"].get(rid)
            if not rec:
                return None
            stats = rec.setdefault("stats", {})
            stats["failure_count"] = _safe_int(stats.get("failure_count"), 0) + 1
            consec = _safe_int(stats.get("consecutive_failures"), 0) + 1
            stats["consecutive_failures"] = consec
            stats["last_used_at"] = round(time.time(), 3)
            stats["last_used_seq"] = self._next_seq(doc)
            if consec >= self.quarantine_threshold:
                stats["quarantined"] = True
                stats["quarantined_reason"] = sanitize_short_label(reason or "consecutive_failures", 80)
            self._save_unlocked(doc)
            return rec

    def list_recipes(
        self,
        *,
        app_id: str | None = None,
        include_quarantined: bool = True,
        limit: int = 100,
    ) -> dict[str, Any]:
        with self._locked():
            doc = self._load_unlocked()
            all_recs = list((doc.get("recipes") or {}).values())

        filter_aid = sanitize_app_id(app_id) if app_id else ""
        items: list[dict[str, Any]] = []
        total_quarantined = 0
        total_hits = 0
        total_saved_ms = 0

        for r in all_recs:
            st = r.get("stats") or {}
            q = bool(st.get("quarantined"))
            if q:
                total_quarantined += 1
            total_hits += _safe_int(st.get("success_count"), 0)
            total_saved_ms += _safe_int(st.get("total_time_saved_ms"), 0)
            if not include_quarantined and q:
                continue
            if filter_aid and sanitize_app_id((r.get("app_identity") or {}).get("app_id")) != filter_aid:
                continue
            items.append(
                {
                    "id": r.get("id"),
                    "app_identity": r.get("app_identity"),
                    "goal_template": r.get("goal_template"),
                    "slots": r.get("slots") or [],
                    "step_count": len(r.get("steps") or []),
                    "success_count": _safe_int(st.get("success_count"), 0),
                    "failure_count": _safe_int(st.get("failure_count"), 0),
                    "consecutive_failures": _safe_int(st.get("consecutive_failures"), 0),
                    "quarantined": q,
                    "baseline_elapsed_ms": _safe_int(st.get("baseline_elapsed_ms"), 0),
                    "avg_replay_ms": _safe_int(st.get("avg_replay_ms"), 0),
                    "last_used_at": st.get("last_used_at"),
                }
            )

        items.sort(key=lambda x: _safe_float(x.get("last_used_at"), 0.0), reverse=True)
        return {
            "total_recipes": len(all_recs),
            "quarantined_recipes": total_quarantined,
            "total_replay_hits": total_hits,
            "total_time_saved_ms": total_saved_ms,
            "max_recipes": self.max_recipes,
            "quarantine_threshold": self.quarantine_threshold,
            "recipes": items[: max(1, _safe_int(limit, 100))],
        }

    def inspect_recipe(self, recipe_id: str) -> dict[str, Any] | None:
        rid = str(recipe_id or "").strip()
        if not is_valid_recipe_id(rid):
            return None
        with self._locked():
            doc = self._load_unlocked()
            rec = (doc.get("recipes") or {}).get(rid)
            return json.loads(json.dumps(rec)) if rec else None

    def forget_recipe(self, recipe_id: str) -> bool:
        rid = str(recipe_id or "").strip()
        if not is_valid_recipe_id(rid):
            return False
        with self._locked():
            doc = self._load_unlocked()
            if rid not in (doc.get("recipes") or {}):
                return False
            doc["recipes"].pop(rid, None)
            self._save_unlocked(doc)
            return True

    def clear(self, *, app_id: str | None = None, quarantined_only: bool = False) -> int:
        with self._locked():
            doc = self._load_unlocked()
            recipes = doc.get("recipes") or {}
            filter_aid = sanitize_app_id(app_id) if app_id else ""
            to_remove: list[str] = []
            for rid, r in recipes.items():
                if quarantined_only and not (r.get("stats") or {}).get("quarantined"):
                    continue
                if filter_aid and sanitize_app_id((r.get("app_identity") or {}).get("app_id")) != filter_aid:
                    continue
                to_remove.append(rid)
            for rid in to_remove:
                recipes.pop(rid, None)
            if to_remove or not self.path.exists():
                self._save_unlocked(doc)
            return len(to_remove)


# ---------------------------------------------------------------------------
# Telemetry integration (strictly additive & backwards-compatible)
# ---------------------------------------------------------------------------

def record_memory_telemetry(
    *,
    event: str,
    ok: bool,
    latency_ms: int = 0,
    time_saved_ms: int = 0,
    app_class: str = "",
    mode: str = "auto",
    path: Path | None = None,
) -> None:
    """
    Record privacy-safe muscle memory metrics via the existing telemetry API.
    - Replay hits/fallbacks emit a standard `record_decision_event` with
      `backend="trace-memory"` and `bypassed=True`.
    - Additively updates a top-level `"memory"` counters block in telemetry.json.
    """
    try:
        if event in ("replay_hit", "replay_fallback", "replay_error"):
            record_decision_event(
                mode=mode,
                backend="trace-memory",
                model="recipe-v1",
                latency_ms=max(0, int(latency_ms)),
                action=event,
                ok=bool(ok),
                bypassed=(event == "replay_hit"),
                failover=(event == "replay_fallback"),
                app_class=sanitize_app_id(app_class) or "desktop",
                path=path,
            )
        with _TELEMETRY_LOCK:
            st = read_telemetry(path)
            mem = st.setdefault(
                "memory",
                {
                    "hits": 0,
                    "misses": 0,
                    "replays_ok": 0,
                    "replays_failed": 0,
                    "fallbacks": 0,
                    "recipes_recorded": 0,
                    "destructive_refused": 0,
                    "time_saved_ms": 0,
                },
            )
            if event == "replay_hit":
                mem["hits"] = int(mem.get("hits") or 0) + 1
                mem["replays_ok"] = int(mem.get("replays_ok") or 0) + 1
                mem["time_saved_ms"] = int(mem.get("time_saved_ms") or 0) + max(0, int(time_saved_ms))
            elif event == "replay_fallback":
                mem["hits"] = int(mem.get("hits") or 0) + 1
                mem["replays_failed"] = int(mem.get("replays_failed") or 0) + 1
                mem["fallbacks"] = int(mem.get("fallbacks") or 0) + 1
            elif event == "replay_error":
                mem["replays_failed"] = int(mem.get("replays_failed") or 0) + 1
            elif event == "miss":
                mem["misses"] = int(mem.get("misses") or 0) + 1
            elif event == "recorded":
                mem["recipes_recorded"] = int(mem.get("recipes_recorded") or 0) + 1
            elif event == "destructive_refused":
                mem["destructive_refused"] = int(mem.get("destructive_refused") or 0) + 1
            write_telemetry(st, path)
    except Exception:
        # Telemetry must never break tool execution
        pass


# ---------------------------------------------------------------------------
# Semantic snapshot indexing, target resolution & post-condition evaluation
# ---------------------------------------------------------------------------

def _extract_ax_container_path(raw_elements: list[dict[str, Any]], elem: dict[str, Any]) -> list[str]:
    """Walk parent_index links to build a document-title-free container path."""
    by_idx: dict[int, dict[str, Any]] = {}
    for i, el in enumerate(raw_elements):
        if isinstance(el, dict):
            eidx = el.get("element_index")
            by_idx[int(eidx) if isinstance(eidx, int) else i] = el

    chain: list[str] = []
    seen: set[int] = set()
    cur = elem
    for _ in range(8):
        pidx = cur.get("parent_index")
        if not isinstance(pidx, int) or pidx in seen or pidx not in by_idx:
            break
        seen.add(pidx)
        parent = by_idx[pidx]
        prole = str(parent.get("role") or "").strip().lower()
        if prole in TOP_LEVEL_TITLE_ROLES:
            break
        plabel = sanitize_short_label(
            parent.get("label") or parent.get("name") or parent.get("title") or "",
            48,
        )
        if plabel:
            chain.append(f"{canonical_role(prole)}:{plabel}")
        cur = parent
    chain.reverse()
    return chain


def extract_desktop_identity_from_state(structured: dict[str, Any]) -> dict[str, Any]:
    raw_id = (
        structured.get("app_id")
        or structured.get("window_class")
        or structured.get("app_name")
        or structured.get("application")
        or ""
    )
    if is_browser_desktop_app(str(raw_id), structured):
        return {}
    return build_desktop_identity(str(raw_id))


def extract_browser_url_from_state(structured: dict[str, Any], tab_id: str | None = None) -> str:
    if tab_id:
        for t in structured.get("tabs") or []:
            if isinstance(t, dict) and str(t.get("tab_id") or "") == str(tab_id):
                if t.get("url"):
                    return str(t["url"])
    if structured.get("url"):
        return str(structured["url"])
    # cua-driver's semantic_v2 browser snapshot reports the URL under `page` (and not under `tabs`)
    page = structured.get("page")
    if isinstance(page, dict) and page.get("url"):
        return str(page["url"])
    for t in structured.get("tabs") or []:
        if isinstance(t, dict) and t.get("active") and t.get("url"):
            return str(t["url"])
    return ""


def index_desktop_elements(structured: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Parse desktop AT-SPI elements with semantic metadata (container_path + nth)
    without ever mutating perception.py.
    """
    cands, status_lines = parse_ax_elements(structured)
    raw_elems = [el for el in (structured.get("elements") or []) if isinstance(el, dict)]
    by_token: dict[str, dict[str, Any]] = {}
    for el in raw_elems:
        tok = el.get("element_token") or el.get("token")
        if tok:
            by_token[str(tok)] = el

    # Compute container_path and nth per (role, name_low)
    counts: dict[tuple[str, str], int] = {}
    for c in cands:
        tok = c.get("element_token")
        raw = by_token.get(str(tok)) if tok else None
        c["role_canon"] = canonical_role(c.get("role"))
        c["container_path"] = _extract_ax_container_path(raw_elems, raw) if raw else []
        key = (c["role_canon"], str(c.get("label") or "").strip().lower())
        c["nth"] = counts.get(key, 0)
        counts[key] = c["nth"] + 1
    return cands, status_lines


def index_browser_elements(structured: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse browser semantic_v2 refs with CDP selector, container path, and nth."""
    cands, status_lines = parse_browser_refs(structured)
    raw_nodes = (
        structured.get("action_refs")
        or structured.get("interactive_elements")
        or structured.get("elements")
        or structured.get("refs")
        or structured.get("nodes")
        or []
    )
    if isinstance(raw_nodes, dict):
        raw_nodes = [{"ref": k, **(v if isinstance(v, dict) else {})} for k, v in raw_nodes.items()]
    by_ref: dict[str, dict[str, Any]] = {}
    for n in raw_nodes:
        if isinstance(n, dict) and (n.get("ref") or n.get("id")):
            by_ref[str(n.get("ref") or n.get("id"))] = n

    counts: dict[tuple[str, str], int] = {}
    for c in cands:
        raw = by_ref.get(str(c.get("ref") or "")) or {}
        c["role_canon"] = canonical_role(c.get("role"))
        # Extract structural CDP selector if present
        sel = (
            raw.get("selector")
            or raw.get("css_selector")
            or raw.get("cdp_selector")
            or (f'[data-testid="{raw["data_testid"]}"]' if raw.get("data_testid") else "")
            or (f'[data-testid="{raw["testid"]}"]' if raw.get("testid") else "")
            or (f'#{raw["dom_id"]}' if raw.get("dom_id") else "")
        )
        c["cdp_selector"] = sanitize_short_label(str(sel), 160) if sel else ""
        cpath = raw.get("container_path") or raw.get("ancestors") or []
        if isinstance(cpath, list):
            c["container_path"] = [sanitize_short_label(str(x), 60) for x in cpath[:6] if str(x).strip()]
        else:
            c["container_path"] = []
        key = (c["role_canon"], str(c.get("label") or "").strip().lower())
        c["nth"] = counts.get(key, 0)
        counts[key] = c["nth"] + 1
    return cands, status_lines


def resolve_semantic_target(
    target: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """
    Resolve a stored semantic target against LIVE UI candidates.
    Strict safety rules:
      - Refuses empty targets (requires non-empty name, name_hash, or cdp_selector).
      - Enforces exact role match (no cross-role fallback).
      - Enforces container_path even when there is only a single exact role+name candidate.
    Returns `(candidate, reason)` where reason is `"ok"` or a failure code.
    """
    want_role = canonical_role(target.get("role"))
    want_name = str(target.get("name") or "").strip().lower()
    want_name_hash = str(target.get("name_hash") or "").strip().lower()
    want_cpath = [str(x).strip().lower() for x in (target.get("container_path") or []) if str(x).strip()]
    want_nth = target.get("nth")
    want_sel = str(target.get("cdp_selector") or "").strip()

    if not want_name and not want_name_hash and not want_sel:
        return None, "empty_target"

    def _cpath_ok(c: dict[str, Any]) -> bool:
        if not want_cpath:
            return True
        live_cpath = [str(x).strip().lower() for x in (c.get("container_path") or []) if str(x).strip()]
        return live_cpath == want_cpath

    def _role_ok(c: dict[str, Any]) -> bool:
        if not want_role or want_role == "ocr_text":
            return True
        return canonical_role(c.get("role_canon") or c.get("role")) == want_role

    # 1. Exact browser CDP selector match (highest specificity when present)
    if want_sel:
        sel_matches = [
            c
            for c in candidates
            if str(c.get("cdp_selector") or "").strip() == want_sel and _role_ok(c) and _cpath_ok(c)
        ]
        if len(sel_matches) == 1:
            return sel_matches[0], "ok"
        if len(sel_matches) > 1 and isinstance(want_nth, int) and 0 <= want_nth < len(sel_matches):
            return sel_matches[want_nth], "ok"

    # 2. Exact role + exact name (or exact hashed content label) + exact container_path
    exact: list[dict[str, Any]] = []
    if want_name:
        exact = [
            c
            for c in candidates
            if _role_ok(c)
            and str(c.get("label") or "").strip().lower() == want_name
            and _cpath_ok(c)
        ]
    elif want_name_hash:
        exact = [
            c
            for c in candidates
            if _role_ok(c)
            and str(c.get("label") or "").strip()
            and _hash_label(str(c.get("label") or "")) == want_name_hash
            and _cpath_ok(c)
        ]

    if len(exact) == 1:
        return exact[0], "ok"
    if len(exact) > 1:
        if isinstance(want_nth, int) and 0 <= want_nth < len(exact):
            return exact[want_nth], "ok"
        return None, "ambiguous_target"

    return None, "target_not_found"


def check_preconditions(target: dict[str, Any], live_cand: dict[str, Any]) -> tuple[bool, str]:
    pre = target.get("preconditions") or {}
    if not isinstance(pre, dict):
        return True, "ok"
    if pre.get("enabled") is True and live_cand.get("enabled") is False:
        return False, "precondition_failed:disabled"
    if "checked" in pre and pre["checked"] is not None:
        if bool(live_cand.get("checked")) != bool(pre["checked"]):
            return False, f"precondition_failed:checked={live_cand.get('checked')}"
    if "selected" in pre and pre["selected"] is not None:
        if bool(live_cand.get("selected")) != bool(pre["selected"]):
            return False, f"precondition_failed:selected={live_cand.get('selected')}"
    return True, "ok"


def verify_expect_checks(
    checks: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    status_lines: list[str],
    bound_slots: dict[str, str],
    current_url: str = "",
) -> tuple[bool, str]:
    """Verify step-level `expect` or recipe-level `post_condition` predicates."""
    if not checks:
        return True, "ok"
    status_blob = " ".join(status_lines).lower()
    for chk in checks:
        ctype = str(chk.get("type") or chk.get("kind") or "")
        if ctype == "element_state":
            cand, reason = resolve_semantic_target(
                {"role": chk.get("role"), "name": chk.get("name"), "nth": chk.get("nth")},
                candidates,
            )
            if not cand:
                return False, f"expect_failed:missing:{chk.get('name') or chk.get('role')}"
            for flag in ("checked", "selected", "enabled"):
                if flag in chk and chk[flag] is not None:
                    if bool(cand.get(flag)) != bool(chk[flag]):
                        return False, f"expect_failed:{flag}!={chk[flag]}"
        elif ctype == "element_value_slot":
            slot = str(chk.get("slot") or "")
            expected_val = bound_slots.get(slot)
            if expected_val is None:
                return False, f"expect_failed:unbound_slot:{slot}"
            cand, _ = resolve_semantic_target(
                {"role": chk.get("role"), "name": chk.get("name"), "nth": chk.get("nth")},
                candidates,
            )
            if not cand:
                return False, f"expect_failed:missing_field:{chk.get('name')}"
            if str(cand.get("value") or "").strip() != str(expected_val).strip():
                return False, f"expect_failed:value_mismatch:{chk.get('name')}"
        elif ctype == "element_present":
            cand, _ = resolve_semantic_target(
                {"role": chk.get("role"), "name": chk.get("name")},
                candidates,
            )
            if not cand:
                return False, f"expect_failed:not_present:{chk.get('name') or chk.get('role')}"
        elif ctype == "element_gone":
            cand, _ = resolve_semantic_target(
                {"role": chk.get("role"), "name": chk.get("name")},
                candidates,
            )
            if cand is not None:
                return False, f"expect_failed:still_present:{chk.get('name') or chk.get('role')}"
        elif ctype == "status_contains":
            needle = str(chk.get("text") or "").strip().lower()
            if needle:
                all_labels = " ".join(str(c.get("label") or "") for c in candidates).lower()
                if needle not in status_blob and needle not in all_labels:
                    return False, f"expect_failed:status_missing:{needle}"
        elif ctype == "url_pattern":
            cur_origin, cur_path = normalize_browser_url(current_url)
            if chk.get("origin") and cur_origin != chk["origin"]:
                return False, "expect_failed:origin_mismatch"
            if chk.get("path_pattern") and cur_path != chk["path_pattern"]:
                return False, "expect_failed:path_mismatch"
    return True, "ok"


# ---------------------------------------------------------------------------
# Recording: TracingExecutor captures semantic steps without editing cua_loop.py
# ---------------------------------------------------------------------------

def _diff_step_expect(
    action: str,
    target_meta: dict[str, Any] | None,
    slot_name: str | None,
    before_cands: list[dict[str, Any]],
    after_cands: list[dict[str, Any]],
    before_status: list[str],
    after_status: list[str],
    forbidden_vals: list[str],
) -> list[dict[str, Any]]:
    """Derive concise, privacy-safe expected state changes from before/after UI snapshots."""
    expects: list[dict[str, Any]] = []
    forb_low = [v.strip().lower() for v in forbidden_vals if len(v.strip()) >= 2]

    if target_meta and slot_name and action in ("set_value", "type_text", "browser_type", "browser_select"):
        expects.append(
            {
                "type": "element_value_slot",
                "role": target_meta.get("role"),
                "name": target_meta.get("name"),
                "slot": slot_name,
            }
        )
        return expects

    if target_meta and action in ("click", "browser_click"):
        live_after, _ = resolve_semantic_target(target_meta, after_cands)
        pre = target_meta.get("preconditions") or {}
        if live_after is not None:
            for flag in ("checked", "selected"):
                if flag in pre and bool(live_after.get(flag)) != bool(pre[flag]):
                    expects.append(
                        {
                            "type": "element_state",
                            "role": target_meta.get("role"),
                            "name": target_meta.get("name"),
                            flag: bool(live_after.get(flag)),
                        }
                    )
        else:
            # Target disappeared (e.g. dialog confirmed/closed or tab switched)
            if target_meta.get("name"):
                expects.append(
                    {
                        "type": "element_gone",
                        "role": target_meta.get("role"),
                        "name": target_meta.get("name"),
                    }
                )

    # Check if a safe new status keyword appeared (never a typed value!)
    before_set = {s.strip().lower() for s in before_status}
    for s in after_status:
        low = s.strip().lower()
        if low in before_set or len(low) > 60:
            continue
        # A line such as "Status: Saved <typed value>" still proves the effect through its generic keyword; only the
        # keyword is stored, never the line, so the typed value cannot leak. (Dropping these lines left recipes whose
        # final click had no effect check at all.)
        for kw in ("exported", "saved", "submitted", "complete", "completed", "success", "created", "applied", "enabled", "disabled"):
            if kw in low:
                expects.append({"type": "status_contains", "text": kw})
                break
        if len(expects) >= 2:
            break

    return expects[:3]


class TracingExecutor:
    """
    Transparent wrapper around `exec_tool` passed to `SystemOneEngine.act`.
    Captures app identity, semantic targets (role + name + container_path + nth
    + preconditions + CDP selector), typed values -> slot bindings, and
    before/after state snapshots WITHOUT editing `engine/cua_loop.py`.

    Guarantees:
      - Fail-open: never throws or alters `_inner(name, args)` return values.
      - Complete capture: any non-read-only action tool that cannot be
        faithfully represented sets `unrecordable_action = True` so a partial
        recipe with missing steps is never recorded.
    """

    EFFECT_SETTLE_S = 1.2

    def __init__(self, inner: ToolExecutor, params: dict[str, Any]):
        self._inner = inner
        self._params = dict(params or {})
        self.text_inputs = normalize_text_inputs(params.get("text_inputs"))
        self.app_identity: dict[str, Any] = {}
        self.is_browser = bool(params.get("target_id") and params.get("tab_id"))
        self.has_sensitive_surface = False
        self.used_clipboard = False
        self.desktop_browser_detected = False
        self.unrecordable_action = False
        self.unrecordable_action_name = ""
        self.trace_error: str | None = None
        self.nonreplayable_reason: str = ""
        self.final_step_unverified = False

        self.last_cands: list[dict[str, Any]] = []
        self.last_status: list[str] = []
        self.last_url: str = ""
        self._token_index: dict[str, dict[str, Any]] = {}
        self._ref_index: dict[str, dict[str, Any]] = {}
        self._coord_index: list[dict[str, Any]] = []

        self.initial_cands: list[dict[str, Any]] | None = None
        self.initial_status: list[str] | None = None
        self.recorded_actions: list[dict[str, Any]] = []
        self.observed_typed: list[tuple[str, str]] = []
        self._pending_focus_target: dict[str, Any] | None = None
        self._after_obs_captured_for_last = False

    def _find_slot_for_value(self, value: str, field_name: str = "") -> str:
        for k, v in self.text_inputs.items():
            if v == value:
                return k
        for k, v in self.observed_typed:
            if v == value:
                return k
        sname = sanitize_slot_name(field_name or f"value_{len(self.observed_typed)}")
        self.observed_typed.append((sname, value))
        return sname

    def _semantic_from_cand(self, cand: dict[str, Any]) -> dict[str, Any]:
        role_raw = str(cand.get("role") or "").strip().lower()
        name_raw = str(cand.get("label") or "").strip()
        if role_raw in SENSITIVE_ROLES or SENSITIVE_FIELD_RE.search(name_raw):
            self.has_sensitive_surface = True
        pre: dict[str, Any] = {"enabled": bool(cand.get("enabled", True))}
        role_c = canonical_role(role_raw)
        if role_c in ("checkbox", "toggle", "radio"):
            pre["checked"] = bool(cand.get("checked"))
        if role_c in ("tab", "listitem", "treeitem"):
            pre["selected"] = bool(cand.get("selected"))
        meta: dict[str, Any] = {
            "source": str(cand.get("source") or ("browser" if self.is_browser else "ax")),
            "role": role_c,
            "name": sanitize_short_label(name_raw, 100),
            "container_path": list(cand.get("container_path") or []),
            "nth": int(cand.get("nth") or 0),
            "preconditions": pre,
        }
        if cand.get("cdp_selector"):
            meta["cdp_selector"] = str(cand["cdp_selector"])
        return meta

    def _resolve_cand_by_xy(self, x: Any, y: Any) -> dict[str, Any] | None:
        if x is None or y is None:
            return None
        try:
            px, py = float(x), float(y)
        except (TypeError, ValueError):
            return None
        best = None
        best_dist = 999999.0
        for c in self._coord_index:
            cx, cy = c.get("cx"), c.get("cy")
            if cx is None or cy is None:
                continue
            d = abs(float(cx) - px) + abs(float(cy) - py)
            if d < best_dist and d <= 48:
                best_dist = d
                best = c
        return best

    def _resolve_cand_from_args(self, args: dict[str, Any]) -> dict[str, Any] | None:
        tok = str(args.get("element_token") or "")
        if tok:
            return self._token_index.get(tok)
        if args.get("x") is not None and args.get("y") is not None:
            return self._resolve_cand_by_xy(args.get("x"), args.get("y"))
        if args.get("name"):
            tgt = {"role": args.get("role"), "name": args.get("name"), "nth": args.get("nth")}
            cand, _ = resolve_semantic_target(tgt, self.last_cands)
            return cand
        return None

    def _ingest_desktop_state(self, st: dict[str, Any]) -> None:
        raw_id = (
            st.get("app_id")
            or st.get("window_class")
            or st.get("app_name")
            or st.get("application")
            or ""
        )
        if is_browser_desktop_app(str(raw_id), st):
            self.desktop_browser_detected = True
        else:
            ident = extract_desktop_identity_from_state(st)
            if ident and not self.app_identity:
                self.app_identity = ident
        cands, status_lines = index_desktop_elements(st)
        self._update_after_snapshot(cands, status_lines)
        self.last_cands = cands
        self.last_status = status_lines
        if self.initial_cands is None:
            self.initial_cands = list(cands)
            self.initial_status = list(status_lines)
        self._token_index = {str(c["element_token"]): c for c in cands if c.get("element_token")}
        self._coord_index = [c for c in cands if c.get("cx") is not None and c.get("cy") is not None]

    def _collapse_clear_sequence_before_type(self) -> dict[str, Any] | None:
        """
        If preceding actions were `click` -> optional `hotkey(['ctrl','a'])` ->
        optional `press_key('backspace')`, pop the clear helpers and return the
        preceding focus `click` entry to merge into a single `type_text` step.
        """
        if not self.recorded_actions:
            return None
        tail = self.recorded_actions
        idx = len(tail) - 1
        # Optional trailing backspace
        if idx >= 1 and tail[idx].get("action") == "press_key" and str(tail[idx].get("key") or "").lower() == "backspace":
            idx -= 1
        # Optional ctrl+a
        if idx >= 1 and tail[idx].get("action") == "hotkey" and [k.lower() for k in (tail[idx].get("keys") or [])] == ["ctrl", "a"]:
            idx -= 1
        if idx >= 0 and tail[idx].get("action") == "click":
            del tail[idx + 1 :]
            return tail[idx]
        return None

    def _trace_single_action(self, name: str, args: dict[str, Any]) -> None:
        if name == "set_value":
            val = str(args.get("value") or "")
            cand = self._resolve_cand_from_args(args)
            if cand:
                meta = self._semantic_from_cand(cand)
                slot = self._find_slot_for_value(val, meta.get("name") or "")
                self._record_action("set_value", meta, slot=slot, route="ax_set_value")
            else:
                self.unrecordable_action = True
                self.unrecordable_action_name = "set_value_unresolved"
            return

        if name == "click":
            tok = str(args.get("element_token") or "")
            cand = self._resolve_cand_from_args(args)
            meta = self._semantic_from_cand(cand) if cand else None
            self._pending_focus_target = meta
            if meta is not None:
                self._record_action("click", meta, route="ax_token" if tok else "pixel_click")
            else:
                # Could be OCR click without AX element; mark placeholder to enrich from trace target_label
                self._record_action("click", None, route="pixel_click")
            return

        if name == "type_text":
            val = str(args.get("text") or "")
            merged_click = self._collapse_clear_sequence_before_type()
            if merged_click is not None:
                meta = merged_click.get("target") or self._pending_focus_target
                slot = self._find_slot_for_value(val, (meta or {}).get("name") or "")
                merged_click["action"] = "type_text"
                merged_click["slot"] = slot
                merged_click["route"] = "click_then_type"
                if meta:
                    merged_click["target"] = meta
            else:
                cand = self._resolve_cand_from_args(args)
                meta = self._semantic_from_cand(cand) if cand else self._pending_focus_target
                slot = self._find_slot_for_value(val, (meta or {}).get("name") or "")
                self._record_action("type_text", meta, slot=slot, route="type_text")
            self._pending_focus_target = None
            return

        if name == "hotkey":
            if self.is_browser:
                self.unrecordable_action = True
                self.unrecordable_action_name = "browser_hotkey"
                return
            raw_keys = args.get("keys")
            if not isinstance(raw_keys, list) or not raw_keys:
                self.unrecordable_action = True
                self.unrecordable_action_name = "hotkey_invalid"
                return
            keys = [sanitize_short_label(str(k), 24).lower() for k in raw_keys[:6] if str(k).strip()]
            self._record_action("hotkey", None, keys=keys, route="hotkey")
            return

        if name == "browser_click":
            ref = str(args.get("ref") or "")
            cand = self._ref_index.get(ref)
            meta = self._semantic_from_cand(cand) if cand else None
            self._record_action("browser_click", meta, route="browser_dom_event")
            return

        if name in ("browser_type", "browser_select"):
            ref = str(args.get("ref") or "")
            val = str(args.get("text") if name == "browser_type" else (args.get("label") or args.get("value") or ""))
            cand = self._ref_index.get(ref)
            meta = self._semantic_from_cand(cand) if cand else None
            slot = self._find_slot_for_value(val, (meta or {}).get("name") or "")
            self._record_action(name, meta, slot=slot, route=name)
            return

        if name == "press_key":
            if self.is_browser:
                # Desktop press_key cannot be pinned to a browser target_id/tab_id
                self.unrecordable_action = True
                self.unrecordable_action_name = "browser_press_key"
                return
            key = str(args.get("key") or "")
            self._record_action("press_key", None, key=key, route="press_key")
            return

        if name == "scroll":
            self._record_action(
                "scroll",
                None,
                direction=str(args.get("direction") or "down"),
                amount=_safe_int(args.get("amount"), 4),
                route="scroll",
            )
            return

        # Any other non-read-only tool (double_click, right_click, drag, mouse_drag,
        # browser_navigate, browser_pointer, invoke_menu, set_window_frame, page, etc.)
        # CANNOT be silently dropped — mark run unrecordable!
        self.unrecordable_action = True
        self.unrecordable_action_name = sanitize_short_label(name, 48)

    @staticmethod
    def _extract_run_steps_item(item: Any) -> tuple[str, dict[str, Any]]:
        if not isinstance(item, dict):
            return "", {}
        if "tool" in item:
            return str(item.get("tool") or ""), (item.get("args") if isinstance(item.get("args"), dict) else {})
        meta_keys = {"expect", "wait_for", "timeout_ms", "delay_ms"}
        for k, v in item.items():
            if k not in meta_keys and isinstance(v, dict):
                return str(k), v
        return "", {}

    def _trace_call(self, name: str, args: dict[str, Any], res: dict[str, Any]) -> None:
        if name in ("clipboard_read", "clipboard_write"):
            self.used_clipboard = True
            return

        if res.get("isError"):
            return

        st = res.get("structuredContent") or {}

        # Capture observations
        if name == "get_window_state" and st.get("elements") is not None:
            self._ingest_desktop_state(st)
            return

        if name == "get_browser_state":
            url = extract_browser_url_from_state(st, self._params.get("tab_id"))
            if url:
                self.last_url = url
                if not self.app_identity:
                    self.app_identity = build_browser_identity(url)
            cands, status_lines = index_browser_elements(st)
            if cands or status_lines:
                self._update_after_snapshot(cands, status_lines)
                self.last_cands = cands
                self.last_status = status_lines
                if self.initial_cands is None:
                    self.initial_cands = list(cands)
                    self.initial_status = list(status_lines)
                self._ref_index = {str(c["ref"]): c for c in cands if c.get("ref")}
            return

        if name in READ_ONLY_TOOLS:
            return

        if name == "run_steps":
            steps_list = args.get("steps")
            if not isinstance(steps_list, list) or not steps_list:
                self.unrecordable_action = True
                self.unrecordable_action_name = "run_steps_empty"
                return
            for item in steps_list:
                sub_tool, sub_args = self._extract_run_steps_item(item)
                if not sub_tool or sub_tool == "run_steps":
                    self.unrecordable_action = True
                    self.unrecordable_action_name = f"run_steps:{sub_tool or 'unknown'}"
                    return
                self._trace_single_action(sub_tool, sub_args)
                if self.unrecordable_action:
                    return
            obs_st = (
                st.get("observe")
                or ((st.get("observation") or {}).get("state") if isinstance(st.get("observation"), dict) else None)
                or (st.get("observation") if isinstance(st.get("observation"), dict) else None)
            )
            if isinstance(obs_st, dict) and obs_st.get("elements") is not None:
                self._ingest_desktop_state(obs_st)
            return

        self._trace_single_action(name, args)

    def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        res = self._inner(name, args)
        try:
            self._trace_call(name, args, res)
        except Exception as exc:
            self.trace_error = sanitize_short_label(f"{type(exc).__name__}: {exc}", 120)
        return res

    def _record_action(
        self,
        action: str,
        target: dict[str, Any] | None,
        *,
        slot: str | None = None,
        key: str | None = None,
        keys: list[str] | None = None,
        direction: str | None = None,
        amount: int | None = None,
        route: str = "",
    ) -> None:
        entry: dict[str, Any] = {
            "action": action,
            "target": target,
            "slot": slot,
            "key": key,
            "keys": keys,
            "direction": direction,
            "amount": amount,
            "route": route,
            "before_cands": list(self.last_cands),
            "before_status": list(self.last_status),
            "after_cands": None,
            "after_status": None,
        }
        self.recorded_actions.append(entry)
        self._after_obs_captured_for_last = False

    def _update_after_snapshot(self, cands: list[dict[str, Any]], status_lines: list[str]) -> None:
        if self.recorded_actions and not self._after_obs_captured_for_last:
            self.recorded_actions[-1]["after_cands"] = list(cands)
            self.recorded_actions[-1]["after_status"] = list(status_lines)
            self._after_obs_captured_for_last = True

    def finalize_and_build_recipe_payload(
        self,
        goal: str,
        summary: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """
        Build `(steps, post_condition, verified_ok)` from traced actions and
        cua_loop's returned summary/trace. Also ingests rich per-step semantic
        fields directly from `summary["trace"]` if future cua_loop.py provides them.
        """
        if self.unrecordable_action or self.desktop_browser_detected or self.trace_error:
            return [], [], False

        trace = summary.get("trace") or []
        action_trace = [t for t in trace if t.get("action_kind") not in ("done", "need_system2_vision") and t.get("exec_ok")]

        # Enrich any unresolved target (e.g. OCR click) from trace target_label or future semantic_target field
        for i, rec in enumerate(self.recorded_actions):
            if i < len(action_trace):
                tr = action_trace[i]
                if isinstance(tr.get("semantic_target"), dict):
                    rec["target"] = dict(tr["semantic_target"])
                elif rec.get("target") is None and tr.get("target_label"):
                    rec["target"] = {
                        "source": "ocr",
                        "role": "ocr_text",
                        "name": sanitize_short_label(str(tr["target_label"]), 100),
                        "container_path": [],
                        "nth": 0,
                        "preconditions": {"enabled": True},
                    }

        # Ensure we have a post-action observation to verify completion & build post_condition
        final_cands = self.last_cands
        final_status = self.last_status
        final_url = self.last_url
        if not self._after_obs_captured_for_last:
            route = {k: self._params[k] for k in ("sandbox", "backend", "session") if self._params.get(k)}
            if self.is_browser:
                res = self._inner(
                    "get_browser_state",
                    {
                        **route,
                        "target_id": self._params["target_id"],
                        "tab_id": self._params["tab_id"],
                        "snapshot_format": "semantic_v2",
                        "include_screenshot": False,
                    },
                )
                if not res.get("isError"):
                    st = res.get("structuredContent") or {}
                    final_url = extract_browser_url_from_state(st, self._params.get("tab_id")) or final_url
                    final_cands, final_status = index_browser_elements(st)
                    self._update_after_snapshot(final_cands, final_status)
            elif self._params.get("pid") and self._params.get("window_id"):
                res = self._inner(
                    "get_window_state",
                    {
                        **route,
                        "pid": int(self._params["pid"]),
                        "window_id": int(self._params["window_id"]),
                        "tree_format": "both",  # status text lives only in the markdown rendering
                        "include_screenshot": False,
                        "max_elements": 250,
                    },
                )
                if not res.get("isError"):
                    st = res.get("structuredContent") or {}
                    raw_id = st.get("app_id") or st.get("window_class") or st.get("app_name") or st.get("application") or ""
                    if is_browser_desktop_app(str(raw_id), st):
                        self.desktop_browser_detected = True
                        return [], [], False
                    if not self.app_identity:
                        self.app_identity = extract_desktop_identity_from_state(st)
                    final_cands, final_status = index_desktop_elements(st)
                    self._update_after_snapshot(final_cands, final_status)

        # Forbidden values list for privacy scrubbing of expects/post-conditions
        forbidden_vals = list(self.text_inputs.values()) + [v for _, v in self.observed_typed]
        clauses = _split_goal_clauses(goal)
        norm_clauses = [parameterize_goal(cl, text_inputs=self.text_inputs, observed_typed=self.observed_typed)[0] for cl in clauses]

        # A background window can handle the last click a few hundred ms after the driver returned, so the loop's final
        # read may predate the effect. Without an observable effect the final step cannot be replayed with confidence
        # (and the recipe would be refused), so give the effect a short window to show up before deciding.
        if self.recorded_actions:
            last_rec = self.recorded_actions[-1]

            def _last_effects(cands: list[dict[str, Any]], status: list[str]) -> list[dict[str, Any]]:
                return _diff_step_expect(
                    last_rec["action"],
                    last_rec.get("target"),
                    last_rec.get("slot"),
                    last_rec.get("before_cands") or [],
                    cands or [],
                    last_rec.get("before_status") or [],
                    status or [],
                    forbidden_vals,
                )

            route_p = {k: self._params[k] for k in ("sandbox", "backend", "session") if self._params.get(k)}
            deadline = time.perf_counter() + self.EFFECT_SETTLE_S
            while not _last_effects(last_rec.get("after_cands") if last_rec.get("after_cands") is not None else final_cands, last_rec.get("after_status") if last_rec.get("after_status") is not None else final_status) and time.perf_counter() < deadline:
                time.sleep(0.12)
                if self.is_browser:
                    res_p = self._inner(
                        "get_browser_state",
                        {**route_p, "target_id": self._params["target_id"], "tab_id": self._params["tab_id"], "snapshot_format": "semantic_v2", "include_screenshot": False},
                    )
                    if res_p.get("isError"):
                        break
                    st_p = res_p.get("structuredContent") or {}
                    c_p, s_p = index_browser_elements(st_p)
                    final_url = extract_browser_url_from_state(st_p, self._params.get("tab_id")) or final_url
                elif self._params.get("pid") and self._params.get("window_id"):
                    res_p = self._inner(
                        "get_window_state",
                        {**route_p, "pid": int(self._params["pid"]), "window_id": int(self._params["window_id"]), "tree_format": "both", "include_screenshot": False, "max_elements": 250},
                    )
                    if res_p.get("isError"):
                        break
                    c_p, s_p = index_desktop_elements(res_p.get("structuredContent") or {})
                else:
                    break
                final_cands, final_status = c_p, s_p
                last_rec["after_cands"], last_rec["after_status"] = list(c_p), list(s_p)

        steps: list[dict[str, Any]] = []
        post_conditions: list[dict[str, Any]] = []

        for idx, rec in enumerate(self.recorded_actions):
            action = rec["action"]
            target = rec.get("target")
            # Every targeted action must have a semantic target (no blind pixel replays!)
            if action in ("click", "set_value", "type_text", "browser_click", "browser_type", "browser_select"):
                if isinstance(target, dict) and (target.get("source") == "ocr" or target.get("role") == "ocr_text"):
                    # The loop located this control by OCR/pixels (no accessibility element). Replay resolves targets
                    # against the live accessibility/CDP tree only, so such a recipe can never replay: every later
                    # "hit" would burn a probe + failed lookup, then fall back. Do not record it.
                    self.nonreplayable_reason = "ocr_target_not_replayable"
                    return [], [], False
                if not isinstance(target, dict) or (
                    not target.get("name") and not target.get("name_hash") and not target.get("cdp_selector")
                ):
                    self.nonreplayable_reason = "unnamed_or_pixel_target"
                    return [], [], False

            after_c = rec.get("after_cands") if rec.get("after_cands") is not None else final_cands
            after_s = rec.get("after_status") if rec.get("after_status") is not None else final_status
            expects = _diff_step_expect(
                action,
                target,
                rec.get("slot"),
                rec.get("before_cands") or [],
                after_c or [],
                rec.get("before_status") or [],
                after_s or [],
                forbidden_vals,
            )

            step_obj: dict[str, Any] = {
                "index": idx,
                "action": action,
                "route": rec.get("route") or "",
            }
            if target is not None:
                step_obj["target"] = target
            if rec.get("slot"):
                step_obj["slot"] = rec["slot"]
            if rec.get("key"):
                step_obj["key"] = rec["key"]
            if rec.get("keys"):
                step_obj["keys"] = rec["keys"]
            if rec.get("direction"):
                step_obj["direction"] = rec["direction"]
            if rec.get("amount") is not None:
                step_obj["amount"] = rec["amount"]
            if len(norm_clauses) == len(self.recorded_actions):
                step_obj["clause"] = norm_clauses[idx]
            if expects:
                step_obj["expect"] = expects
                for ex in expects:
                    if ex not in post_conditions:
                        post_conditions.append(ex)
            steps.append(step_obj)

        # Replay cannot reproduce the loop's own completion evidence. If the final action leaves no observable,
        # privacy-safe trace in the UI, a replay would report success for an action it never confirmed. The caller
        # refuses to record in that case (checked after the destructive-action guard so that reason keeps priority).
        self.final_step_unverified = bool(steps) and not steps[-1].get("expect")

        # If browser navigated to a new normalized path, include url_pattern post-condition
        if self.is_browser and final_url:
            f_origin, f_path = normalize_browser_url(final_url)
            if f_origin and (
                f_origin != self.app_identity.get("origin") or f_path != self.app_identity.get("path_pattern")
            ):
                post_conditions.append({"type": "url_pattern", "origin": f_origin, "path_pattern": f_path})

        # Keep only post-condition predicates that actually hold in the FINAL UI state
        all_slots = dict(self.text_inputs)
        for k, v in self.observed_typed:
            all_slots.setdefault(k, v)
        verified_post_conditions: list[dict[str, Any]] = []
        for pc in post_conditions:
            ok_pc, _ = verify_expect_checks([pc], final_cands, final_status, all_slots, final_url)
            if ok_pc and pc not in verified_post_conditions:
                verified_post_conditions.append(pc)

        # Verify the run actually proved completion:
        # Either an explicit Noul/done step completed OR concrete post-conditions hold in final state!
        explicit_verified = any(t.get("outcome") == "completed" for t in trace)
        post_ok = bool(verified_post_conditions)

        verified_ok = bool(steps) and (explicit_verified or post_ok)
        return steps, verified_post_conditions[:8], verified_ok


# ---------------------------------------------------------------------------
# Replay engine (batches via cua-driver run_steps on desktop; semantic CDP on browser)
# ---------------------------------------------------------------------------

def _build_run_steps_payload(
    steps: list[dict[str, Any]],
    bound_slots: dict[str, str],
    params: dict[str, Any],
    *,
    want_final_shot: bool,
    initial_cands: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, list[int]]:
    """
    Compile semantic desktop recipe steps into a single `run_steps` batch using
    cua-driver's native semantic target-by-name (`role`, `name`, `nth`) and
    per-step `expect` checks.

    Safety rules (returns `(None, [])` to fall back to step-by-step replay when violated):
      - Refuses OCR targets, empty target names, and hashed content targets.
      - Refuses any step carrying an `element_state` expect with `checked` (which
        `run_steps` cannot enforce).
      - Refuses any step `idx > 0` with `checked`/`selected` preconditions (so
        mid-batch checkboxes/tabs are never blindly toggled without verification).
      - Refuses any step `idx > 0` with a `container_path` unless all preceding
        steps are non-navigating (`set_value`) AND the step target is already
        verified (including container_path) in `initial_cands`.
      - Pins every nested step's `args` to the caller's `pid` and `window_id`.
    """
    pid = int(params["pid"])
    wid = int(params["window_id"])
    route = {k: params[k] for k in ("sandbox", "backend", "session") if params.get(k)}
    batch_steps: list[dict[str, Any]] = []
    sub_to_logical: list[int] = []
    seen_navigating_action = False

    for idx, st in enumerate(steps):
        action = str(st.get("action") or "")
        tgt = st.get("target") or {}
        if tgt:
            if tgt.get("source") == "ocr":
                return None, []
            if not str(tgt.get("name") or "").strip():
                # Empty target name or name_hash cannot be safely resolved by run_steps
                return None, []
            pre = tgt.get("preconditions") or {}
            if idx > 0 and isinstance(pre, dict) and ("checked" in pre or "selected" in pre):
                # run_steps cannot check mid-batch checked/selected preconditions before toggling
                return None, []
            cpath = [str(x).strip() for x in (tgt.get("container_path") or []) if str(x).strip()]
            if idx > 0 and cpath:
                # run_steps does not enforce container_path; allow only if already verified on the same screen
                if seen_navigating_action or not initial_cands:
                    return None, []
                resolved, _ = resolve_semantic_target(tgt, initial_cands)
                if not resolved:
                    return None, []
                pre_ok, _ = check_preconditions(tgt, resolved)
                if not pre_ok:
                    return None, []

        # Convert step expect checks to cua-driver run_steps `expect` schema
        rs_expects: list[dict[str, Any]] = []
        for ex in (st.get("expect") or [])[:4]:
            et = ex.get("type")
            if et == "element_state":
                if "checked" in ex:
                    # run_steps expect does not support `checked` -> cannot batch safely
                    return None, []
                chk: dict[str, Any] = {}
                if ex.get("role"):
                    chk["role"] = ex["role"]
                if ex.get("name"):
                    chk["name"] = ex["name"]
                if "selected" in ex:
                    chk["selected"] = bool(ex["selected"])
                if "enabled" in ex:
                    chk["enabled"] = bool(ex["enabled"])
                if chk and any(k in chk for k in ("selected", "enabled", "gone", "text", "value")):
                    rs_expects.append(chk)
            elif et == "element_value_slot":
                val = bound_slots.get(str(ex.get("slot") or ""))
                if val is not None:
                    rs_expects.append({"role": ex.get("role"), "name": ex.get("name"), "value": val})
            elif et == "element_gone":
                if ex.get("name"):
                    rs_expects.append({"name": ex["name"], "gone": True})
            elif et == "status_contains":
                if ex.get("text"):
                    rs_expects.append({"text": ex["text"]})

        base_target: dict[str, Any] = {"pid": pid, "window_id": wid}
        if tgt.get("role"):
            base_target["role"] = tgt["role"]
        if tgt.get("name"):
            base_target["name"] = tgt["name"]
        if tgt.get("nth"):
            base_target["nth"] = int(tgt["nth"])

        if action == "click":
            if not tgt.get("name"):
                return None, []
            entry: dict[str, Any] = {"tool": "click", "args": dict(base_target), "timeout_ms": 2500}
            if rs_expects:
                entry["expect"] = rs_expects
            batch_steps.append(entry)
            sub_to_logical.append(idx)
            seen_navigating_action = True
        elif action == "set_value":
            if not tgt.get("name"):
                return None, []
            val = bound_slots.get(str(st.get("slot") or ""))
            if val is None:
                return None, []
            entry = {
                "tool": "set_value",
                "args": {**base_target, "value": val},
                "timeout_ms": 2500,
            }
            if rs_expects:
                entry["expect"] = rs_expects
            batch_steps.append(entry)
            sub_to_logical.append(idx)
        elif action == "type_text":
            if not tgt.get("name"):
                return None, []
            val = bound_slots.get(str(st.get("slot") or ""))
            if val is None:
                return None, []
            batch_steps.append({"tool": "click", "args": dict(base_target), "timeout_ms": 2500})
            sub_to_logical.append(idx)
            batch_steps.append({"tool": "hotkey", "args": {"pid": pid, "window_id": wid, "keys": ["ctrl", "a"]}})
            sub_to_logical.append(idx)
            type_entry: dict[str, Any] = {"tool": "type_text", "args": {"pid": pid, "window_id": wid, "text": val}}
            if rs_expects:
                type_entry["expect"] = rs_expects
            batch_steps.append(type_entry)
            sub_to_logical.append(idx)
            seen_navigating_action = True
        elif action == "press_key":
            entry = {"tool": "press_key", "args": {"pid": pid, "window_id": wid, "key": str(st.get("key") or "Return")}}
            if rs_expects:
                entry["expect"] = rs_expects
            batch_steps.append(entry)
            sub_to_logical.append(idx)
            seen_navigating_action = True
        elif action == "hotkey":
            entry = {"tool": "hotkey", "args": {"pid": pid, "window_id": wid, "keys": list(st.get("keys") or [])}}
            if rs_expects:
                entry["expect"] = rs_expects
            batch_steps.append(entry)
            sub_to_logical.append(idx)
            seen_navigating_action = True
        elif action == "scroll":
            entry = {
                "tool": "scroll",
                "args": {
                    "pid": pid,
                    "window_id": wid,
                    "direction": str(st.get("direction") or "down"),
                    "amount": _safe_int(st.get("amount"), 4),
                },
            }
            batch_steps.append(entry)
            sub_to_logical.append(idx)
            seen_navigating_action = True
        else:
            return None, []

    payload: dict[str, Any] = {
        **route,
        "pid": pid,
        "window_id": wid,
        "steps": batch_steps,
        "observe": {
            "tree_format": "both",
            "include_screenshot": bool(want_final_shot),
            "max_elements": 250,
            # `since: null` asks for the FULL tree. Without it cua-driver returns only the elements that changed since
            # the previous snapshot, so absence checks in the post-condition see a partial tree ("missing:Details").
            "since": None,
        },
    }
    if not params.get("sandbox"):
        payload["delivery_mode"] = "background"
        payload["foreground_fallback"] = False
    return payload, sub_to_logical


def _build_remaining_goal(
    original_goal: str,
    steps: list[dict[str, Any]],
    completed_count: int,
    bound_slots: dict[str, str],
) -> tuple[str, dict[str, str]]:
    """
    Construct the residual goal and unconsumed text_inputs for safe fallback
    to `cua_act` starting strictly from step `completed_count` (never repeating
    steps `0..completed_count-1`).
    """
    completed_steps = steps[:completed_count]
    remaining_steps = steps[completed_count:]

    consumed_slots = {str(s["slot"]) for s in completed_steps if s.get("slot")}
    remaining_slots = {k: v for k, v in bound_slots.items() if k not in consumed_slots}

    # Prefer exact clause slicing when clauses align 1-to-1 with recipe steps
    clauses = _split_goal_clauses(original_goal)
    if len(clauses) == len(steps) and remaining_steps:
        return ", then ".join(clauses[completed_count:]), remaining_slots

    # Otherwise reconstruct from per-step recorded clauses (with slot values filled in)
    if remaining_steps and all(st.get("clause") for st in remaining_steps):
        reconstructed: list[str] = []
        for st in remaining_steps:
            cl = str(st["clause"])
            for sname, sval in remaining_slots.items():
                cl = cl.replace(f"{{slot:{sname}}}", f'"{sval}"')
            reconstructed.append(cl)
        return ", then ".join(reconstructed), remaining_slots

    # Fallback: describe already-completed steps explicitly so cua_act continues from current state
    done_desc = []
    for st in completed_steps:
        tname = (st.get("target") or {}).get("name") or st.get("action")
        done_desc.append(f'{st.get("action")} "{tname}"')
    if done_desc:
        return (
            f"Continue from current UI state without repeating completed steps ({'; '.join(done_desc)}): {original_goal}",
            remaining_slots,
        )
    return original_goal, remaining_slots


class MuscleMemoryController:
    """
    High-level orchestrator used by `BridgeServer` to wrap `cua_act`.
    Strictly fail-open: no internal exception in the memory layer can ever
    fail or alter a `cua_act` call that the normal loop would complete.
    """

    def __init__(
        self,
        store: MemoryStore | None = None,
        *,
        default_mode: str = "off",
        telemetry_path: Path | None = None,
    ):
        self.store = store or MemoryStore()
        self.default_mode = default_mode if default_mode in VALID_MEMORY_MODES else "off"
        self.telemetry_path = telemetry_path

    def _probe_current_context(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Single lightweight read to identify the app/page and initial live UI state."""
        route = {k: params[k] for k in ("sandbox", "backend", "session") if params.get(k)}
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
                return {"ok": False, "kind": "browser"}
            st = res.get("structuredContent") or {}
            url = extract_browser_url_from_state(st, params.get("tab_id"))
            cands, status_lines = index_browser_elements(st)
            return {
                "ok": True,
                "kind": "browser",
                "app_identity": build_browser_identity(url),
                "url": url,
                "candidates": cands,
                "status_lines": status_lines,
            }

        if params.get("pid") and params.get("window_id"):
            res = exec_tool(
                "get_window_state",
                {
                    **route,
                    "pid": int(params["pid"]),
                    "window_id": int(params["window_id"]),
                    # "both": the text-only labels (status lines such as "Saved ...") exist only in the markdown rendering;
                    # tree_format "elements" drops them, so status_contains checks could never succeed.
                    "tree_format": "both",
                    "include_screenshot": False,
                    "max_elements": 250,
                    # A window without an accessibility tree (canvas, OCR-only toolkit) makes the driver wait ~480 ms for
                    # one; cap the probe so a cache lookup never costs more than a quarter second. A miss is fail-open.
                    "timeout_ms": 250,
                },
            )
            if res.get("isError"):
                return {"ok": False, "kind": "desktop"}
            st = res.get("structuredContent") or {}
            cands, status_lines = index_desktop_elements(st)
            return {
                "ok": True,
                "kind": "desktop",
                "app_identity": extract_desktop_identity_from_state(st),
                "url": "",
                "candidates": cands,
                "status_lines": status_lines,
            }

        return {"ok": False, "kind": "unknown"}

    def _take_screenshot(self, exec_tool: ToolExecutor, params: dict[str, Any]) -> dict[str, Any] | None:
        route = {k: params[k] for k in ("sandbox", "backend", "session") if params.get(k)}
        if params.get("target_id") and params.get("tab_id"):
            res = exec_tool(
                "get_browser_state",
                {**route, "target_id": params["target_id"], "tab_id": params["tab_id"], "include_screenshot": True},
            )
        elif params.get("pid") and params.get("window_id"):
            res = exec_tool(
                "get_window_state",
                {
                    **route,
                    "pid": int(params["pid"]),
                    "window_id": int(params["window_id"]),
                    "include_accessibility_tree": False,
                    "include_screenshot": True,
                },
            )
        else:
            return None
        for c in res.get("content") or []:
            if c.get("type") == "image" and c.get("data"):
                return c
        return None

    POST_CONDITION_SETTLE_S = 1.5
    POST_CONDITION_POLL_S = 0.12

    @staticmethod
    def _final_checks(recipe: dict[str, Any]) -> list[dict[str, Any]]:
        """Recipe post_condition plus the final step's own effect checks (deduplicated)."""
        checks: list[dict[str, Any]] = []
        for c in list(recipe.get("post_condition") or []) + list((recipe.get("steps") or [{}])[-1].get("expect") or []):
            if isinstance(c, dict) and c not in checks:
                checks.append(c)
        return checks

    def _poll_final_checks(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        checks: list[dict[str, Any]],
        bound_slots: dict[str, str],
        cands: list[dict[str, Any]],
        status: list[str],
        url: str,
    ) -> tuple[bool, str]:
        """
        Verify the end state, re-observing for a short settle window. A background window can handle the last click
        a few hundred ms AFTER the driver returned (measured ~200 ms on a hidden GTK workspace), so a single read
        straight after the final action would either miss a real success or - worse - accept a missing effect.
        """
        ok, reason = verify_expect_checks(checks, cands, status, bound_slots, url)
        deadline = time.perf_counter() + self.POST_CONDITION_SETTLE_S
        while not ok and time.perf_counter() < deadline:
            time.sleep(self.POST_CONDITION_POLL_S)
            probe = self._probe_current_context(exec_tool, params)
            if not probe.get("ok"):
                continue
            ok, reason = verify_expect_checks(
                checks, probe.get("candidates") or [], probe.get("status_lines") or [], bound_slots, str(probe.get("url") or "")
            )
        return ok, reason

    def _replay_desktop_batched(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        recipe: dict[str, Any],
        bound_slots: dict[str, str],
        initial_ctx: dict[str, Any],
        *,
        want_final_shot: bool,
        stale_retries_left: int = 2,
    ) -> dict[str, Any]:
        """
        Replay a desktop recipe in ONE `run_steps` call after verifying step 0's
        semantic target and precondition against the already-fetched initial state.
        """
        steps = recipe.get("steps") or []
        if not steps:
            return {"ok": False, "replayed_steps": 0, "reason": "empty_recipe", "trace": []}

        # Pre-flight check on step 0 against initial_ctx (zero action cost if wrong screen!)
        s0 = steps[0]
        if s0.get("target"):
            c0, r0 = resolve_semantic_target(s0["target"], initial_ctx.get("candidates") or [])
            if not c0:
                return {"ok": False, "replayed_steps": 0, "reason": f"step_0:{r0}", "trace": []}
            pre_ok, pre_reason = check_preconditions(s0["target"], c0)
            if not pre_ok:
                return {"ok": False, "replayed_steps": 0, "reason": f"step_0:{pre_reason}", "trace": []}

        payload, sub_to_logical = _build_run_steps_payload(
            steps,
            bound_slots,
            params,
            want_final_shot=want_final_shot,
            initial_cands=initial_ctx.get("candidates") or [],
        )
        if payload is None:
            return {"unsupported": True}

        res = exec_tool("run_steps", payload)
        st = res.get("structuredContent") or {}

        # If mock/driver does not implement run_steps, fall back cleanly to step-by-step replay
        err_blob = " ".join(c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text").lower()
        # cua-driver reports a failed batch as isError WITH a structured per-step report (executed / failed_step / steps).
        # Only a result without that report means "run_steps itself is unavailable". Matching words such as "not found"
        # in the text would misread an ordinary missing-element failure as "unsupported" and re-run the whole recipe
        # step by step after part of it had already executed.
        has_batch_report = any(k in st for k in ("executed", "failed_step", "steps"))
        if res.get("isError") and not has_batch_report and ("unknown tool" in err_blob or "unsupported" in err_blob or "not found" in err_blob):
            return {"unsupported": True}

        step_results = st.get("steps") or []
        failed_sub = st.get("failed_step")

        # Determine how many logical steps already executed
        if res.get("isError") or st.get("ok") is False or failed_sub is not None:
            failed_sr: dict[str, Any] | None = None
            failed_logical = 0
            if isinstance(failed_sub, int) and 0 <= failed_sub < len(sub_to_logical):
                failed_logical = sub_to_logical[failed_sub]
                for cand_sr in step_results:
                    if isinstance(cand_sr, dict) and cand_sr.get("index") == failed_sub:
                        failed_sr = cand_sr
                        break
                if failed_sr is None and failed_sub < len(step_results) and isinstance(step_results[failed_sub], dict):
                    failed_sr = step_results[failed_sub]
                phase = str((failed_sr or {}).get("phase") or "").strip().lower()
                action_ran = phase in ("expect", "verify") or bool((failed_sr or {}).get("action_ok"))
                completed_logical = min(len(steps), failed_logical + (1 if action_ran else 0))
            elif step_results:
                completed_sub = 0
                for sr in step_results:
                    if isinstance(sr, dict) and sr.get("ok"):
                        completed_sub += 1
                    else:
                        if isinstance(sr, dict):
                            failed_sr = sr
                        break
                if completed_sub < len(sub_to_logical):
                    failed_logical = sub_to_logical[completed_sub]
                    phase = str((failed_sr or {}).get("phase") or "").strip().lower()
                    action_ran = phase in ("expect", "verify") or bool((failed_sr or {}).get("action_ok"))
                    completed_logical = min(len(steps), failed_logical + (1 if action_ran else 0))
                else:
                    completed_logical = len(steps)
                    failed_logical = len(steps)
            else:
                completed_logical = 0

            # Documented failure schema (verified live): top-level {ok:false, executed, failed_step, steps:[...]} where the
            # failing entry carries {index, ok:false, phase: find|action|expect, code, message}.
            if (
                failed_sr is not None
                and str(failed_sr.get("code") or "").lower() == "stale_observation"
                and stale_retries_left > 0
                and 0 <= completed_logical < len(steps)
            ):
                # "The window changed since your last read, so nothing was sent": nothing ran for that step. Re-read and
                # continue from exactly that step (never from the start).
                fresh = self._probe_current_context(exec_tool, params)
                if fresh.get("ok"):
                    done_trace = [
                        {
                            "step": i + 1,
                            "backend": "trace-memory",
                            "action_kind": steps[i].get("action"),
                            "target_label": (steps[i].get("target") or {}).get("name"),
                            "exec_ok": True,
                            "route": "run_steps",
                        }
                        for i in range(completed_logical)
                    ]
                    inner = self._replay_desktop_batched(
                        exec_tool,
                        params,
                        {**recipe, "steps": steps[completed_logical:]},
                        bound_slots,
                        fresh,
                        want_final_shot=want_final_shot,
                        stale_retries_left=stale_retries_left - 1,
                    )
                    if inner.get("unsupported"):
                        return {"ok": False, "replayed_steps": completed_logical, "reason": "stale_observation:retry_unsupported", "trace": done_trace, "image": None}
                    inner_trace = []
                    for t in inner.get("trace") or []:
                        t = dict(t)
                        if isinstance(t.get("step"), int):
                            t["step"] += completed_logical
                        inner_trace.append(t)
                    return {
                        **inner,
                        "replayed_steps": completed_logical + _safe_int(inner.get("replayed_steps"), 0),
                        "trace": done_trace + inner_trace,
                    }

            fail_detail = str(st.get("code") or "") or err_blob[:160] or f"step_{failed_logical}:run_steps_failed"
            if failed_sr is not None:
                phase_lbl = failed_sr.get("phase") or "action"
                detail = failed_sr.get("code") or failed_sr.get("error") or "failed"
                fail_detail = f"step_{failed_logical}:{phase_lbl}:{sanitize_short_label(str(detail), 60)}"

            trace = [
                {
                    "step": i + 1,
                    "backend": "trace-memory",
                    "action_kind": steps[i].get("action"),
                    "target_label": (steps[i].get("target") or {}).get("name"),
                    "exec_ok": True,
                    "route": "run_steps",
                }
                for i in range(completed_logical)
            ]
            return {
                "ok": False,
                "replayed_steps": completed_logical,
                "reason": fail_detail,
                "trace": trace,
                "image": None,
            }

        # All batched steps executed cleanly -> verify recipe post_condition!
        obs_st = (
            st.get("observe")
            or ((st.get("observation") or {}).get("state") if isinstance(st.get("observation"), dict) else None)
            or (st.get("observation") if isinstance(st.get("observation"), dict) else None)
            or (st if "elements" in st else None)
        )
        final_img = None
        for c in res.get("content") or []:
            if c.get("type") == "image" and c.get("data"):
                final_img = c
                break

        obs_is_partial = isinstance(obs_st, dict) and (
            str(obs_st.get("since_status") or "").lower() == "diff"
            or (
                isinstance(obs_st.get("total_element_count"), int)
                and isinstance(obs_st.get("elements"), list)
                and obs_st["total_element_count"] > len(obs_st["elements"])
            )
        )
        if isinstance(obs_st, dict) and "elements" in obs_st and not obs_is_partial:
            final_cands, final_status = index_desktop_elements(obs_st)
        else:
            # One lightweight observation if run_steps omitted inline observe elements
            probe = self._probe_current_context(exec_tool, params)
            final_cands = probe.get("candidates") or []
            final_status = probe.get("status_lines") or []

        post_ok, post_reason = self._poll_final_checks(
            exec_tool, params, self._final_checks(recipe), bound_slots, final_cands, final_status, ""
        )
        trace = [
            {
                "step": i + 1,
                "backend": "trace-memory",
                "action_kind": steps[i].get("action"),
                "target_label": (steps[i].get("target") or {}).get("name"),
                "exec_ok": True,
                "route": "run_steps",
            }
            for i in range(len(steps))
        ]
        if not post_ok:
            return {
                "ok": False,
                "replayed_steps": len(steps),
                "reason": f"post_condition:{post_reason}",
                "trace": trace,
                "image": final_img,
            }

        if want_final_shot and final_img is None:
            final_img = self._take_screenshot(exec_tool, params)
        return {
            "ok": True,
            "replayed_steps": len(steps),
            "reason": "ok",
            "trace": trace,
            "image": final_img,
        }

    def _replay_step_by_step(
        self,
        exec_tool: ToolExecutor,
        params: dict[str, Any],
        recipe: dict[str, Any],
        bound_slots: dict[str, str],
        initial_ctx: dict[str, Any],
        *,
        want_final_shot: bool,
        progress_out: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Semantic step-by-step replay used for browser CDP flows (batching
        consecutive form fills on a single snapshot) and as desktop fallback
        when `run_steps` is unavailable or unsafe to batch.
        Every action is pinned to the caller's target_id/tab_id (browser) or
        pid/window_id (desktop).
        """
        route = {k: params[k] for k in ("sandbox", "backend", "session") if params.get(k)}
        steps = recipe.get("steps") or []
        is_browser = initial_ctx.get("kind") == "browser"

        cur_cands = list(initial_ctx.get("candidates") or [])
        cur_status = list(initial_ctx.get("status_lines") or [])
        cur_url = str(initial_ctx.get("url") or "")
        trace: list[dict[str, Any]] = []
        snapshot_dirty = False
        deferred_expects: list[dict[str, Any]] = []

        def _sync_progress(done_steps: int) -> None:
            if progress_out is not None:
                progress_out["replayed_steps"] = done_steps
                progress_out["trace"] = list(trace)

        def refresh_state() -> bool:
            nonlocal cur_cands, cur_status, cur_url, snapshot_dirty
            probe = self._probe_current_context(exec_tool, params)
            if not probe.get("ok"):
                return False
            cur_cands = probe.get("candidates") or []
            cur_status = probe.get("status_lines") or []
            cur_url = str(probe.get("url") or "")
            snapshot_dirty = False
            return True

        for i, st in enumerate(steps):
            action = str(st.get("action") or "")
            target = st.get("target")

            # Refresh only when a prior step mutated DOM/UI and we need fresh live refs/tokens
            if snapshot_dirty:
                if not refresh_state():
                    return {
                        "ok": False,
                        "replayed_steps": i,
                        "reason": f"step_{i}:observe_failed",
                        "trace": trace,
                        "image": None,
                    }

            live_cand = None
            if isinstance(target, dict):
                live_cand, res_reason = resolve_semantic_target(target, cur_cands)
                if not live_cand:
                    return {
                        "ok": False,
                        "replayed_steps": i,
                        "reason": f"step_{i}:{res_reason}",
                        "trace": trace,
                        "image": None,
                    }
                pre_ok, pre_reason = check_preconditions(target, live_cand)
                if not pre_ok:
                    return {
                        "ok": False,
                        "replayed_steps": i,
                        "reason": f"step_{i}:{pre_reason}",
                        "trace": trace,
                        "image": None,
                    }

            # Execute step using live resolved token/ref pinned strictly to caller target
            exec_res: dict[str, Any]
            if is_browser:
                tid, tab = params["target_id"], params["tab_id"]
                if action == "browser_click":
                    exec_res = {"isError": True}
                    if params.get("sandbox"):
                        # Same route the normal loop uses inside a private sandbox: trusted input avoids dom_event's
                        # ~430 ms read-back stall (measured: replay clicks were 8x slower than the loop's).
                        exec_res = exec_tool(
                            "browser_click",
                            {
                                **route,
                                "target_id": tid,
                                "tab_id": tab,
                                "ref": live_cand["ref"],
                                "input_route": "trusted",
                                "delivery_mode": "foreground",
                            },
                        )
                    if exec_res.get("isError"):
                        exec_res = exec_tool(
                            "browser_click",
                            {**route, "target_id": tid, "tab_id": tab, "ref": live_cand["ref"], "input_route": "dom_event"},
                        )
                    snapshot_dirty = True
                elif action == "browser_type":
                    val = bound_slots.get(str(st.get("slot") or ""))
                    if val is None:
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:unbound_slot", "trace": trace, "image": None}
                    exec_res = exec_tool(
                        "browser_type",
                        {
                            **route,
                            "target_id": tid,
                            "tab_id": tab,
                            "ref": live_cand["ref"],
                            "text": val,
                            # replace only when the field already holds text (as the normal loop does); an unconditional
                            # replace measured ~100 ms slower per field
                            "replace": bool(live_cand.get("value")),
                        },
                    )
                    # Batch consecutive browser_type/browser_select steps on the same snapshot!
                    next_act = str(steps[i + 1].get("action") or "") if i + 1 < len(steps) else ""
                    snapshot_dirty = next_act not in ("browser_type", "browser_select")
                elif action == "browser_select":
                    val = bound_slots.get(str(st.get("slot") or ""))
                    if val is None:
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:unbound_slot", "trace": trace, "image": None}
                    exec_res = exec_tool(
                        "browser_select",
                        {**route, "target_id": tid, "tab_id": tab, "ref": live_cand["ref"], "label": val},
                    )
                    next_act = str(steps[i + 1].get("action") or "") if i + 1 < len(steps) else ""
                    snapshot_dirty = next_act not in ("browser_type", "browser_select")
                elif action == "scroll":
                    direction = str(st.get("direction") or "down").lower()
                    amount = max(1, _safe_int(st.get("amount"), 4))
                    delta = amount * 120
                    dx = delta if direction == "right" else (-delta if direction == "left" else 0)
                    dy = delta if direction == "down" else (-delta if direction == "up" else 0)
                    ptr_args: dict[str, Any] = {
                        **route,
                        "target_id": tid,
                        "tab_id": tab,
                        "action": "scroll",
                        "delta_x": dx,
                        "delta_y": dy,
                    }
                    if live_cand and live_cand.get("ref"):
                        ptr_args["ref"] = live_cand["ref"]
                    exec_res = exec_tool("browser_pointer", ptr_args)
                    snapshot_dirty = True
                else:
                    # Never emit untargeted press_key/hotkey outside target_id/tab_id
                    return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:unsupported_action:{action}", "trace": trace, "image": None}
            else:
                pid, wid = int(params["pid"]), int(params["window_id"])
                if action == "click":
                    if live_cand and live_cand.get("element_token"):
                        exec_res = exec_tool(
                            "click",
                            {**route, "pid": pid, "window_id": wid, "element_token": live_cand["element_token"]},
                        )
                    elif live_cand and live_cand.get("cx") is not None and live_cand.get("cy") is not None:
                        exec_res = exec_tool(
                            "click",
                            {**route, "pid": pid, "window_id": wid, "x": int(live_cand["cx"]), "y": int(live_cand["cy"])},
                        )
                    else:
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:no_live_handle", "trace": trace, "image": None}
                    snapshot_dirty = True
                elif action == "set_value":
                    val = bound_slots.get(str(st.get("slot") or ""))
                    if val is None or not live_cand or not live_cand.get("element_token"):
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:set_value_unresolvable", "trace": trace, "image": None}
                    exec_res = exec_tool(
                        "set_value",
                        {**route, "pid": pid, "window_id": wid, "element_token": live_cand["element_token"], "value": val},
                    )
                    next_act = str(steps[i + 1].get("action") or "") if i + 1 < len(steps) else ""
                    snapshot_dirty = next_act != "set_value"
                elif action == "type_text":
                    val = bound_slots.get(str(st.get("slot") or ""))
                    if val is None:
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:unbound_slot", "trace": trace, "image": None}
                    if live_cand and live_cand.get("element_token"):
                        cr = exec_tool("click", {**route, "pid": pid, "window_id": wid, "element_token": live_cand["element_token"]})
                    elif live_cand and live_cand.get("cx") is not None:
                        cr = exec_tool("click", {**route, "pid": pid, "window_id": wid, "x": int(live_cand["cx"]), "y": int(live_cand["cy"])})
                    else:
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:no_live_handle", "trace": trace, "image": None}
                    if cr.get("isError"):
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:focus_click_failed", "trace": trace, "image": None}
                    exec_tool("hotkey", {**route, "pid": pid, "window_id": wid, "keys": ["ctrl", "a"]})
                    exec_res = exec_tool("type_text", {**route, "pid": pid, "window_id": wid, "text": val})
                    snapshot_dirty = True
                elif action == "hotkey":
                    keys = list(st.get("keys") or [])
                    if not keys:
                        return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:empty_hotkey", "trace": trace, "image": None}
                    exec_res = exec_tool("hotkey", {**route, "pid": pid, "window_id": wid, "keys": keys})
                    snapshot_dirty = True
                elif action == "press_key":
                    exec_res = exec_tool("press_key", {**route, "pid": pid, "window_id": wid, "key": str(st.get("key") or "Return")})
                    snapshot_dirty = True
                elif action == "scroll":
                    exec_res = exec_tool(
                        "scroll",
                        {**route, "pid": pid, "window_id": wid, "direction": str(st.get("direction") or "down"), "amount": _safe_int(st.get("amount"), 4)},
                    )
                    snapshot_dirty = True
                else:
                    return {"ok": False, "replayed_steps": i, "reason": f"step_{i}:unsupported_action:{action}", "trace": trace, "image": None}

            if exec_res.get("isError"):
                return {
                    "ok": False,
                    "replayed_steps": i,
                    "reason": f"step_{i}:action_error",
                    "trace": trace,
                    "image": None,
                }

            trace.append(
                {
                    "step": i + 1,
                    "backend": "trace-memory",
                    "action_kind": action,
                    "target_label": (target or {}).get("name") if isinstance(target, dict) else action,
                    "exec_ok": True,
                    "route": f"replay_{action}",
                }
            )
            _sync_progress(i + 1)

            # Verify step-level expected state change when non-batched or click/navigation
            step_expects = list(st.get("expect") or [])
            if step_expects and not snapshot_dirty:
                # Consecutive typed/selected fields share one snapshot; keep their value checks and verify them
                # together with the next refresh instead of silently skipping them.
                deferred_expects.extend(step_expects)
                step_expects = []
            elif deferred_expects and snapshot_dirty:
                step_expects = deferred_expects + step_expects
                deferred_expects = []
            if step_expects and snapshot_dirty:
                if not refresh_state():
                    return {"ok": False, "replayed_steps": i + 1, "reason": f"step_{i}:post_observe_failed", "trace": trace, "image": None}
                ok_exp, exp_reason = verify_expect_checks(step_expects, cur_cands, cur_status, bound_slots, cur_url)
                if not ok_exp:
                    return {
                        "ok": False,
                        "replayed_steps": i + 1,
                        "reason": f"step_{i}:{exp_reason}",
                        "trace": trace,
                        "image": None,
                    }

        # Final post-condition verification
        # Reuse the observation taken right after the last step when it is still current (no second round-trip).
        if deferred_expects:
            if not refresh_state():
                return {"ok": False, "replayed_steps": len(steps), "reason": "post_observe_failed", "trace": trace, "image": None}
            ok_exp, exp_reason = verify_expect_checks(deferred_expects, cur_cands, cur_status, bound_slots, cur_url)
            if not ok_exp:
                return {"ok": False, "replayed_steps": len(steps), "reason": f"final:{exp_reason}", "trace": trace, "image": None}
            deferred_expects = []
            snapshot_dirty = False
        if snapshot_dirty and not refresh_state():
            return {"ok": False, "replayed_steps": len(steps), "reason": "post_observe_failed", "trace": trace, "image": None}
        post_ok, post_reason = self._poll_final_checks(
            exec_tool, params, self._final_checks(recipe), bound_slots, cur_cands, cur_status, cur_url
        )
        if not post_ok:
            return {
                "ok": False,
                "replayed_steps": len(steps),
                "reason": f"post_condition:{post_reason}",
                "trace": trace,
                "image": None,
            }

        final_img = self._take_screenshot(exec_tool, params) if want_final_shot else None
        return {
            "ok": True,
            "replayed_steps": len(steps),
            "reason": "ok",
            "trace": trace,
            "image": final_img,
        }

    def execute_cua_act(
        self,
        exec_tool: ToolExecutor,
        engine_act: Callable[[ToolExecutor, dict[str, Any]], tuple[dict[str, Any], dict[str, Any] | None]],
        params: dict[str, Any],
        *,
        supports_run_steps: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """
        Wrap `engine.act` with muscle memory lookup, semantic replay, safe
        mid-replay fallback, and verified recipe recording.

        Strictly fail-open: any internal exception during probe, match, replay,
        bookkeeping, tracing, or store I/O falls back cleanly without ever
        failing a `cua_act` call that the normal loop would complete.
        """
        raw_mode = str(params.get("memory") or self.default_mode).strip().lower()
        mode = raw_mode if raw_mode in VALID_MEMORY_MODES else self.default_mode
        goal = str(params.get("goal") or "").strip()
        allow_destructive = bool(params.get("allow_destructive_replay", False))
        want_final_shot = bool(params.get("return_final_screenshot", True))

        # Mode "off": zero overhead passthrough (identical to calling engine_act directly)
        if mode == "off" or not goal:
            summary, img = engine_act(exec_tool, params)
            self._attach_memory_meta(
                summary,
                mode=mode,
                hit=False,
                steps_replayed=0,
                steps_decided=_safe_int(summary.get("steps_executed"), 0),
                time_saved_ms=0,
            )
            return summary, img

        t_start = time.perf_counter()
        memory_errors: list[str] = []

        def _note_error(stage: str, exc: Exception) -> None:
            msg = sanitize_short_label(f"{stage}:{type(exc).__name__}:{exc}", 160)
            if msg and msg not in memory_errors:
                memory_errors.append(msg)

        destructive_hits: list[str] = []
        destructive_refused = False
        try:
            destructive_hits = detect_destructive_goal(goal, text_inputs=params.get("text_inputs"))
        except Exception as exc:
            _note_error("destructive_check", exc)
            destructive_hits = ["check_error"]

        # Step 1: Try replay in "auto" or "replay-only" mode
        can_replay = mode in ("auto", "replay-only")
        if can_replay and destructive_hits and not allow_destructive:
            can_replay = False
            destructive_refused = True
            record_memory_telemetry(
                event="destructive_refused",
                ok=True,
                mode=mode,
                path=self.telemetry_path,
            )

        if can_replay:
            ctx: dict[str, Any] = {}
            app_id_obj: dict[str, Any] = {}
            match: dict[str, Any] | None = None
            try:
                ctx = self._probe_current_context(exec_tool, params)
                app_id_obj = ctx.get("app_identity") or {}
                if ctx.get("ok") and app_id_obj:
                    match = self.store.match(goal, app_id_obj, params.get("text_inputs"))
            except Exception as exc:
                _note_error("probe_or_match", exc)
                match = None

            if match:
                recipe = match["recipe"]
                rid = str(recipe.get("id") or "")
                bound_slots = match.get("bound_slots") or {}
                match_type = str(match.get("match_type") or "exact")
                match_score = _safe_float(match.get("score"), 1.0)
                app_label = str(app_id_obj.get("app_id") or "desktop")

                # Check stored recipe template, steps, post_conditions, AND bound slot values
                recipe_destructive: list[str] = []
                try:
                    recipe_destructive = detect_destructive_recipe(recipe, bound_slots)
                except Exception as exc:
                    _note_error("destructive_recipe_check", exc)
                    recipe_destructive = ["check_error"]

                if not allow_destructive and recipe_destructive:
                    destructive_refused = True
                    record_memory_telemetry(
                        event="destructive_refused",
                        ok=True,
                        app_class=app_label,
                        mode=mode,
                        path=self.telemetry_path,
                    )
                else:
                    # Attempt replay (fail-open on any unexpected exception)
                    rep: dict[str, Any] = {"ok": False, "replayed_steps": 0, "reason": "replay_error", "trace": []}
                    progress: dict[str, Any] = {"replayed_steps": 0, "trace": []}
                    replay_threw = False
                    try:
                        if ctx.get("kind") == "desktop" and supports_run_steps:
                            rep = self._replay_desktop_batched(
                                exec_tool,
                                params,
                                recipe,
                                bound_slots,
                                ctx,
                                want_final_shot=want_final_shot,
                            )
                            if rep.get("unsupported"):
                                rep = self._replay_step_by_step(
                                    exec_tool,
                                    params,
                                    recipe,
                                    bound_slots,
                                    ctx,
                                    want_final_shot=want_final_shot,
                                    progress_out=progress,
                                )
                        else:
                            rep = self._replay_step_by_step(
                                exec_tool,
                                params,
                                recipe,
                                bound_slots,
                                ctx,
                                want_final_shot=want_final_shot,
                                progress_out=progress,
                            )
                    except Exception as exc:
                        replay_threw = True
                        _note_error("replay", exc)
                        rep = {
                            "ok": False,
                            "replayed_steps": _safe_int(progress.get("replayed_steps"), 0),
                            "reason": f"replay_exception:{type(exc).__name__}",
                            "trace": list(progress.get("trace") or []),
                            "image": None,
                        }

                    replay_ms = round((time.perf_counter() - t_start) * 1000)
                    replayed_steps = _safe_int(rep.get("replayed_steps"), 0)
                    baseline_ms = _safe_int((recipe.get("stats") or {}).get("baseline_elapsed_ms"), 0)

                    if rep.get("ok"):
                        try:
                            self.store.mark_replay_success(rid, replay_ms)
                        except Exception as exc:
                            _note_error("mark_replay_success", exc)
                        saved_ms = max(0, baseline_ms - replay_ms)
                        record_memory_telemetry(
                            event="replay_hit",
                            ok=True,
                            latency_ms=replay_ms,
                            time_saved_ms=saved_ms,
                            app_class=app_label,
                            mode=mode,
                            path=self.telemetry_path,
                        )
                        summary: dict[str, Any] = {
                            "status": "completed",
                            "reason": f"Replayed recipe {rid} ({replayed_steps}/{len(recipe.get('steps') or [])} steps, verified).",
                            "steps_executed": replayed_steps,
                            "decider_mode": "trace-memory",
                            "backends_used": ["trace-memory"],
                            "bypass_hits": replayed_steps,
                            "total_decider_ms": 0,
                            "total_ocr_ms": 0,
                            "elapsed_ms": replay_ms,
                            "trace": rep.get("trace") or [],
                        }
                        self._attach_memory_meta(
                            summary,
                            mode=mode,
                            hit=True,
                            match_type=match_type,
                            match_score=match_score,
                            recipe_id=rid,
                            steps_replayed=replayed_steps,
                            steps_decided=0,
                            time_saved_ms=saved_ms,
                            error="; ".join(memory_errors) if memory_errors else None,
                        )
                        return summary, rep.get("image")

                    # If replay threw before executing any action, proceed cleanly through normal engine_act
                    if replay_threw and replayed_steps == 0:
                        try:
                            self.store.mark_replay_failure(rid, str(rep.get("reason") or "replay_exception"))
                        except Exception as exc:
                            _note_error("mark_replay_failure", exc)
                    else:
                        # Mid-replay or post-condition failure -> record failure, quarantine if threshold reached,
                        # and fall back safely to normal cua_act for the REMAINING goal only!
                        fail_reason = str(rep.get("reason") or "replay_failed")
                        quarantined_now = False
                        try:
                            updated_rec = self.store.mark_replay_failure(rid, fail_reason)
                            quarantined_now = bool(((updated_rec or {}).get("stats") or {}).get("quarantined"))
                        except Exception as exc:
                            _note_error("mark_replay_failure", exc)

                        record_memory_telemetry(
                            event="replay_fallback",
                            ok=False,
                            latency_ms=replay_ms,
                            app_class=app_label,
                            mode=mode,
                            path=self.telemetry_path,
                        )

                        n_recipe_steps = len(recipe.get("steps") or [])
                        if n_recipe_steps and replayed_steps >= n_recipe_steps:
                            # Every recorded action already ran; only the end-state check failed. There is nothing left
                            # to do, so handing the goal back to the loop would make it act on a finished task (it was
                            # observed re-clicking the form fields). Report honestly instead of repeating anything.
                            unconfirmed: dict[str, Any] = {
                                "status": "unconfirmed",
                                "reason": (
                                    f"Replayed all {n_recipe_steps} recorded steps of recipe {rid}, but the expected end state "
                                    f"was not confirmed ({sanitize_short_label(fail_reason, 120)}). Nothing was repeated."
                                ),
                                "steps_executed": replayed_steps,
                                "decider_mode": "trace-memory",
                                "backends_used": ["trace-memory"],
                                "bypass_hits": replayed_steps,
                                "total_decider_ms": 0,
                                "total_ocr_ms": 0,
                                "elapsed_ms": replay_ms,
                                "trace": rep.get("trace") or [],
                            }
                            self._attach_memory_meta(
                                unconfirmed,
                                mode=mode,
                                hit=True,
                                match_type=match_type,
                                match_score=match_score,
                                recipe_id=rid,
                                steps_replayed=replayed_steps,
                                steps_decided=0,
                                time_saved_ms=0,
                                fallback=True,
                                fallback_reason=fail_reason,
                                quarantined=quarantined_now,
                                error="; ".join(memory_errors) if memory_errors else None,
                            )
                            return unconfirmed, rep.get("image")

                        fb_params = dict(params)
                        try:
                            rem_goal, rem_texts = _build_remaining_goal(
                                goal,
                                recipe.get("steps") or [],
                                replayed_steps,
                                bound_slots,
                            )
                            fb_params["goal"] = rem_goal
                            if rem_texts:
                                fb_params["text_inputs"] = rem_texts
                            else:
                                fb_params.pop("text_inputs", None)
                            orig_max = _safe_int(params.get("max_steps"), 8) or 8
                            fb_params["max_steps"] = max(1, orig_max - replayed_steps)
                        except Exception as exc:
                            _note_error("build_remaining_goal", exc)

                        fb_summary, fb_img = engine_act(exec_tool, fb_params)
                        decided_steps = _safe_int(fb_summary.get("steps_executed"), 0)
                        total_elapsed = round((time.perf_counter() - t_start) * 1000)

                        # Merge replay trace + fallback trace
                        combined_trace = list(rep.get("trace") or [])
                        offset = len(combined_trace)
                        for item in fb_summary.get("trace") or []:
                            copied = dict(item)
                            if isinstance(copied.get("step"), int):
                                copied["step"] = copied["step"] + offset
                            combined_trace.append(copied)

                        backends = ["trace-memory"] + [
                            b for b in (fb_summary.get("backends_used") or []) if b != "trace-memory"
                        ]
                        total_steps_in_recipe = max(1, len(recipe.get("steps") or []))
                        partial_saved = max(0, round((replayed_steps / total_steps_in_recipe) * baseline_ms) - replay_ms)

                        fb_summary["steps_executed"] = replayed_steps + decided_steps
                        fb_summary["backends_used"] = backends
                        fb_summary["elapsed_ms"] = total_elapsed
                        fb_summary["trace"] = combined_trace
                        self._attach_memory_meta(
                            fb_summary,
                            mode=mode,
                            hit=True,
                            match_type=match_type,
                            match_score=match_score,
                            recipe_id=rid,
                            steps_replayed=replayed_steps,
                            steps_decided=decided_steps,
                            time_saved_ms=partial_saved,
                            fallback=True,
                            fallback_reason=fail_reason,
                            quarantined=quarantined_now,
                            error="; ".join(memory_errors) if memory_errors else None,
                        )
                        return fb_summary, fb_img
            elif not memory_errors:
                record_memory_telemetry(
                    event="miss",
                    ok=True,
                    app_class=str(app_id_obj.get("app_id") or ""),
                    mode=mode,
                    path=self.telemetry_path,
                )

        # Step 2: Normal cua_act execution (wrapped with TracingExecutor if recording allowed)
        can_record = mode in ("auto", "record-only")
        if not can_record:
            summary, img = engine_act(exec_tool, params)
            self._attach_memory_meta(
                summary,
                mode=mode,
                hit=False,
                steps_replayed=0,
                steps_decided=_safe_int(summary.get("steps_executed"), 0),
                time_saved_ms=0,
                destructive_refused=destructive_refused,
                error="; ".join(memory_errors) if memory_errors else None,
            )
            return summary, img

        tracer = TracingExecutor(exec_tool, params)
        summary, img = engine_act(tracer, params)
        decided_steps = _safe_int(summary.get("steps_executed"), 0)

        recorded = False
        recorded_id: str | None = None
        record_skip_reason: str | None = None

        if summary.get("status") == "completed":
            try:
                if tracer.trace_error:
                    _note_error("trace", RuntimeError(tracer.trace_error))
                    record_skip_reason = "trace_error"
                elif tracer.has_sensitive_surface:
                    record_skip_reason = "sensitive_surface"
                elif tracer.used_clipboard:
                    record_skip_reason = "clipboard_used"
                elif tracer.desktop_browser_detected:
                    record_skip_reason = "desktop_browser_requires_cdp"
                elif tracer.unrecordable_action:
                    record_skip_reason = f"unrecordable_action:{tracer.unrecordable_action_name}" if tracer.unrecordable_action_name else "unrecordable_action"
                elif not tracer.app_identity:
                    record_skip_reason = "missing_app_identity"
                else:
                    steps, post_cond, verified_ok = tracer.finalize_and_build_recipe_payload(goal, summary)
                    if not (verified_ok and steps):
                        if tracer.desktop_browser_detected:
                            record_skip_reason = "desktop_browser_requires_cdp"
                        elif tracer.nonreplayable_reason:
                            record_skip_reason = tracer.nonreplayable_reason
                        else:
                            record_skip_reason = "unverified_or_non_semantic"
                    else:
                        # Refuse to RECORD destructive runs by default
                        all_destructive = list(destructive_hits)
                        for h in detect_destructive_steps(steps, post_cond):
                            if h not in all_destructive:
                                all_destructive.append(h)
                        if all_destructive and not allow_destructive:
                            record_skip_reason = "destructive_action"
                        elif tracer.final_step_unverified:
                            record_skip_reason = "final_step_has_no_effect_check"
                        else:
                            try:
                                rec = self.store.record(
                                    goal=goal,
                                    app_identity=tracer.app_identity,
                                    steps=steps,
                                    post_condition=post_cond,
                                    text_inputs=tracer.text_inputs,
                                    observed_typed=tracer.observed_typed,
                                    baseline_elapsed_ms=_safe_int(summary.get("elapsed_ms"), 0),
                                    baseline_decider_ms=_safe_int(summary.get("total_decider_ms"), 0),
                                    require_final_effect=True,
                                )
                                recorded = True
                                recorded_id = str(rec["id"])
                                record_memory_telemetry(
                                    event="recorded",
                                    ok=True,
                                    app_class=str(tracer.app_identity.get("app_id") or ""),
                                    mode=mode,
                                    path=self.telemetry_path,
                                )
                            except ValueError as exc:
                                record_skip_reason = sanitize_short_label(str(exc), 80)
                            except Exception as exc:
                                _note_error("store_record", exc)
                                record_skip_reason = "store_error"
            except Exception as exc:
                _note_error("finalize_or_record", exc)
                record_skip_reason = "store_error"

        self._attach_memory_meta(
            summary,
            mode=mode,
            hit=False,
            recipe_id=recorded_id,
            steps_replayed=0,
            steps_decided=decided_steps,
            time_saved_ms=0,
            recorded=recorded,
            record_skip_reason=record_skip_reason,
            destructive_refused=destructive_refused,
            error="; ".join(memory_errors) if memory_errors else None,
        )
        return summary, img

    @staticmethod
    def _attach_memory_meta(
        summary: dict[str, Any],
        *,
        mode: str,
        hit: bool,
        steps_replayed: int,
        steps_decided: int,
        time_saved_ms: int,
        match_type: str | None = None,
        match_score: float | None = None,
        recipe_id: str | None = None,
        recorded: bool = False,
        record_skip_reason: str | None = None,
        fallback: bool = False,
        fallback_reason: str | None = None,
        quarantined: bool = False,
        destructive_refused: bool = False,
        error: str | None = None,
    ) -> None:
        summary["memory_hit"] = bool(hit)
        summary["steps_replayed"] = int(steps_replayed)
        summary["steps_decided"] = int(steps_decided)
        summary["time_saved_ms_est"] = int(time_saved_ms)
        summary["memory"] = {
            "mode": mode,
            "hit": bool(hit),
            "match_type": match_type,
            "match_score": match_score,
            "recipe_id": recipe_id,
            "steps_replayed": int(steps_replayed),
            "steps_decided": int(steps_decided),
            "time_saved_ms_est": int(time_saved_ms),
            "recorded": bool(recorded),
            "record_skip_reason": record_skip_reason,
            "fallback": bool(fallback),
            "fallback_reason": fallback_reason,
            "quarantined": bool(quarantined),
            "destructive_refused": bool(destructive_refused),
            "error": error,
        }


# ---------------------------------------------------------------------------
# Standalone CLI: python3 -m engine.trace_memory <list|inspect|forget|clear|stats>
# ---------------------------------------------------------------------------

def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m engine.trace_memory",
        description="Manage learned muscle-memory recipes for omarchy-agent-cua.",
    )
    parser.add_argument("--store", default=None, help="Optional path to recipes.json store.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List stored recipes.")
    p_list.add_argument("--app", default=None, help="Filter by app_id.")
    p_list.add_argument("--hide-quarantined", action="store_true")
    p_list.add_argument("--limit", type=int, default=100)

    p_insp = sub.add_parser("inspect", help="Inspect a recipe by id.")
    p_insp.add_argument("recipe_id")

    p_fgt = sub.add_parser("forget", help="Delete a single recipe by id.")
    p_fgt.add_argument("recipe_id")

    p_clr = sub.add_parser("clear", help="Clear recipes.")
    p_clr.add_argument("--app", default=None, help="Only clear recipes for this app_id.")
    p_clr.add_argument("--quarantined-only", action="store_true")

    sub.add_parser("stats", help="Show summary statistics.")

    args = parser.parse_args(argv)
    store = MemoryStore(args.store)

    if args.cmd == "list":
        res = store.list_recipes(
            app_id=args.app,
            include_quarantined=not args.hide_quarantined,
            limit=args.limit,
        )
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "inspect":
        rec = store.inspect_recipe(args.recipe_id)
        if rec is None:
            print(json.dumps({"ok": False, "error": f"Recipe not found: {args.recipe_id}"}, indent=2))
            return 1
        print(json.dumps({"ok": True, "recipe": rec}, indent=2))
        return 0
    if args.cmd == "forget":
        removed = store.forget_recipe(args.recipe_id)
        print(json.dumps({"ok": removed, "recipe_id": args.recipe_id}, indent=2))
        return 0 if removed else 1
    if args.cmd == "clear":
        removed = store.clear(app_id=args.app, quarantined_only=args.quarantined_only)
        print(json.dumps({"ok": True, "removed": removed}, indent=2))
        return 0
    if args.cmd == "stats":
        res = store.list_recipes(limit=1)
        res.pop("recipes", None)
        print(json.dumps(res, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(_cli_main())
