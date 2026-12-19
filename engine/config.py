"""
Configuration & hardened secret loading for omarchy-agent-cua.

Security invariants:
  - API keys are NEVER written into config.json, logs, errors, or telemetry.
  - Key files MUST be regular files (symlinks refused) owned by the current user
    with no group/other permissions (0600 / 0400).
  - HTTP endpoints default to HTTPS or loopback-only (127.0.0.1 / localhost / ::1)
    unless explicitly opted in via allow_insecure_http=True.
"""

from __future__ import annotations

import ipaddress
import hashlib
import json
import os
import re
import stat
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

APP_NAME = "omarchy-agent-cua"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / APP_NAME
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state")) / APP_NAME
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / APP_NAME

CONFIG_FILE = CONFIG_DIR / "config.json"
TELEMETRY_FILE = STATE_DIR / "telemetry.json"
DEFAULT_TYPESAFE_KEY_FILE = CONFIG_DIR / "typesafe-key"

VALID_DECIDER_MODES = ("hybrid", "typesafe-jev", "ollama", "openai-compat", "local-heuristic")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "pool": {
        # Warm pool of pre-booted idle Tier-2 sandboxes (per bridge process). 0 disables it.
        "size": 1,
        "idle_timeout_sec": 300.0,  # destroyed after this long unused; pool disarms until next sandbox use
        "refill_idle_sec": 1.0,  # refill only after the bridge has been idle this long
        "max_total": 2,  # machine-wide cap on idle pooled sandboxes across all bridge processes
        "max_cpu_busy": 0.85,  # skip refill while the machine is more than this busy (instantaneous CPU fraction)
    },
    "concurrency": {
        # Cross-process gates; callers queue instead of failing, then get a clean `busy` refusal.
        "max_active_acts": 8,  # concurrent cua_act loops machine-wide
        "max_boots": 3,  # concurrent sandbox boots machine-wide
        "tier1_seats": 2,  # Tier-1 agents share the main desktop's two hardware input seats
        "queue_timeout_sec": 120.0,
    },
    "decider": {
        "mode": "hybrid",
        "primary": "auto",  # auto | typesafe-jev | ollama | openai-compat | local-heuristic
        "heuristic_bypass": True,
        "heuristic_min_confidence": 0.88,
        "heuristic_min_margin": 0.34,
        "fallback_chain": ["typesafe-jev", "ollama", "openai-compat", "local-heuristic"],
        "timeout_sec": 12.0,
        "typesafe": {
            "host": "api.typesafe.ai",
            "path": "/v1/systemone",
            "model": "jev-latest",
            "key_file": "",
        },
        "ollama": {
            "base_url": "http://127.0.0.1:11434",
            "model": "qwen2.5:1.5b",
            "keep_alive": "10m",
            "num_gpu": -1,  # -1 = Ollama default, 0 = CPU-only (safe on tight VRAM)
            "num_predict": 140,
            "allow_insecure_http": False,
        },
        "openai_compat": {
            "base_url": "http://127.0.0.1:8080/v1",
            "model": "local-model",
            "api_key_env": "OPENAI_API_KEY",
            "allow_insecure_http": False,
        },
    },
    "execution": {
        "dwell_ms": 0,
        "adaptive_settle_max_ms": 120,
        "adaptive_settle_poll_ms": 20,
        "max_candidates": 28,
        "max_state_bytes": 18000,
    },
    "ui": {
        "show_latency_in_bar": True,
    },
}


class ConfigSecurityError(ValueError):
    """Raised when a URL, slug, or secret file violates security policy."""


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(base))
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def sanitize_slug(raw: str, default: str = "agent", max_len: int = 24) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", (raw or "").strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(".-_")
    if len(cleaned) > max_len and max_len >= 12:
        # Never truncate silently: two long names sharing a prefix must stay two different sandboxes / slots.
        digest = hashlib.sha1((raw or "").strip().encode("utf-8", errors="ignore")).hexdigest()[:7]
        cleaned = f"{cleaned[: max_len - 8].rstrip('.-_')}-{digest}"
    cleaned = cleaned[:max_len]
    if not cleaned or not SLUG_RE.match(cleaned):
        return default
    return cleaned


def validate_strict_slug(value: str) -> str:
    if not isinstance(value, str) or not SLUG_RE.match(value):
        raise ConfigSecurityError(
            f"Invalid identifier {value!r}: must match {SLUG_RE.pattern}"
        )
    return value


