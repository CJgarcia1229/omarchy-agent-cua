"""
Privacy-safe atomic telemetry state for the Omarchy bar widget & CLI.

Guarantees:
  - Atomic rename writes with 0600 permissions so Quickshell WatchedFile never
    reads a torn JSON file.
  - NEVER records API keys, typed text, OCR text, URLs, or full window titles.
  - Bounded ring buffer of recent anonymized System-1 decision events.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .config import TELEMETRY_FILE

_LOCK = threading.Lock()
MAX_EVENTS = 16
MAX_LATENCIES = 64
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9._:/ -]+")


def _clean_short(text: str, limit: int = 40) -> str:
    cleaned = _SAFE_LABEL_RE.sub("", str(text or "")).strip()
    return cleaned[:limit]


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "updated_at": round(time.time(), 3),
        "daemon": {
            "online": False,
            "plugin_ready": False,
            "protocol_version": 0,
            "lanes": [],
            "active_sessions": 0,
        },
        "workspaces": [],
        "sandboxes": [],
        "decider": {
            "mode": "hybrid",
            "active_backend": "local-heuristic",
            "active_model": "heuristic-v1",
            "last_latency_ms": 0,
            "avg_latency_ms": 0,
            "p50_latency_ms": 0,
            "total_decisions": 0,
            "bypass_hits": 0,
            "bypass_rate_pct": 0,
            "failovers": 0,
            "backends_available": {},
        },
        "recent_events": [],
        "_latencies": [],
    }


def read_telemetry(path: Path | None = None) -> dict[str, Any]:
    target = path or TELEMETRY_FILE
    if not target.is_file() or target.is_symlink():
        return _default_state()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            merged = _default_state()
            merged.update(data)
            return merged
    except Exception:
        pass
    return _default_state()


def write_telemetry(state: dict[str, Any], path: Path | None = None) -> None:
    target = path or TELEMETRY_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload["updated_at"] = round(time.time(), 3)
    fd, tmp_name = tempfile.mkstemp(prefix=".telemetry-", suffix=".tmp", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def record_decision_event(
    *,
    mode: str,
    backend: str,
    model: str,
    latency_ms: int,
    action: str,
    ok: bool,
    bypassed: bool = False,
    failover: bool = False,
    app_class: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Append a privacy-safe decision event and update rolling latency metrics."""
    with _LOCK:
        st = read_telemetry(path)
        dec = st.setdefault("decider", {})
        lats = list(st.get("_latencies") or [])
        lats.append(max(0, int(latency_ms)))
        if len(lats) > MAX_LATENCIES:
            lats = lats[-MAX_LATENCIES:]
        st["_latencies"] = lats

        sorted_lats = sorted(lats)
        p50 = sorted_lats[len(sorted_lats) // 2] if sorted_lats else 0
        avg = round(sum(lats) / len(lats)) if lats else 0

        total = int(dec.get("total_decisions", 0)) + 1
        bypass_hits = int(dec.get("bypass_hits", 0)) + (1 if bypassed else 0)
        failovers = int(dec.get("failovers", 0)) + (1 if failover else 0)

        dec.update(
            {
                "mode": _clean_short(mode, 24),
                "active_backend": _clean_short(backend, 24),
                "active_model": _clean_short(model, 48),
                "last_latency_ms": max(0, int(latency_ms)),
                "avg_latency_ms": avg,
                "p50_latency_ms": p50,
                "total_decisions": total,
                "bypass_hits": bypass_hits,
                "bypass_rate_pct": round((bypass_hits / total) * 100) if total else 0,
                "failovers": failovers,
            }
        )

        events = list(st.get("recent_events") or [])
        events.insert(
            0,
            {
                "ts": round(time.time(), 1),
                "backend": _clean_short(backend, 20),
                "action": _clean_short(action, 28),
                "app": _clean_short(app_class or "desktop", 24),
                "ms": max(0, int(latency_ms)),
                "ok": bool(ok),
                "fast": bool(bypassed),
            },
        )
        st["recent_events"] = events[:MAX_EVENTS]
        write_telemetry(st, path)
        return st


def update_runtime_snapshot(
    *,
    daemon: dict[str, Any],
    workspaces: list[dict[str, Any]],
    sandboxes: list[dict[str, Any]],
    decider_meta: dict[str, Any] | None = None,
    pool: dict[str, Any] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Refresh live daemon/workspace/sandbox snapshot while preserving rolling metrics."""
    with _LOCK:
        st = read_telemetry(path)
        st["daemon"] = daemon
        st["workspaces"] = workspaces[:16]
        st["sandboxes"] = sandboxes[:16]
        if pool is not None:
            st["pool"] = pool  # idle pre-booted sandboxes: reported apart from active agents
        if decider_meta:
            dec = st.setdefault("decider", {})
            dec.update(decider_meta)
        write_telemetry(st, path)
        return st
