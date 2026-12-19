"""
Isolated multi-agent MCP bridge for omarchy-agent-cua.

Wraps cua-driver's native MCP tools with strict non-disruption guardrails:
  - Hard-blocks foreground takeover (bring_to_front, escalate_session,
    delivery_mode="foreground") on the user's main Hyprland desktop.
  - Intercepts bare launch_app into silent Hyprland named workspaces
    (`name:cua-<slot>`), never shifting active focus or workspace layout.
  - Auto-assigns unique per-connection session & cursor_id, retries on 2-lane
    contention, and releases owned sessions cleanly on disconnect.
  - Transparently routes `sandbox` / `backend` ("wayland" | "x11") calls to
    Tier-2 private GPU-accelerated nested Hyprland sandboxes.
  - Exposes omega-juiced System-1 tools (`cua_act`, `cua_locate`, `cua_verify`,
    `cua_decider_status`, `cua_decider_set`) powered by pluggable decision models.
"""

from __future__ import annotations

import atexit
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .config import VALID_DECIDER_MODES, load_config, sanitize_slug, save_config, validate_endpoint_url
from . import realwork
from .cua_loop import SystemOneEngine
from .decision_models import DecisionRouter, run_decider_benchmark
from .gate import FileGate, GateTimeout
from .trace_memory import (
    DEFAULT_STORE_FILE,
    MemoryStore,
    MuscleMemoryController,
    VALID_MEMORY_MODES,
    build_desktop_identity,
    is_valid_recipe_id,
)
from .workspace_mgr import (
    CUA_BIN,
    MAIN_SOCKET,
    close_agent_workspace,
    collect_status,
    create_sandbox,
    destroy_sandbox,
    ensure_main_daemon,
    ensure_x11_daemon,
    focus_sandbox_workspace,
    get_pool,
    hydrate_desktop_env,
    launch_isolated_app,
    load_sandbox,
    publish_telemetry_snapshot,
    reap_sessions,
    request_telemetry_publish,
    sandbox_env,
    set_driver_call,
    start_pool,
    stop_pool,
)

# Replay cache default. Validated live (docs/MEMORY.md, benchmarks/memory_live.json): replay is correct and falls back
# safely, but it is NOT clearly faster than the normal loop (equal or slower on desktop apps, ~15-20% / ~50 ms faster on
# a sandboxed browser form) and it can only record accessibility/CDP-addressable apps. Opt in per call with memory="auto".
DEFAULT_MEMORY_MODE = "off"

BLOCKED_MAIN_TOOLS = {"bring_to_front", "escalate_session"}
SANDBOX_FOREGROUND_INPUT_TOOLS = {
    "click",
    "double_click",
    "right_click",
    "mouse_drag",
    "drag",
    "mouse_button_down",
    "mouse_button_up",
    "move_cursor",
    "scroll",
    "type_text",
    "press_key",
    "hotkey",
    "run_steps",
}


_CONTENTION_WORDS = ("lane", "busy", "reserved", "capacity", "lease")
_NON_IDEMPOTENT_TOOLS = SANDBOX_FOREGROUND_INPUT_TOOLS | {"browser_click", "browser_type", "browser_pointer", "browser_select", "invoke_menu", "launch_app"}


def _should_retry_contention(name: str, result: dict[str, Any]) -> bool:
    """
    Retry a failed driver call only when it is provably a lane/lease contention rejection that happened
    BEFORE anything ran. Input tools may already have acted, so a keyword in free text (an element label, an app
    message) is not enough:
      - run_steps: only when the driver reports `executed == 0` explicitly (and the failure reads as contention);
      - other input tools: only when the machine-readable `code` names contention;
      - read-only / idempotent tools: contention keywords in the error text.
    """
    sc = result.get("structuredContent") if isinstance(result.get("structuredContent"), dict) else {}
    text = " ".join(c.get("text", "") for c in (result.get("content") or []) if c.get("type") == "text").lower()
    code = str(sc.get("code") or "").lower()
    code_hit = any(w in code for w in _CONTENTION_WORDS)
    text_hit = any(w in text for w in _CONTENTION_WORDS)
    if name == "run_steps":
        return sc.get("executed") == 0 and (code_hit or text_hit)
    if name in _NON_IDEMPOTENT_TOOLS:
        return code_hit
    return code_hit or text_hit


