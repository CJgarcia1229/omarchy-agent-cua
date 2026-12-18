---
name: omarchy-agent-cua
description: >
  Autonomously operate, inspect, test, or visually verify Linux desktop GUI apps
  on Omarchy + Hyprland (GTK, Qt 6, Electron, Chromium, XWayland, creative tools,
  game windows, settings) at System-1 speed using isolated workspaces, Tier-2 GPU
  nested Hyprland sandboxes, and pluggable decision models (Hybrid fast-bypass,
  TypeSafe Jev, local Ollama, OpenAI-compatible endpoints, or offline local-heuristic)
  without disturbing the user's cursor, keyboard focus, active window, or workspace layout.
  Load whenever a task requires interacting with a desktop GUI or checking visual state
  on screen instead of asking the user to click manually.
---

# Isolated Multi-Agent Computer Use on Omarchy

Use the `cua-driver` MCP server (`omarchy-cua-mcp`) to run autonomous GUI workflows
completely out of the user's way.

## Core Non-Disruption Rules

1. **Never steal focus, cursor, keyboard, or workspace layout.** Never call
   `bring_to_front`, `escalate_session`, or `delivery_mode: "foreground"` on the
   user's main desktop (the MCP bridge enforces this automatically).
2. **Always isolate app launches.** Use `cua_launch_app` to open apps silently on
   a hidden named workspace (`name:cua-<slot>`) for Tier 1, or inside a private
   GPU-accelerated nested Hyprland sandbox (`cua_sandbox_create`) for Tier 2.
3. **Prefer System-1 primitives (`cua_act`, `cua_locate`, `cua_verify`) over manual
   screenshot-click loops.** One `cua_act` call handles multi-step navigation,
   direct AT-SPI `set_value`, adaptive 2-pass dark-mode OCR self-healing,
   and returns a verified final screenshot.
4. **Always clean up.** Close agent workspaces (`cua_close_workspace`) or destroy
   temporary sandboxes (`cua_sandbox_destroy`) when finished.

## Choosing Tier 1 vs Tier 2

| App / Workload | Recommended Tier | Why |
|---|---|---|
| GTK 3 / GTK 4 apps, 1–2 concurrent agents | **Tier 1** (`cua_launch_app` with `slot`) | Minimal overhead; background click/drag/scroll/type/hotkey on hidden `name:cua-<slot>` |
| Qt 6 apps needing typing or right-click | **Tier 2** (`cua_sandbox_create` + `sandbox`) | Private nested Hyprland compositor (`HEADLESS-1` 60 Hz) unlocks full foreground input safely |
| Chromium / Electron / XWayland apps | **Tier 2** (`sandbox` + `backend: "x11"` if XWayland) | Dedicated private Wayland + X11 `cua-driver` daemons inside the sandbox |
| 3–4 concurrent agents | **Tier 2** (one sandbox per extra agent) | Main compositor provides 2 hardware seats; Tier 2 adds isolated sandboxes (tested reliable up to 4 concurrent agents on an 8-core host; degrades at 5–6 under contention) |

## Fast System-1 Workflow

```text
1. Check health & decision model:
   cua_status {}
   cua_decider_status {}

2. Launch target app isolated:
   Tier 1: cua_launch_app { "app": "my-gtk-app", "slot": "worker-1" }
   Tier 2: cua_sandbox_create { "name": "qt-worker" }
           cua_launch_app { "app": "my-qt-app", "sandbox": "qt-worker" }
   Browser: cua_launch_browser { "sandbox": "web-worker", "url": "https://example.com" }

3. Run multi-step goal in ONE System-1 call:
   cua_act {
     "pid": <pid>,
     "window_id": <window_id>,
     "sandbox": "<optional-sandbox>",
     "goal": "Switch to \"Export\" tab, check \"Include Metadata\", type output name, and click \"Run Export\"",
     "text_inputs": { "output_name": "release-v1" },
     "return_final_screenshot": true
   }

4. Optional targeted verification:
   cua_verify {
     "pid": <pid>,
     "window_id": <window_id>,
     "condition": "Export completed and status shows release-v1"
   }

5. Clean up:
   cua_close_workspace { "slot": "worker-1" }
   # or cua_sandbox_destroy { "name": "qt-worker" }
```

## Pluggable System-1 Decision Models

Switch decision models live via `cua_decider_set` (or pass `decider` per call, or click
a mode pill directly in the **Agent CUA** Omarchy top-bar widget):

- `hybrid` *(default)*: Sub-millisecond rule-based `local-heuristic` fast-bypass on unambiguous controls,
  escalating complex semantic choices to the primary neural model with automatic offline failover.
- `typesafe-jev`: Cloud TypeSafe AI System-1 (`jev-latest`, HTTP Keep-Alive, ~84 ms median).
- `ollama`: Local LLM via Ollama `/api/chat` with strict GBNF JSON-schema decoding (requires sufficient VRAM/CPU for low latency).
- `openai-compat`: Any OpenAI-compatible server (`llama-server`, vLLM, LM Studio, Groq, OpenRouter).
- `local-heuristic`: Fully offline rule-based scorer (~0.3 ms median, 0 GPU, 0 API cost; best for exact/quoted UI labels).