def validate_endpoint_url(url: str, *, allow_insecure_http: bool = False) -> urllib.parse.ParseResult:
    """
    Validate an HTTP(S) endpoint URL.
    - Allows https:// to any valid hostname.
    - Allows http:// ONLY for loopback hosts (127.0.0.1, localhost, ::1) unless
      allow_insecure_http=True is explicitly configured.
    - Rejects embedded credentials, file://, and malformed schemes.
    """
    if not isinstance(url, str) or not url.strip():
        raise ConfigSecurityError("Endpoint URL must be a non-empty string.")
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ConfigSecurityError(f"Unsupported URL scheme {parsed.scheme!r}; use http or https.")
    if not parsed.hostname:
        raise ConfigSecurityError(f"Endpoint URL missing hostname: {url!r}")
    if parsed.username or parsed.password:
        raise ConfigSecurityError("Embedded URL credentials are forbidden; use env vars instead.")

    host = parsed.hostname.lower()
    is_loopback = host == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False

    if parsed.scheme == "http" and not is_loopback and not allow_insecure_http:
        raise ConfigSecurityError(
            f"Refusing plaintext HTTP to non-loopback host {host!r}. "
            "Use https:// or explicitly set allow_insecure_http=true for trusted LAN endpoints."
        )
    return parsed


def read_secret_file(path: Path) -> str:
    """
    Read a secret token from a regular file owned by the current UID with
    strict permissions (no group/other read/write/exec bits). Refuses symlinks.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ""
    if stat.S_ISLNK(st.st_mode):
        raise ConfigSecurityError(f"Refusing symlink secret file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ConfigSecurityError(f"Secret path is not a regular file: {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ConfigSecurityError(f"Secret file not owned by current user: {path}")
    if st.st_mode & 0o077:
        raise ConfigSecurityError(
            f"Secret file {path} has insecure permissions ({oct(st.st_mode & 0o777)}); run chmod 600."
        )
    return path.read_text(encoding="utf-8").strip()


def load_typesafe_api_key(cfg: dict[str, Any] | None = None) -> tuple[str, str]:
    """
    Return (api_key, source_label) without ever exposing key contents in source_label.
    Checks:
      1. TYPESAFE_API_KEY environment variable
      2. Configured decider.typesafe.key_file (if set)
      3. OMARCHY_CUA_TYPESAFE_KEY_FILE environment variable
      4. ~/.config/omarchy-agent-cua/typesafe-key
    """
    env_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if env_key:
        return env_key, "env:TYPESAFE_API_KEY"

    candidates: list[tuple[Path, str]] = []
    if cfg:
        custom = ((cfg.get("decider") or {}).get("typesafe") or {}).get("key_file") or ""
        if custom.strip():
            candidates.append((Path(custom).expanduser(), "config:key_file"))
    env_path = os.environ.get("OMARCHY_CUA_TYPESAFE_KEY_FILE", "").strip()
    if env_path:
        candidates.append((Path(env_path).expanduser(), "env:OMARCHY_CUA_TYPESAFE_KEY_FILE"))
    candidates.append((DEFAULT_TYPESAFE_KEY_FILE, "file:typesafe-key"))

    for path, label in candidates:
        if path.exists() or path.is_symlink():
            token = read_secret_file(path)
            if token:
                return token, label
    return "", "none"


def load_env_secret(env_var_name: str) -> str:
    if not env_var_name or not ENV_VAR_RE.match(env_var_name):
        return ""
    return os.environ.get(env_var_name, "").strip()


def load_config(path: Path | None = None) -> dict[str, Any]:
    target = path or CONFIG_FILE
    raw: dict[str, Any] = {}
    if target.is_file() and not target.is_symlink():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}
    cfg = deep_merge(DEFAULT_CONFIG, raw)

    # Optional non-secret env overrides
    env_mode = os.environ.get("OMARCHY_CUA_DECIDER", "").strip().lower()
    if env_mode in VALID_DECIDER_MODES:
        cfg["decider"]["mode"] = env_mode
    env_ts_model = os.environ.get("TYPESAFE_MODEL", "").strip()
    if env_ts_model:
        cfg["decider"]["typesafe"]["model"] = env_ts_model
    env_ollama_model = os.environ.get("OMARCHY_CUA_OLLAMA_MODEL", "").strip()
    if env_ollama_model:
        cfg["decider"]["ollama"]["model"] = env_ollama_model
    env_ollama_url = os.environ.get("OLLAMA_HOST", "").strip()
    if env_ollama_url:
        if "://" not in env_ollama_url:
            env_ollama_url = f"http://{env_ollama_url}"
        cfg["decider"]["ollama"]["base_url"] = env_ollama_url
    return cfg


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    target = path or CONFIG_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    # Strip any accidentally injected secret keys before writing
    sanitized = json.loads(json.dumps(cfg))
    for secret_key in ("api_key", "token", "secret", "password", "authorization"):
        sanitized.pop(secret_key, None)
        if isinstance(sanitized.get("decider"), dict):
            sanitized["decider"].pop(secret_key, None)
            for sub in ("typesafe", "ollama", "openai_compat"):
                if isinstance(sanitized["decider"].get(sub), dict):
                    sanitized["decider"][sub].pop(secret_key, None)

    fd, tmp_name = tempfile.mkstemp(prefix=".cfg-", suffix=".tmp", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(sanitized, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target