def _text_result(obj: Any, *, is_error: bool = False, extra_content: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    text = obj if isinstance(obj, str) else json.dumps(obj, indent=2)
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if extra_content:
        content.extend(extra_content)
    res: dict[str, Any] = {"content": content, "isError": is_error}
    if isinstance(obj, dict):
        res["structuredContent"] = obj
    return res


class McpChild:
    """Thread-safe newline-delimited JSON-RPC client to a cua-driver mcp --socket process."""

    def __init__(self, socket_path: str, env: dict[str, str], client_init_params: dict[str, Any] | None = None):
        self.socket_path = socket_path
        self.env = env
        self.client_init_params = client_init_params or {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "omarchy-agent-cua", "version": "1.0.0"},
        }
        self._lock = threading.Lock()
        self._next_id = 1
        self._proc: subprocess.Popen[str] | None = None
        self.init_result: dict[str, Any] | None = None

    def _start(self) -> None:
        self._stop_unlocked()
        self._proc = subprocess.Popen(
            [CUA_BIN, "mcp", "--socket", self.socket_path],
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        resp = self._rpc_unlocked("initialize", self.client_init_params)
        self.init_result = resp.get("result", {})
        self._notify_unlocked("notifications/initialized", {})

    def prewarm(self) -> threading.Thread:
        """Spawn and initialize the driver child in the background, overlapping other startup work."""

        def run() -> None:
            try:
                with self._lock:
                    if self._proc is None or self._proc.poll() is not None:
                        self._start()
            except Exception:
                pass

        t = threading.Thread(target=run, name="mcp-child-prewarm", daemon=True)
        t.start()
        return t

    def _stop_unlocked(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def close(self) -> None:
        with self._lock:
            self._stop_unlocked()

    def _notify_unlocked(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

    def _rpc_unlocked(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        assert self._proc and self._proc.stdin and self._proc.stdout
        req_id = self._next_id
        self._next_id += 1
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            req["params"] = params
        self._proc.stdin.write(json.dumps(req) + "\n")
        self._proc.stdin.flush()
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise EOFError(f"cua-driver mcp exited unexpectedly (socket={self.socket_path})")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == req_id:
                return msg

    def request(self, method: str, params: dict[str, Any] | None = None, retry_reconnect: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            try:
                return self._rpc_unlocked(method, params)
            except (EOFError, BrokenPipeError):
                if not retry_reconnect:
                    raise
                self._start()
                return self._rpc_unlocked(method, params)


def _build_custom_tool_schemas() -> list[dict[str, Any]]:
    decider_enum = list(VALID_DECIDER_MODES)
    return [
        {
            "name": "cua_status",
            "description": "Inspect CUA daemon health, Hyprland lanes, isolated agent workspaces, Tier-2 sandboxes, and pluggable decision model status.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "cua_launch_app",
            "description": "Silently launch a desktop app onto an isolated Tier-1 named workspace (name:cua-<slot>) or inside a Tier-2 GPU nested Hyprland sandbox without stealing focus or shifting user workspaces.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "Executable name, command, or .desktop app name."},
                    "slot": {"type": "string", "description": "Optional workspace slot slug (Tier 1)."},
                    "sandbox": {"type": "string", "description": "Optional Tier-2 sandbox name (auto-created if absent)."},
                    "workspace": {"type": "string", "description": "Optional workspace inside the sandbox (default '1')."},
                    "wait_sec": {"type": "number", "description": "Seconds to wait for window creation (default 8)."},
                    "env": {"type": "object", "description": "Per-launch environment for this app only (for example a clean HOME / XDG_* dir, GDK_BACKEND=x11, TMPDIR).", "additionalProperties": {"type": "string"}},
                },
                "required": ["app"],
            },
        },
        {
            "name": "cua_launch_browser",
            "description": "Launch a clean, driver-owned isolated Chromium/Chrome instance with CDP ready (optionally inside a Tier-2 sandbox) and return {pid, window_id, target_id, tab_id} in one call without touching the user's browser profile or active workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sandbox": {"type": "string", "description": "Optional Tier-2 sandbox slug (recommended; auto-created if absent)."},
                    "url": {"type": "string", "description": "Optional URL (http:// or https://) to open immediately."},
                    "profile_name": {"type": "string", "description": "Optional named reusable isolated profile (defaults to throwaway isolated_new)."},
                    "session": {"type": "string", "description": "Optional named agent cursor/session label for multi-agent color-coded tracking."},
                    "show_cursor": {"type": "boolean", "description": "Enable animated glowing agent cursor overlay inside the sandbox."},
                },
            },
        },
        {
            "name": "cua_close_workspace",
            "description": "Close all windows on an isolated Tier-1 agent workspace (name:cua-<slot>).",
            "inputSchema": {
                "type": "object",
                "properties": {"slot": {"type": "string", "description": "Slot or workspace name to close."}},
                "required": ["slot"],
            },
        },
        {
            "name": "cua_sandbox_create",
            "description": "Create or reuse a Tier-2 GPU-accelerated nested Hyprland sandbox (HEADLESS-1 60Hz, private D-Bus/AT-SPI/XWayland, private Wayland + X11 cua-driver daemons) for Qt6 typing, Electron, Chromium, XWayland, or >2 concurrent agents.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Unique sandbox slug."},
                    "width": {"type": "integer", "description": "Virtual display width (default 1280)."},
                    "height": {"type": "integer", "description": "Virtual display height (default 800)."},
                    "show_cursor": {"type": "boolean", "description": "Show visible agent cursor overlay inside the sandbox (default false for max speed)."},
                },
                "required": ["name"],
            },
        },
        {
            "name": "cua_sandbox_destroy",
            "description": "Terminate a Tier-2 nested Hyprland sandbox and clean up its daemons and runtime files.",
            "inputSchema": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Sandbox slug to destroy."}},
                "required": ["name"],
            },
        },
        {
            "name": "cua_sandbox_focus_workspace",
            "description": "Switch the active workspace INSIDE a Tier-2 sandbox (never touches the user's host desktop).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sandbox": {"type": "string"},
                    "workspace": {"type": "string"},
                },
                "required": ["sandbox", "workspace"],
            },
        },
        {
            "name": "cua_decider_status",
            "description": "Inspect the pluggable System-1 decision model router (hybrid / typesafe-jev / ollama / openai-compat / local-heuristic), backend availability, latency stats, and optional live ping or benchmark.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "ping": {"type": "boolean", "description": "Run a live latency health check against the active backend."},
                    "backend": {"type": "string", "enum": decider_enum, "description": "Optional specific backend to ping."},
                    "benchmark": {"type": "boolean", "description": "Run the 8-case System-1 comparison benchmark across available backends."},
                },
            },
        },
        {
            "name": "cua_decider_set",
            "description": "Switch the active System-1 decision model backend live (hybrid, typesafe-jev, ollama, openai-compat, or local-heuristic) and optionally configure model or endpoint URL.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": decider_enum},
                    "primary": {"type": "string", "description": "Primary neural backend when mode=hybrid (auto | typesafe-jev | ollama | openai-compat)."},
                    "model": {"type": "string", "description": "Optional model name for the selected backend."},
                    "base_url": {"type": "string", "description": "Optional base URL for ollama or openai-compat."},
                    "heuristic_bypass": {"type": "boolean", "description": "Enable <1ms local-heuristic fast-bypass in hybrid mode."},
                },
                "required": ["mode"],
            },
        },
        {
            "name": "cua_act",
            "description": "Fast System-1 multi-step GUI executor powered by the active pluggable decision model + AT-SPI/CDP/adaptive dark-mode OCR. Completes multi-step clicks, tabs, toggles, and form typing in one call and returns a final screenshot. `status` is `completed` only when an observation taken after the final action confirms the result; otherwise it is `unconfirmed` (actions ran, no confirming change seen), `error_indicated` (the UI shows a new error), `escalate_system2`, `action_error` or `max_steps_reached`.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Clear goal or ordered steps to complete in the target window/tab."},
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "sandbox": {"type": "string"},
                    "backend": {"type": "string", "enum": ["wayland", "x11"]},
                    "session": {"type": "string", "description": "Optional named agent cursor/session label for multi-agent color-coded tracking."},
                    "decider": {"type": "string", "enum": decider_enum, "description": "Optional per-call decision model override."},
                    "text_inputs": {"type": "object", "description": "Exact strings to type into fields (key -> value)."},
                    "max_steps": {"type": "integer", "description": "Max System-1 steps (default 8, max 20)."},
                    "use_ocr": {"type": "string", "enum": ["auto", "always", "never"]},
                    "min_confidence": {"type": "number"},
                    "done_threshold": {"type": "number"},
                    "return_final_screenshot": {"type": "boolean"},
                    "watch_dir": {
                        "description": "Directory (or list) to watch: the result lists files created / modified / deleted under it during the call (files_changed).",
                        "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    },
                    "dismiss_overlays": {"type": "boolean", "description": "Before the goal, close ONE unambiguous consent / promo banner (never an accept button). Default false."},
                    "hover_before_click": {"type": "string", "enum": ["auto", "true", "false"], "description": "Hover OCR / pixel targets before clicking, in sandboxes only (toolkits that ignore a click on an unseen widget). Default auto."},
                    "track_windows": {"type": "boolean", "description": "Report windows of the app that opened or closed during the call (dialogs, popups). Default true."},
                    "memory": {
                        "type": "string",
                        "enum": list(VALID_MEMORY_MODES),
                        "description": "Muscle-memory replay cache mode: off (default), auto, record-only, or replay-only.",
                    },
                    "allow_destructive_replay": {
                        "type": "boolean",
                        "description": "Explicitly opt in to auto-replaying goals containing destructive verbs (default false).",
                    },
                },
                "required": ["goal"],
            },
        },
        {
            "name": "cua_wait_for",
            "description": (
                "Wait, without spending agent turns, until ALL given conditions hold in a window or browser tab: text_appears / "
                "text_disappears (string or list; OCR is used when the accessibility tree does not carry the text), element_enabled "
                "(a control by label), window_title / window_title_gone (a window of the app opening or closing, e.g. a dialog), "
                "file_exists, file_stable (a file that exists and stopped growing: a render, export or download finished). Polls "
                "locally with backoff. Returns status satisfied | timeout | error, the per-condition result and what was last seen. "
                "A timeout is a normal result, not an error."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text_appears": {"description": "Text (or list of texts) that must be visible.", "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                    "text_disappears": {"description": "Text (or list) that must no longer be visible (for example 'Rendering').", "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                    "element_enabled": {"type": "string", "description": "Label of a control that must exist and be enabled."},
                    "window_title": {"type": "string", "description": "Substring of a window title that must exist (all windows, or only pid's)."},
                    "window_title_gone": {"type": "string", "description": "Substring of a window title that must no longer exist."},
                    "file_exists": {"type": "string", "description": "Path that must exist."},
                    "file_stable": {"type": "string", "description": "Path that must exist, be non-empty and not change size for stable_ms."},
                    "stable_ms": {"type": "integer", "description": "How long file_stable must hold (default 1500)."},
                    "timeout_ms": {"type": "integer", "description": "Give up after this long (default 30000, max 600000)."},
                    "poll_ms": {"type": "integer", "description": "Initial poll interval (default 400, backs off to 2000)."},
                    "use_ocr": {"type": "string", "enum": ["auto", "always", "never"], "description": "Read text from pixels when the tree lacks it (default auto)."},
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "sandbox": {"type": "string"},
                    "backend": {"type": "string", "enum": ["wayland", "x11"]},
                },
            },
        },
        {
            "name": "cua_files_changed",
            "description": (
                "Which files did a task create, change or delete under a directory? Call with {directory} to take a snapshot "
                "(returns a token), then with {directory, token} after the task for created / modified / deleted files, sizes and "
                "which ones are still growing. cua_act does the same in one call with watch_dir."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Directory to watch (searched recursively, up to 5000 files)."},
                    "token": {"type": "string", "description": "Token from the snapshot call; omit to take a snapshot."},
                    "since_s": {"type": "number", "description": "Alternative to a token: report files modified in the last N seconds."},
                },
                "required": ["directory"],
            },
        },
        {
            "name": "cua_read_text",
            "description": (
                "Read the text visible in a window (or one region of it) with upscaled, multi-contrast OCR: display read-outs, small "
                "or low-contrast text, custom-drawn UIs. Returns text, line boxes in screenshot pixels, and OCR confidence. For a "
                "browser tab (target_id + tab_id) returns the text of the semantic page state."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "sandbox": {"type": "string"},
                    "backend": {"type": "string", "enum": ["wayland", "x11"]},
                    "region": {
                        "type": "object",
                        "description": "Optional {x, y, width, height} in window screenshot pixels.",
                        "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "width": {"type": "number"}, "height": {"type": "number"}},
                    },
                    "scale": {"type": "number", "description": "Upscale factor before OCR (default 2.5, max 4)."},
                    "contains": {"type": "string", "description": "Optional text to look for; adds found: true/false to the result."},
                },
            },
        },
        {
            "name": "cua_file_dialog",
            "description": (
                "Fill in a native open / save / export file dialog that is already open: types the absolute path into its location "
                "or file-name field and confirms with Return, then checks that the dialog closed (and, for mode=save, that the "
                "file exists). Keyboard only; works on dialogs whose fields are off-screen or not readable by OCR."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer", "description": "Process id of the app that opened the dialog."},
                    "path": {"type": "string", "description": "Absolute path to open, or to save to."},
                    "mode": {"type": "string", "enum": ["open", "save"], "description": "save also requires the file to exist afterwards (default open)."},
                    "dialog_window_id": {"type": "integer", "description": "Optional; default: the app's window titled like a file chooser."},
                    "expect_file": {"type": "string", "description": "Optional file that must exist afterwards (default: path when mode=save)."},
                    "wait_ms": {"type": "integer", "description": "How long to wait for the dialog window to exist (default 6000)."},
                    "strategy": {"type": "string", "enum": ["direct", "name_first"], "description": "direct (default): Ctrl+L (open mode only), path and Return in one typing step. name_first: for dialogs whose path completer pops up and then refuses input (Qt file dialogs): file name first, directory typed in front of it, Return as a key."},
                    "settle_ms": {"type": "integer", "description": "Pause after the dialog appears so it can take keyboard focus (default 900)."},
                    "sandbox": {"type": "string"},
                    "backend": {"type": "string", "enum": ["wayland", "x11"]},
                },
                "required": ["pid", "path"],
            },
        },
        {
            "name": "cua_memory_list",
            "description": "List learned muscle-memory replay recipes and aggregate hit/time-saved statistics.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "app_id": {"type": "string", "description": "Optional app_id filter."},
                    "include_quarantined": {"type": "boolean", "description": "Include quarantined recipes (default true)."},
                    "limit": {"type": "integer", "description": "Max recipes to return (default 100)."},
                },
            },
        },
        {
            "name": "cua_memory_inspect",
            "description": "Inspect a single learned muscle-memory recipe in detail (template, semantic steps, post-conditions, counters).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "recipe_id": {"type": "string", "description": "Recipe ID from cua_memory_list."},
                },
                "required": ["recipe_id"],
            },
        },
        {
            "name": "cua_memory_forget",
            "description": "Delete a single learned muscle-memory recipe by recipe_id (or by matching goal + app_id).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "recipe_id": {"type": "string", "description": "Recipe ID to forget."},
                    "goal": {"type": "string", "description": "Optional goal to match if recipe_id is omitted."},
                    "app_id": {"type": "string", "description": "Optional desktop app_id when forgetting by goal."},
                },
            },
        },
        {
            "name": "cua_memory_clear",
            "description": "Clear learned muscle-memory recipes (all, by app_id, or quarantined_only).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "app_id": {"type": "string", "description": "Optional app_id filter."},
                    "quarantined_only": {"type": "boolean", "description": "Only remove quarantined recipes (default false)."},
                },
            },
        },
        {
            "name": "cua_locate",
            "description": "Locate a UI control in 1 fast System-1 call via AT-SPI, Browser CDP, or adaptive dark-mode OCR.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "sandbox": {"type": "string"},
                    "backend": {"type": "string", "enum": ["wayland", "x11"]},
                    "decider": {"type": "string", "enum": decider_enum},
                    "use_ocr": {"type": "string", "enum": ["auto", "always", "never"]},
                },
                "required": ["target"],
            },
        },
        {
            "name": "cua_verify",
            "description": "Verify a UI state condition in 1 fast System-1 Noul call with calibrated confidence.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "condition": {"type": "string"},
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "sandbox": {"type": "string"},
                    "backend": {"type": "string", "enum": ["wayland", "x11"]},
                    "decider": {"type": "string", "enum": decider_enum},
                    "use_ocr": {"type": "string", "enum": ["auto", "always", "never"]},
                    "return_screenshot": {"type": "boolean"},
                },
                "required": ["condition"],
            },
        },
    ]


