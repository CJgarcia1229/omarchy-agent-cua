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
| 3+ concurrent agents | **Tier 2** (one sandbox per extra agent) | Main compositor provides 2 hardware seats; Tier 2 adds isolated sandboxes (tested with up to 8 concurrent agents on an 8-core machine, 5/5 runs each at 3, 4, 5, 6 and 8 agents; extra agents are designed to queue rather than fail, but queueing above 8 agents was not measured) |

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

- `hybrid` *(default)*: Hand-written rule-based `local-heuristic` scorer first on unambiguous controls,
  calling the configured model only when the rules are unsure, with automatic offline failover to the rules. Without a key or local model it behaves like the rule-based scorer (63/80, 10 harmful errors on the test set), not like the 66/80 cloud-assisted figure.
- `typesafe-jev`: Cloud TypeSafe AI System-1 (`jev-latest`, HTTP Keep-Alive, about 81-91 ms median per decision across two runs (91 ms in the latest); needs an API key).
- `ollama`: Local LLM via Ollama `/api/chat` with strict GBNF JSON-schema decoding (requires sufficient VRAM/CPU for low latency).
- `openai-compat`: Any OpenAI-compatible server (`llama-server`, vLLM, LM Studio, Groq, OpenRouter).
- `local-heuristic`: Fully offline hand-written rule-based scorer (well under 1 ms per decision, no GPU, no API cost). It is the weakest decider: 63/80 on an 80-case test set with 10 harmful errors, and 2/8 on non-English UIs. Use it for simple, exactly labelled UIs and avoid destructive goals with it.

## Reading `cua_act` results honestly

- `completed` means a post-action observation confirmed the goal. `error_indicated` means the app showed an error (for example a validation message); do not retry blindly. `unconfirmed`, `escalate_system2` and `busy` (retryable, nothing executed) mean: check the screen or retry later; do not assume success.
- Optional replay cache: `cua_act` accepts `memory: "auto"`. It is off by default and experimental (not clearly faster, cannot record OCR or pixel-targeted apps). Leave it off unless the user asks. See `docs/MEMORY.md`.
- Measured speed-ups were on one machine under load and are indicative only; there is no measured comparison against vision agents.
