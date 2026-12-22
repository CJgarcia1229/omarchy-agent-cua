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

> This skill belongs to the older, driver-based version (see docs/LEGACY.md). Agent Desk needs no skill: its four tools
> explain themselves.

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

## Long, real-world tasks

These tools exist because real apps (CAD, slicers, DAWs, web apps, wizards) are slow, modal and only partly readable. Prefer them
to improvising with `get_window_state` polling or fixed sleeps.

### Wait for something without burning turns: `cua_wait_for`

```text
cua_wait_for {
  "pid": 123, "window_id": 456, "sandbox": "my-sb",          // or target_id + tab_id for a browser tab
  "text_disappears": ["Slicing", "Rendering"],                // string or list
  "text_appears": "Slice complete",                           // OCR is used when the accessibility tree lacks the text
  "file_stable": "/tmp/out/part.gcode", "stable_ms": 2000,    // exists, non-empty and no longer growing
  "timeout_ms": 300000                                        // default 30000, max 600000
}
```

All given conditions must hold at once. Other conditions: `element_enabled` (a control label), `window_title` / `window_title_gone`
(a dialog or wizard window of the app opens or closes; `pid` or `sandbox` is required, it never scans the main desktop), `file_exists`. It polls locally with backoff (400 ms growing to 2 s),
so a 5-minute render costs one tool call. The result is `status: satisfied | timeout | error`, one entry per condition, `waited_ms`, and the
last text it saw. **A timeout is a normal result** (`satisfied: false`): look at `unmet` and `last_text_sample`, do not just wait again.

### What did the task produce: `watch_dir` and `cua_files_changed`

`cua_act { ..., "watch_dir": "/tmp/out" }` adds `files_changed` to the result: `created`, `modified`, `deleted` (absolute path, size) and
`still_growing` for files that were still being written (follow with `cua_wait_for file_stable`). For a task that spans many calls:
`cua_files_changed {directory}` returns a `token`; `cua_files_changed {directory, token}` later returns the diff.
`cua_files_changed {directory, since_s: 60}` lists what changed in the last minute.

### When `cua_act` does not complete: `failure_report`

Any status other than `completed` carries `failure_report`: `stopped_on_step`, `expected` (the goal clause it was working on), `saw`,
`candidates_considered` (top 3 with scores), `visible_controls`, `visible_text`, `new_errors`, `text_inputs_not_typed`, `windows_opened`, a
`screenshot_path` (a private PNG, mode 0600, newest 30 kept) and a `next_step` suggestion. Read it before re-observing the app. Nothing is retried for you:
`unconfirmed` and `action_error` mean the action may already have landed.

### Dialogs, wizards and popups

- `cua_act` reports `windows_opened` / `windows_closed` (windows of the same app) so a modal that appeared mid-task is visible without another call. Act on it with its `window_id`.
- Native file dialogs: open the dialog (hotkey or menu), then `cua_file_dialog {pid, path, mode: "open"|"save", strategy?, wait_ms?, settle_ms?, use_location_shortcut?, expect_file?}`.
  It finds the dialog window (also a portal chooser owned by another process, inside a sandbox), types the path and Return in ONE typing step (Ctrl+L first in `open` mode, for GTK-style
  choosers), and only reports `completed` when the dialog closed (and, for `save`, the file is new or changed since before the call). A dialog is a window whose title starts with a dialog verb (Open, Save, Export, Import, Choose, Select, Browse, Upload) and is not shaped like `<document> - <app>`; two candidates give `ambiguous_dialog` (pass `dialog_window_id`) and nothing is typed. If a new window appears (overwrite prompt) it does not press anything else; if the dialog is still open after 2.5 s it sends Return once more (`return_resent: true`; disable with `resend_return: false`).
  Qt dialogs whose path completer pops up and then refuses input (`primary_target_busy`): pass `strategy: "name_first"` (file name first, directory typed in front, Return as a key).
- Consent / fundraising banners: `cua_act { ..., "dismiss_overlays": true }` closes ONE unambiguous banner first (a single `Close` / `Dismiss` / `No thanks` / `Reject all`
  style control next to cookie, consent or promo wording). It never presses an accept button and ignores controls the goal names. Off by default.
- Typing: `Type "text" into "Field"` in the goal is enough; no `text_inputs` entry is needed when the clause names both the value and the field. Order inside a goal is honoured:
  a value named before a click is typed before that click.
- Per-launch environment: `cua_launch_app {app, sandbox, env: {"HOME": "/tmp/clean", "GDK_BACKEND": "x11"}}` applies only to that app.

### Reading small or custom-drawn text: `cua_read_text`

`cua_read_text {pid, window_id, sandbox, region: {x, y, width, height}, scale: 2.5}` runs upscaled, multi-contrast OCR (dark-on-light, light-on-dark, lifted
light-on-colour) over the window or one region and returns `text`, line boxes in screenshot pixels and confidence. Use it for a calculator display, a numeric
field, a status line. `contains: "text"` adds `found`. `cua_act` and `cua_locate` use the same pass automatically as a rescue when a control the goal names was not read by the normal pass.
For OpenGL / custom-drawn UIs in sandboxes, `cua_act` hovers an OCR target before clicking it (`hover_before_click`, default `auto`; sandboxes only).

### Run the shipped examples

`omarchy-agent-cua example list` shows the six end-to-end examples (web app QA, web lookup, FreeCAD, Blender, OrcaSlicer, three apps at once); `omarchy-agent-cua example run <name> [--record out.mp4]` runs one and checks the result against ground truth. They are good templates for long tasks.

### Known limits to plan around

- Open Qt / GTK popup menus and combo lists are separate surfaces; input addressed to the main window may be refused while one is open (`primary_target_busy`). Prefer keyboard
  paths (`cua_file_dialog`, hotkeys) and relaunch is the recovery of last resort.
- Icon-only toolbars have no label for OCR or accessibility to find: use `cua_read_text`/screenshot, then a native click at coordinates.
- Apps that deadlock with accessibility enabled (observed with a large Qt CAD app) must be driven by pixels and keys only.
- `cua_verify` cannot judge picture content, only text it can read.

## Reading `cua_act` results honestly

- `completed` means a post-action observation confirmed the goal. `error_indicated` means the app showed an error (for example a validation message); do not retry blindly. `unconfirmed`, `escalate_system2` and `busy` (retryable, nothing executed) mean: check the screen or retry later; do not assume success.
- Optional replay cache: `cua_act` accepts `memory: "auto"`. It is off by default and experimental (not clearly faster, cannot record OCR or pixel-targeted apps). Leave it off unless the user asks. See `docs/MEMORY.md`.
- Measured speed-ups were on one machine under load and are indicative only; there is no measured comparison against vision agents.