class BridgeServer:
    # Class-level defaults keep lightly-constructed servers (tests) working: no gate means no queueing.
    _act_gate: FileGate | None = None
    _seat_gate: FileGate | None = None
    _queue_timeout: float = 120.0
    pool: Any = None

    def __init__(self, extra_alias_prefix: str = ""):
        hydrate_desktop_env()
        tag = f"{os.getpid()}-{secrets.token_hex(2)}"
        self.default_session = f"agent-{tag}"
        self.default_cursor = f"cursor-{tag}"
        self.default_slot = f"s-{tag}"
        self.extra_alias_prefix = (extra_alias_prefix or "").strip().lower()
        self.owned_main_sessions: set[str] = set()
        self.tool_props: dict[str, set[str]] = {}
        self.cached_tools: list[dict[str, Any]] | None = None
        self.client_init_params: dict[str, Any] | None = None

        ensure_main_daemon()
        main_env = os.environ.copy()
        main_env["CUA_DRIVER_RS_ENABLE_WAYLAND"] = "1"
        main_env["CUA_DRIVER_FAST_PATH"] = "on"
        self.main_child = McpChild(str(MAIN_SOCKET), main_env)
        self.main_child.prewarm()  # overlaps with router/engine/memory construction below
        self.sandbox_children: dict[tuple[str, str], McpChild] = {}
        self.router = DecisionRouter()
        self.engine = SystemOneEngine(self.router)
        try:
            self.memory_store = MemoryStore()
        except Exception:
            self.memory_store = MemoryStore(DEFAULT_STORE_FILE)
        self.memory = MuscleMemoryController(self.memory_store, default_mode=DEFAULT_MEMORY_MODE)
        self._cleaned = False
        ccfg = load_config().get("concurrency") or {}
        def _env_num(name: str, default: float) -> float:
            try:
                return float(os.environ[name])
            except (KeyError, ValueError):
                return default

        self._act_gate = FileGate("act", int(_env_num("OMARCHY_CUA_MAX_ACTS", float(ccfg.get("max_active_acts", 8)))))
        # Tier-1 agents share the main desktop's input seats: more agents than seats must queue.
        self._seat_gate = FileGate("seat", int(ccfg.get("tier1_seats", 2)))
        self._queue_timeout = _env_num("OMARCHY_CUA_QUEUE_TIMEOUT_SEC", float(ccfg.get("queue_timeout_sec", 120.0)))
        # Internal driver calls (window lookup, reaping) reuse the persistent main connection.
        set_driver_call(self._driver_call)
        self.pool = start_pool()

        # Build alias lookup map if an optional prefix was requested via CLI/env
        self._alias_to_canonical: dict[str, str] = {}
        if self.extra_alias_prefix:
            p = self.extra_alias_prefix
            self._alias_to_canonical = {
                f"{p}_cua_status": "cua_status",
                f"{p}_launch_app": "cua_launch_app",
                f"{p}_close_workspace": "cua_close_workspace",
                f"{p}_sandbox_create": "cua_sandbox_create",
                f"{p}_sandbox_destroy": "cua_sandbox_destroy",
                f"{p}_sandbox_focus_workspace": "cua_sandbox_focus_workspace",
                f"{p}_jev_status": "cua_decider_status",
                f"{p}_jev_act": "cua_act",
                f"{p}_jev_locate": "cua_locate",
                f"{p}_jev_verify": "cua_verify",
            }

    def _driver_call(self, tool: str, payload: dict[str, Any]) -> Any:
        """`cua-driver call` equivalent over the already-open main connection."""
        resp = self.main_child.request("tools/call", {"name": tool, "arguments": payload or {}})
        result = resp.get("result") or {}
        if result.get("isError"):
            txt = " ".join(c.get("text", "") for c in (result.get("content") or []) if c.get("type") == "text")
            raise RuntimeError(f"{tool} failed: {txt[:200]}")
        sc = result.get("structuredContent")
        if isinstance(sc, dict):
            return sc
        for c in result.get("content") or []:
            if c.get("type") == "text":
                try:
                    return json.loads(c.get("text", ""))
                except json.JSONDecodeError:
                    break
        return {}

    def _window_lookup(self, pid: int, sandbox: str | None, backend: str) -> Any:
        args: dict[str, Any] = {}
        if sandbox:
            args["sandbox"] = sandbox
            args["backend"] = backend
        lw = self._call_native("list_windows", args)
        for w in (lw.get("structuredContent") or {}).get("windows") or []:
            if int(w.get("pid") or -1) == int(pid):
                return w.get("window_id")
        return None

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        try:
            stop_pool()  # destroys every idle pooled sandbox this bridge booted
        except Exception:
            pass
        for sess in list(self.owned_main_sessions):
            try:
                self.main_child.request("tools/call", {"name": "end_session", "arguments": {"session": sess}}, retry_reconnect=False)
            except Exception:
                pass
        self.main_child.close()
        for child in self.sandbox_children.values():
            child.close()
        self.sandbox_children.clear()
        try:
            publish_telemetry_snapshot(self.router)
        except Exception:
            pass

    def _get_sandbox_child(self, sandbox_name: str, backend: str = "wayland") -> McpChild:
        backend = (backend or "wayland").lower()
        key = (sandbox_name, backend)
        existing = self.sandbox_children.get(key)
        if existing is not None:
            return existing
        meta = load_sandbox(sandbox_name)
        if not meta:
            raise RuntimeError(f"Sandbox '{sandbox_name}' is not running; call cua_sandbox_create first.")
        if backend == "x11":
            meta = ensure_x11_daemon(sandbox_name)  # started lazily on first x11 use
        sock = meta.get("x11_socket") if backend == "x11" else meta.get("wl_socket")
        if not sock:
            raise RuntimeError(f"Sandbox '{sandbox_name}' does not have a '{backend}' cua-driver socket.")
        child = McpChild(str(sock), sandbox_env(meta, backend), self.client_init_params)
        self.sandbox_children[key] = child
        return child

    @contextmanager
    def _act_slots(self, args: dict[str, Any]) -> Iterator[int]:
        """Queue for the machine-wide act slot (and a hardware seat for Tier-1); yields ms spent queued."""
        if self._act_gate is None:
            yield 0
            return
        with self._act_gate.slot(timeout=self._queue_timeout) as q1:
            if self._seat_gate is not None and not args.get("sandbox"):
                with self._seat_gate.slot(timeout=self._queue_timeout) as q2:
                    yield q1 + q2
            else:
                yield q1

    def _prewarm_sandbox_child(self, sandbox_name: str) -> None:
        """Start the sandbox's driver connection in the background so the first call finds it open."""
        try:
            self._get_sandbox_child(sandbox_name, "wayland").prewarm()
        except Exception:
            pass

    def _handle_tools_list(self) -> dict[str, Any]:
        if self.cached_tools is not None:
            return {"tools": self.cached_tools}
        resp = self.main_child.request("tools/list", {})
        native_tools = list((resp.get("result") or {}).get("tools") or [])
        augmented: list[dict[str, Any]] = []
        for t in native_tools:
            t_copy = json.loads(json.dumps(t))
            schema = t_copy.setdefault("inputSchema", {"type": "object", "properties": {}})
            props = schema.setdefault("properties", {})
            self.tool_props[t_copy["name"]] = set(props.keys())
            props.setdefault("sandbox", {"type": "string", "description": "Optional Tier-2 sandbox slug."})
            props.setdefault("backend", {"type": "string", "enum": ["wayland", "x11"], "description": "Sandbox backend."})
            augmented.append(t_copy)

        custom = _build_custom_tool_schemas()
        augmented.extend(custom)

        if self._alias_to_canonical:
            by_name = {t["name"]: t for t in custom}
            for alias, canonical in self._alias_to_canonical.items():
                if canonical in by_name:
                    cloned = json.loads(json.dumps(by_name[canonical]))
                    cloned["name"] = alias
                    augmented.append(cloned)

        self.cached_tools = augmented
        return {"tools": augmented}

    @classmethod
    def _sanitize_run_steps(
        cls,
        raw_steps: Any,
        *,
        is_sandbox: bool,
    ) -> tuple[list[Any] | None, dict[str, Any] | None]:
        """
        Inspect and normalize every nested step inside `run_steps` (supporting
        both `{tool, args}` and `{<tool>: args}` shorthand forms):
          - Main desktop (`is_sandbox=False`): reject BLOCKED_MAIN_TOOLS and
            `delivery_mode='foreground'`, force `delivery_mode='background'` on
            all input tools, and force `foreground_fallback=False`.
          - Sandbox (`is_sandbox=True`): default `delivery_mode='foreground'`
            on every nested input step when not explicitly specified.
        Returns `(sanitized_steps, error_result)` where `error_result` is non-None
        if a main-desktop guardrail blocked the call.
        """
        if not isinstance(raw_steps, list):
            return raw_steps, None

        meta_keys = {"expect", "wait_for", "timeout_ms", "delay_ms"}
        out_steps: list[Any] = []
        for item in raw_steps:
            if not isinstance(item, dict):
                out_steps.append(item)
                continue
            step_copy = json.loads(json.dumps(item))

            # Identify canonical {tool, args} or shorthand {<tool>: args}
            step_tool = ""
            step_args: dict[str, Any] | None = None
            shorthand_key: str | None = None
            if "tool" in step_copy:
                step_tool = str(step_copy.get("tool") or "").strip()
                if isinstance(step_copy.get("args"), dict):
                    step_args = step_copy["args"]
                else:
                    step_args = {}
                    step_copy["args"] = step_args
            else:
                for k, v in step_copy.items():
                    if k not in meta_keys and isinstance(v, dict):
                        step_tool = str(k).strip()
                        step_args = v
                        shorthand_key = k
                        break

            if not step_tool:
                out_steps.append(step_copy)
                continue

            if not is_sandbox:
                if step_tool in BLOCKED_MAIN_TOOLS:
                    return None, _text_result(
                        {
                            "error": f"Blocked `{step_tool}` inside `run_steps` on the main desktop to avoid disturbing the user's active window/focus.",
                            "hint": "Use Tier-1 background tools on a silent workspace (`cua_launch_app`), or create a Tier-2 sandbox (`cua_sandbox_create`) for full foreground interaction.",
                        },
                        is_error=True,
                    )
                if isinstance(step_args, dict) and step_args.get("delivery_mode") == "foreground":
                    return None, _text_result(
                        {
                            "error": "Blocked `delivery_mode='foreground'` inside `run_steps` on the main desktop to protect the user's physical cursor and keyboard.",
                            "hint": "Use default background mode on Tier 1, or pass `sandbox` for isolated foreground input inside a Tier-2 sandbox.",
                        },
                        is_error=True,
                    )
                if isinstance(step_args, dict):
                    if step_tool in SANDBOX_FOREGROUND_INPUT_TOOLS:
                        step_args["delivery_mode"] = "background"
                    if "foreground_fallback" in step_args:
                        step_args["foreground_fallback"] = False
            else:
                if isinstance(step_args, dict) and step_tool in SANDBOX_FOREGROUND_INPUT_TOOLS and "delivery_mode" not in step_args:
                    step_args["delivery_mode"] = "foreground"

            # Recursively check nested run_steps if present
            if step_tool == "run_steps" and isinstance(step_args, dict) and "steps" in step_args:
                nested, nested_err = cls._sanitize_run_steps(step_args.get("steps"), is_sandbox=is_sandbox)
                if nested_err is not None:
                    return None, nested_err
                step_args["steps"] = nested

            if shorthand_key is not None and isinstance(step_args, dict):
                step_copy[shorthand_key] = step_args
            out_steps.append(step_copy)
        return out_steps, None

    def _call_native(self, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        res = self._call_native_once(name, raw_args)
        # A pointer / scroll call is refused BEFORE acting when the window was never read; read it once and repeat the call.
        if (
            res.get("isError")
            and name in ("scroll", "click", "double_click", "right_click", "drag", "mouse_drag")
            and raw_args.get("pid")
            and raw_args.get("window_id")
            and "screenshot_context_missing" in json.dumps(res.get("structuredContent") or res.get("content") or "")
        ):
            prep = {k: raw_args[k] for k in ("sandbox", "backend", "pid", "window_id", "session") if raw_args.get(k) is not None}
            self._call_native_once("get_window_state", {**prep, "include_accessibility_tree": False, "include_screenshot": True})
            res = self._call_native_once(name, raw_args)
        return res

    def _call_native_once(self, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        args = dict(raw_args or {})
        sandbox = args.pop("sandbox", None)
        if isinstance(sandbox, str) and sandbox:
            sandbox = sanitize_slug(sandbox, "sb")
        backend = args.pop("backend", "wayland")

        if sandbox:
            if not self.tool_props:
                self._handle_tools_list()
            accepted_sb = self.tool_props.get(name, set())
            if "session" in accepted_sb and not args.get("session"):
                args["session"] = self.default_session
            if name in SANDBOX_FOREGROUND_INPUT_TOOLS and "delivery_mode" not in args:
                if "delivery_mode" in accepted_sb or name in (
                    "click",
                    "type_text",
                    "press_key",
                    "hotkey",
                    "right_click",
                    "double_click",
                    "scroll",
                    "drag",
                    "mouse_drag",
                    "run_steps",
                ):
                    args["delivery_mode"] = "foreground"
            if name == "run_steps" and "steps" in args:
                san_steps, _ = self._sanitize_run_steps(args.get("steps"), is_sandbox=True)
                args["steps"] = san_steps
            child = self._get_sandbox_child(str(sandbox), str(backend or "wayland"))
            resp = child.request("tools/call", {"name": name, "arguments": args})
            return resp.get("result") or _text_result("Empty tool response from sandbox", is_error=True)

        # Main desktop strict non-disruption guardrails
        if name in BLOCKED_MAIN_TOOLS:
            return _text_result(
                {
                    "error": f"Blocked `{name}` on the main desktop to avoid disturbing the user's active window/focus.",
                    "hint": "Use Tier-1 background tools on a silent workspace (`cua_launch_app`), or create a Tier-2 sandbox (`cua_sandbox_create`) for full foreground interaction.",
                },
                is_error=True,
            )

        if args.get("delivery_mode") == "foreground":
            return _text_result(
                {
                    "error": "Blocked `delivery_mode='foreground'` on the main desktop to protect the user's physical cursor and keyboard.",
                    "hint": "Use default background mode on Tier 1, or pass `sandbox` for isolated foreground input inside a Tier-2 sandbox.",
                },
                is_error=True,
            )

        if name == "run_steps" and "steps" in args:
            san_steps, block_err = self._sanitize_run_steps(args.get("steps"), is_sandbox=False)
            if block_err is not None:
                return block_err
            args["steps"] = san_steps

        if name == "launch_app" and args.get("app"):
            res = launch_isolated_app(str(args["app"]), slot=self.default_slot, window_lookup=self._window_lookup)
            return _text_result(res, is_error=not res.get("ok"))

        # Ensure tool_props populated
        if not self.tool_props:
            self._handle_tools_list()
        accepted = self.tool_props.get(name, set())

        if "session" in accepted and not args.get("session"):
            args["session"] = self.default_session
        if "cursor_id" in accepted and not args.get("cursor_id"):
            args["cursor_id"] = self.default_cursor
        if ("delivery_mode" in accepted or name == "run_steps") and name in SANDBOX_FOREGROUND_INPUT_TOOLS:
            args["delivery_mode"] = "background"
        if "foreground_fallback" in accepted or name == "run_steps":
            args["foreground_fallback"] = False
        if name == "start_session" and args.get("session"):
            self.owned_main_sessions.add(str(args["session"]))
        if args.get("session"):
            self.owned_main_sessions.add(str(args["session"]))

        # Execute with automatic lane-contention retry
        for attempt in range(8):  # seat/lane contention queues (bounded ~3 s) rather than failing
            resp = self.main_child.request("tools/call", {"name": name, "arguments": args})
            result = resp.get("result") or {}
            if not result.get("isError"):
                if name == "end_session" and args.get("session"):
                    self.owned_main_sessions.discard(str(args["session"]))
                return result
            if attempt < 7 and _should_retry_contention(name, result):
                time.sleep(min(0.5, 0.15 * (attempt + 1)))
                continue
            return result
        return _text_result("Tool call failed after retry", is_error=True)

    _file_marks: dict[str, tuple[str, dict[str, tuple[int, int]]]] | None = None

    def _files_changed(self, args: dict[str, Any]) -> dict[str, Any]:
        directory = str(args.get("directory") or "").strip()
        if not directory:
            return _text_result({"error": "`directory` is required."}, is_error=True)
        if self._file_marks is None:
            self._file_marks = {}
        try:
            if args.get("since_s") is not None:
                horizon = time.time() - max(0.0, float(args["since_s"]))
                snap = realwork.snapshot_dir(directory)
                recent = [{"path": p, "size": sz} for p, (mt, sz) in sorted(snap.items()) if mt / 1e9 >= horizon]
                return _text_result({"directory": directory, "modified_or_created": recent, "count": len(recent)})
            token = str(args.get("token") or "").strip()
            if not token:
                token = "fm-" + secrets.token_hex(4)
                self._file_marks[token] = (directory, realwork.snapshot_dir(directory))
                while len(self._file_marks) > 32:
                    self._file_marks.pop(next(iter(self._file_marks)))
                return _text_result({"token": token, "directory": directory, "files_at_snapshot": len(self._file_marks[token][1])})
            mark = self._file_marks.get(token)
            if mark is None:
                return _text_result({"error": f"Unknown token {token!r}; take a new snapshot first."}, is_error=True)
            return _text_result(realwork.files_report(mark[0], mark[1]))
        except (ValueError, OSError) as exc:
            return _text_result({"error": str(exc)}, is_error=True)

    def _read_text(self, args: dict[str, Any]) -> dict[str, Any]:
        route = {k: args[k] for k in ("sandbox", "backend") if args.get(k)}
        if args.get("target_id") and args.get("tab_id"):
            res = self._call_native(
                "get_browser_state",
                {**route, "target_id": args["target_id"], "tab_id": args["tab_id"], "snapshot_format": "semantic_v2", "include_screenshot": False},
            )
            if res.get("isError"):
                return res
            parts = realwork.collect_text(res.get("structuredContent") or {})
            seen: set[str] = set()
            ordered = [p for p in parts if not (p in seen or seen.add(p))]
            out: dict[str, Any] = {"source": "browser_state", "text": "\n".join(ordered), "lines": [{"text": t} for t in ordered]}
        else:
            if not args.get("pid") or not args.get("window_id"):
                return _text_result({"error": "Provide pid + window_id (or target_id + tab_id)."}, is_error=True)
            shot = self._call_native(
                "get_window_state",
                {**route, "pid": int(args["pid"]), "window_id": int(args["window_id"]), "include_accessibility_tree": False, "include_screenshot": True},
            )
            if shot.get("isError"):
                return shot
            png = realwork.extract_png_from_mcp_result(shot)
            if not png:
                return _text_result({"error": "No screenshot returned for the window."}, is_error=True)
            sst = shot.get("structuredContent") or {}
            region = args.get("region") if isinstance(args.get("region"), dict) else None
            scale = max(1.0, min(4.0, float(args.get("scale") or 2.5)))
            out = realwork.read_text_regions(png, sst.get("screenshot_width"), sst.get("screenshot_height"), region=region, scale=scale)
            out["source"] = "ocr"
        if args.get("contains"):
            out["found"] = realwork.text_present(str(args["contains"]), [out.get("text", "")], loose=True)
        return _text_result(out)

    def _handle_tool_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        # The pool refills only while no tool call is in flight, so it never competes with an agent.
        pool = get_pool()
        if self._alias_to_canonical.get(name, name) in ("cua_status", "cua_decider_status"):
            pool = None  # monitoring polls are not agent activity and must not postpone a refill
        if pool is not None:
            pool.begin_call()
        try:
            return self._handle_tool_call_inner(name, args)
        finally:
            if pool is not None:
                pool.end_call()

    def _handle_tool_call_inner(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        canonical = self._alias_to_canonical.get(name, name)
        args = dict(args or {})
        # One canonical sandbox name everywhere (long names are shortened with a stable hash, never silently truncated).
        for key in ("sandbox",) + (("name",) if canonical in ("cua_sandbox_create", "cua_sandbox_destroy") else ()):
            if isinstance(args.get(key), str) and args[key]:
                args[key] = sanitize_slug(args[key], "sb")
        if canonical == "cua_sandbox_focus_workspace" and isinstance(args.get("sandbox"), str):
            args["sandbox"] = sanitize_slug(args["sandbox"], "sb")
        try:
            if canonical == "cua_status":
                st = collect_status(self.router)
                publish_telemetry_snapshot(self.router)
                return _text_result(st)

            if canonical == "cua_launch_app":
                res = launch_isolated_app(
                    str(args.get("app") or args.get("command") or ""),
                    slot=str(args.get("slot") or self.default_slot),
                    sandbox=args.get("sandbox"),
                    workspace=args.get("workspace"),
                    wait_sec=float(args.get("wait_sec") or 8.0),
                    window_lookup=self._window_lookup,
                    env=args.get("env") if isinstance(args.get("env"), dict) else None,
                )
                return _text_result(res, is_error=not res.get("ok"))

            if canonical == "cua_launch_browser":
                sb = args.get("sandbox")
                sb_meta = None
                if sb:
                    sb_meta = create_sandbox(str(sb), show_cursor=bool(args.get("show_cursor", False)))
                sess = str(args.get("session") or "").strip() or None
                route: dict[str, Any] = {}
                if sb:
                    route["sandbox"] = str(sb)
                if sess:
                    route["session"] = sess
                    self._call_native("start_session", dict(route))
                    if not sb_meta or sb_meta.get("show_cursor"):
                        self._call_native(
                            "set_agent_cursor_motion",
                            {
                                **route,
                                "style": "signature_arc",
                                "timing": "fixed",
                                "glide_duration_ms": 115,
                                "dwell_after_click_ms": 20,
                                "effects": {"trail": "on", "glow": "on", "ripple": "on", "squish": "on"},
                            },
                        )
                tm: dict[str, float] = {}
                t_lap = time.perf_counter()

                def lap(key: str) -> None:
                    nonlocal t_lap
                    now = time.perf_counter()
                    tm[key] = round((now - t_lap) * 1000, 1)
                    t_lap = now

                if sb_meta is not None:
                    tm.update({f"sandbox_{k}": v for k, v in (sb_meta.get("timings_ms") or {}).items() if k in ("total", "pool_handout")})
                    self._prewarm_sandbox_child(str(sb))
                prof_name = str(args.get("profile_name") or "").strip()
                prof_obj = {"mode": "isolated_named", "name": prof_name[:64]} if prof_name else {"mode": "isolated_new"}
                prep_args: dict[str, Any] = {**route, "allow_launch": True, "profile": prof_obj}
                bp = self._call_native("browser_prepare", prep_args)
                if bp.get("isError"):
                    return bp
                lap("browser_prepare")
                bst = bp.get("structuredContent") or {}
                pid = bst.get("prepared_pid")
                wid = None
                win_args = {"sandbox": str(sb)} if sb else {}
                deadline = time.monotonic() + 8.0
                while wid is None and time.monotonic() < deadline:
                    lw = self._call_native("list_windows", dict(win_args))
                    for w in (lw.get("structuredContent") or {}).get("windows") or []:
                        if pid and int(w.get("pid") or -1) == int(pid):
                            wid = w.get("window_id")
                            break
                    if wid is None:
                        time.sleep(0.01)
                lap("window")
                # The CDP target can trail the window by a moment: retry tightly, and navigate the
                # instant a tab exists instead of after a fixed settle.
                tid = tab_id = None
                bs_args: dict[str, Any] = {**route, "pid": pid, "window_id": wid, "snapshot_format": "semantic_v2"}
                url = str(args.get("url") or "").strip()
                deadline = time.monotonic() + 6.0
                while wid is not None and time.monotonic() < deadline:
                    bs = self._call_native("get_browser_state", dict(bs_args))
                    bs_st = bs.get("structuredContent") or {}
                    tid = bs_st.get("target_id")
                    tabs = bs_st.get("tabs") or []
                    tab_id = tabs[0].get("tab_id") if tabs else bs_st.get("tab_id")
                    if tid and tab_id:
                        break
                    time.sleep(0.01)
                lap("target")
                if url and tid and tab_id:
                    nav_args: dict[str, Any] = {**route, "target_id": tid, "tab_id": tab_id, "url": url}
                    self._call_native("browser_navigate", nav_args)
                lap("navigate")
                request_telemetry_publish(self.router)
                return _text_result(
                    {
                        "ok": bool(tid and tab_id),
                        "sandbox": sb,
                        "session": sess,
                        "pid": pid,
                        "window_id": wid,
                        "target_id": tid,
                        "tab_id": tab_id,
                        "url": url or "about:blank",
                        "timings_ms": tm,
                    },
                    is_error=not (tid and tab_id),
                )

            if canonical == "cua_close_workspace":
                return _text_result(close_agent_workspace(str(args["slot"])))

            if canonical == "cua_sandbox_create":
                res = create_sandbox(
                    str(args["name"]),
                    width=int(args.get("width") or 1280),
                    height=int(args.get("height") or 800),
                    show_cursor=bool(args.get("show_cursor", False)),
                )
                self._prewarm_sandbox_child(str(args["name"]))
                return _text_result(res)

            if canonical == "cua_sandbox_destroy":
                sb = str(args["name"])
                for key in list(self.sandbox_children.keys()):
                    if key[0] == sb:
                        self.sandbox_children.pop(key).close()
                self.engine.forget_sandbox(sb)
                return _text_result(destroy_sandbox(sb))

            if canonical == "cua_sandbox_focus_workspace":
                return _text_result(focus_sandbox_workspace(str(args["sandbox"]), str(args["workspace"])))

            if canonical == "cua_decider_status":
                out: dict[str, Any] = self.router.status()
                if args.get("ping"):
                    out["ping"] = self.router.ping(args.get("backend"))
                if args.get("benchmark"):
                    out["benchmark"] = run_decider_benchmark(self.router)
                return _text_result(out)

            if canonical == "cua_decider_set":
                mode = str(args.get("mode") or "").strip().lower()
                if mode not in VALID_DECIDER_MODES:
                    return _text_result({"error": f"Invalid mode {mode!r}; expected {VALID_DECIDER_MODES}"}, is_error=True)
                cfg = load_config()
                dcfg = cfg["decider"]
                dcfg["mode"] = mode
                if args.get("primary"):
                    dcfg["primary"] = str(args["primary"]).strip().lower()
                if "heuristic_bypass" in args and args["heuristic_bypass"] is not None:
                    dcfg["heuristic_bypass"] = bool(args["heuristic_bypass"])
                if args.get("model"):
                    m = str(args["model"]).strip()
                    if mode == "typesafe-jev":
                        dcfg["typesafe"]["model"] = m
                    elif mode == "ollama":
                        dcfg["ollama"]["model"] = m
                    elif mode == "openai-compat":
                        dcfg["openai_compat"]["model"] = m
                if args.get("base_url"):
                    u = str(args["base_url"]).strip()
                    validate_endpoint_url(u)
                    if mode == "ollama":
                        dcfg["ollama"]["base_url"] = u
                    elif mode == "openai-compat":
                        dcfg["openai_compat"]["base_url"] = u
                save_config(cfg)
                self.router.reload_if_changed()
                publish_telemetry_snapshot(self.router)
                return _text_result({"ok": True, "decider": self.router.status()})

            if canonical == "cua_act":
                supports_rs = ("run_steps" in self.tool_props) if self.tool_props else True
                # Bounded machine-wide concurrency: queue for a slot rather than thrash the CPU.
                try:
                    with self._act_slots(args) as queued_ms:
                        summary, img = self.memory.execute_cua_act(
                            self._call_native,
                            self.engine.act,
                            args,
                            supports_run_steps=supports_rs,
                        )
                except GateTimeout as exc:
                    return _text_result(
                        {
                            "status": "busy",
                            "completed": False,
                            "reason": f"Too many agents are acting at once ({exc.slots} slots); queued {exc.waited_ms} ms and gave up. Nothing was executed; retry later.",
                            "queued_ms": exc.waited_ms,
                            "retryable": True,
                        },
                        is_error=True,
                    )
                if queued_ms > 50 and isinstance(summary, dict) and isinstance(summary.get("timings"), dict):
                    summary["timings"]["queued_ms"] = queued_ms
                return _text_result(summary, extra_content=[img] if img else None)

            if canonical == "cua_wait_for":
                try:
                    res = realwork.run_wait_for(self.engine, self._call_native, args)
                except ValueError as exc:
                    return _text_result({"error": str(exc)}, is_error=True)
                return _text_result(res, is_error=res.get("status") == "error")

            if canonical == "cua_files_changed":
                return self._files_changed(args)

            if canonical == "cua_read_text":
                return self._read_text(args)

            if canonical == "cua_file_dialog":
                try:
                    res = realwork.run_file_dialog(self.engine, self._call_native, args)
                except ValueError as exc:
                    return _text_result({"error": str(exc)}, is_error=True)
                return _text_result(res, is_error=res.get("status") in ("no_dialog", "action_error"))

            if canonical == "cua_memory_list":
                res = self.memory_store.list_recipes(
                    app_id=args.get("app_id"),
                    include_quarantined=bool(args.get("include_quarantined", True)),
                    limit=int(args.get("limit") or 100),
                )
                return _text_result(res)

            if canonical == "cua_memory_inspect":
                rid = str(args.get("recipe_id") or "").strip()
                if not is_valid_recipe_id(rid):
                    return _text_result({"ok": False, "error": f"Invalid recipe_id: {rid}"}, is_error=True)
                rec = self.memory_store.inspect_recipe(rid)
                if rec is None:
                    return _text_result({"ok": False, "error": f"Recipe not found: {rid}"}, is_error=True)
                return _text_result({"ok": True, "recipe": rec})

            if canonical == "cua_memory_forget":
                rid = str(args.get("recipe_id") or "").strip()
                if rid and not is_valid_recipe_id(rid):
                    return _text_result({"ok": False, "error": f"Invalid recipe_id: {rid}"}, is_error=True)
                if not rid and args.get("goal") and args.get("app_id"):
                    m = self.memory_store.match(str(args["goal"]), build_desktop_identity(str(args["app_id"])))
                    if m:
                        rid = str(m["recipe"]["id"])
                if not rid:
                    return _text_result({"ok": False, "error": "Provide recipe_id (or matching goal + app_id)."}, is_error=True)
                removed = self.memory_store.forget_recipe(rid)
                return _text_result({"ok": removed, "recipe_id": rid}, is_error=not removed)

            if canonical == "cua_memory_clear":
                removed = self.memory_store.clear(
                    app_id=args.get("app_id"),
                    quarantined_only=bool(args.get("quarantined_only", False)),
                )
                return _text_result({"ok": True, "removed": removed})

            if canonical == "cua_locate":
                return _text_result(self.engine.locate(self._call_native, args))

            if canonical == "cua_verify":
                summary, img = self.engine.verify(self._call_native, args)
                return _text_result(summary, extra_content=[img] if img else None)

            return self._call_native(name, args)
        except Exception as exc:
            return _text_result({"error": str(exc)}, is_error=True)

    def serve_stdio(self) -> None:
        atexit.register(self.cleanup)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda _s, _f: (self.cleanup(), sys.exit(0)))

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue

            req_id = req.get("id")
            method = req.get("method")
            params = req.get("params") or {}

            # Notifications carry no id and expect no reply
            if req_id is None:
                continue

            try:
                if method == "initialize":
                    self.client_init_params = params
                    self.main_child.client_init_params = params
                    resp = self.main_child.request("initialize", params)
                    result = resp.get("result") or {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "omarchy-agent-cua", "version": "1.0.0"},
                    }
                    result["serverInfo"] = {"name": "omarchy-agent-cua", "version": "1.0.0"}
                    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": result}
                elif method == "ping":
                    reply = {"jsonrpc": "2.0", "id": req_id, "result": {}}
                elif method == "tools/list":
                    reply = {"jsonrpc": "2.0", "id": req_id, "result": self._handle_tools_list()}
                elif method == "tools/call":
                    tname = str(params.get("name") or "")
                    targs = params.get("arguments") or {}
                    reply = {"jsonrpc": "2.0", "id": req_id, "result": self._handle_tool_call(tname, targs)}
                else:
                    resp = self.main_child.request(str(method), params)
                    reply = {"jsonrpc": "2.0", "id": req_id}
                    if "error" in resp:
                        reply["error"] = resp["error"]
                    else:
                        reply["result"] = resp.get("result", {})
            except Exception as exc:
                reply = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


def run_bridge(extra_alias_prefix: str = "") -> None:
    prefix = extra_alias_prefix or os.environ.get("OMARCHY_CUA_ALIAS_PREFIX", "")
    server = BridgeServer(extra_alias_prefix=prefix)
    try:
        server.serve_stdio()
    finally:
        server.cleanup()
