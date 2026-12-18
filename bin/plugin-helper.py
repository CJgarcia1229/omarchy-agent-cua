#!/usr/bin/env python3
"""
Hardened JSON IPC helper invoked by the Omarchy shell plugin (BarWidget.qml).

Security properties:
  - Invoked strictly via explicit argv lists (zero shell interpolation).
  - Bounded stdin (<= 64 KiB) with strict command allowlist.
  - Never returns API keys, raw environment variables, or arbitrary files.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.config import VALID_DECIDER_MODES, load_config, save_config
from engine.decision_models import DecisionRouter
from engine.telemetry import read_telemetry
from engine.workspace_mgr import (
    close_agent_workspace,
    destroy_sandbox,
    emergency_stop_all,
    peek_agent_workspace,
    publish_telemetry_snapshot,
    reap_sessions,
    restart_main_daemon,
)

MAX_STDIN_BYTES = 65_536


def _snapshot() -> dict[str, Any]:
    router = DecisionRouter()
    publish_telemetry_snapshot(router)
    snap = read_telemetry()
    snap["ok"] = True
    return snap


def handle_command(req: dict[str, Any]) -> dict[str, Any]:
    cmd = str(req.get("cmd") or "").strip()

    if cmd == "status":
        return _snapshot()

    if cmd == "set-decider":
        mode = str(req.get("mode") or "").strip().lower()
        if mode not in VALID_DECIDER_MODES:
            return {"ok": False, "error": f"Unsupported decider mode: {mode}"}
        cfg = load_config()
        cfg["decider"]["mode"] = mode
        save_config(cfg)
        snap = _snapshot()
        snap["message"] = f"Decision model set to {mode}"
        return snap

    if cmd == "toggle-bypass":
        cfg = load_config()
        cur = bool(cfg["decider"].get("heuristic_bypass", True))
        cfg["decider"]["heuristic_bypass"] = not cur
        save_config(cfg)
        snap = _snapshot()
        snap["message"] = f"Fast-bypass {'enabled' if not cur else 'disabled'}"
        return snap

    if cmd == "ping-decider":
        router = DecisionRouter()
        res = router.ping()
        snap = _snapshot()
        snap["ping"] = res
        snap["ok"] = bool(res.get("ok"))
        if not res.get("ok"):
            snap["error"] = str(res.get("error") or "Ping failed")
        return snap

    if cmd == "peek-workspace":
        ws = str(req.get("workspace") or "")
        peek_agent_workspace(ws)
        return {"ok": True, "workspace": ws}

    if cmd == "close-workspace":
        slot = str(req.get("slot") or "")
        close_agent_workspace(slot)
        return _snapshot()

    if cmd == "destroy-sandbox":
        name = str(req.get("name") or "")
        destroy_sandbox(name)
        return _snapshot()

    if cmd == "reap-lanes":
        reap_sessions()
        return _snapshot()

    if cmd == "restart-daemon":
        ok = restart_main_daemon()
        snap = _snapshot()
        snap["ok"] = ok
        if not ok:
            snap["error"] = "Failed to restart cua-driver.service"
        return snap

    if cmd == "stop-all":
        res = emergency_stop_all()
        snap = _snapshot()
        snap["stopped"] = res
        return snap

    return {"ok": False, "error": f"Unknown command: {cmd}"}


def main() -> int:
    try:
        if len(sys.argv) >= 2 and sys.argv[1] == "status":
            print(json.dumps(_snapshot(), separators=(",", ":")))
            return 0

        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw.encode("utf-8")) > MAX_STDIN_BYTES:
            print(json.dumps({"ok": False, "error": "Request payload too large"}))
            return 1
        req = json.loads(raw) if raw.strip() else {"cmd": "status"}
        if not isinstance(req, dict):
            print(json.dumps({"ok": False, "error": "Request must be a JSON object"}))
            return 1
        out = handle_command(req)
        print(json.dumps(out, separators=(",", ":")))
        return 0 if out.get("ok", True) else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)[:220]}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
