# Agent CUA 1.x (`omarchy-cua-mcp`)

> This is the older, driver-based version. It needs `cua-driver` and Omarchy, exposes 92 tools and drives apps with a rule-based goal matcher. New setups should use [Agent Desk](../README.md). It is kept because its bar widget and skill are still in use.

**AI coding agents can use real Linux desktop apps in the background. Your mouse, keyboard focus, active window and tiling layout are left alone, and a multi-step UI task is one tool call.**

Normally a desktop-driving agent fights you for the screen: windows pop up on your workspace, clicks land in whatever you are typing into, and the agent needs one round trip per click. This project runs the agent's apps on hidden Hyprland workspaces, or inside a private nested Hyprland desktop (a "sandbox"), and gives the agent a single tool, `cua_act`, that takes a goal such as "fill in the form and submit it" and carries out the whole sequence locally. It talks to the agent over MCP, so it works with Claude Code, Codex, Cursor, OpenCode and other MCP clients.

![Agent CUA in action: isolated multi-app demo](../assets/demo-preview.gif)

[![Each agent gets its own cursor; click to play the demo video](../assets/demo-legacy-poster.png)](../assets/demo-legacy.mp4)

> **Demo video:** [assets/demo-legacy.mp4](../assets/demo-legacy.mp4) (47 s, no sound, 1280x720). Every app segment is a real recording of a real app: a Chrome smoke test of a local web app, FreeCAD (box with a hole to STL), Blender (render to PNG) and three apps at once. Sped-up parts are labelled on screen (4x, 3x), the cut parts are marked, and the result shown for each is the one read back from the app's own output or log. The numbers on the proof card come from [benchmarks/](../benchmarks/) (see [docs/EXAMPLES.md](EXAMPLES.md) for every on-screen claim and its source). The opening "desktop hijacked" shot and the "your coding session is untouched" shot use a staged coding terminal next to real sandboxed apps.

This is an early, solo-developer project. It is independent and unofficial (see [Credits](#credits-and-disclaimer)).

---

## What you can do with it

Six real-app cases ship as runnable examples. Each one checks its result against the app's own output (the exported file,
the rendered image, the server log), never against what the tool reported. Four of the six are shown below. All four pass
3/3 in the latest runs, but none is fully hands-off: "works with fallbacks" means some steps still use a native pixel
click, key or scroll instead of a plain-language `cua_act` goal (the count is given for each). Measured on one machine,
3 runs per case (`benchmarks/real_world_examples.json`). Full detail, including the flaky case (web-lookup, 2/3): [docs/EXAMPLES.md](EXAMPLES.md).

### Smoke-test a web app and report bugs (Chrome)

*"Test the sign-up, settings and list pages of my web app and tell me what is broken."* The agent fills the sign-up form
with bad and duplicate input, changes settings, edits a list and writes a findings report. It named the one planted bug
("Weekly digest" is never saved) and nothing else.

![Chrome web app smoke test](../assets/usecases/webapp-qa.gif)

**Result:** 3/3 runs, median 9.7 s, 1 native call (a page reload). Checked against the app's own server log.
**Run it:** `omarchy-agent-cua example run webapp-qa`

### Box with a hole, exported as STL (FreeCAD)

*"Make a 40x20x10 mm box with a 6 mm hole through it and export an STL."* Real FreeCAD GUI in a sandbox.

![FreeCAD box with a hole to STL](../assets/usecases/freecad-box-stl.gif)

**Result:** 3/3 runs, median 37.2 s. The STL is read back and checked: 40 x 20 x 10 mm bounding box and a hole. Honest
caveat: FreeCAD's toolbar is icon-only, so 42 native input calls are scripted pixel input, not plain-language goals; only the theme
choice, export dialog and waiting use the new tools. Shown at 4x in the demo.
**Run it:** `omarchy-agent-cua example run freecad-box-stl`

### Render an image and save the PNG (Blender)

*"Render a 640x360 image and save it as a PNG."* Blender has no accessibility tree, so number fields and tabs need pixel input.

![Blender render to PNG](../assets/usecases/blender-render.gif)

**Result:** 3/3 runs, median 57.0 s, 30 native input calls. The PNG is decoded and must be exactly 640x360.
**Run it:** `omarchy-agent-cua example run blender-render`

### Three apps, three agents, at the same time (Audacity, calculator, text editor)

*"Export a 2 s 440 Hz tone, work out a subscription total with tax, write and save a release note."* One sandbox per app.

![Three apps at once](../assets/usecases/three-errands.gif)

**Result:** 3/3 runs, median 35.8 s, 46 native input calls (mostly pixel input: `cua_act` escalated on the calculator and note, so this shows three apps in the background at once, not plain-language driving). WAV length, calculator display and the saved file are checked.
In the earlier 5-pass trial the desktop-watcher (sampling about 10 times a second) recorded 0 violations: no change to your
active window and no agent window on your screen.
**Run it:** `omarchy-agent-cua example run three-errands`

### Also in the examples, not shown above

- **Slice an STL to G-code (OrcaSlicer).** 3/3 runs, median 95.2 s, 2 native input calls (run without network access). The
  G-code is parsed: 0.20 mm layers, 100 layers. `omarchy-agent-cua example run orca-slice-stl`
- **Look things up on public websites (Wikipedia, Python docs).** **Flaky: 2/3 runs**, median 53.7 s. Public sites and
  network timing vary. `omarchy-agent-cua example run web-lookup`

## What you get

- **Background apps.** Apps launch on hidden `name:cua-*` workspaces (Tier 1) or inside private nested Hyprland sandboxes (Tier 2). A capability check recorded 41 samples with 0 changes to your active window, 0 to the active workspace on any monitor, 0 to the cursor position, and no agent window focused or on a visible workspace in any of the 41 samples (point samples; a brief change between polls would not be seen).
- **Foreground takeover refused.** `bring_to_front`, `escalate_session` and `delivery_mode="foreground"` are blocked on your main desktop by the MCP bridge.
- **One call per task.** `cua_act` runs a multi-step goal (click, type, select, tick, submit) in a local loop and only reports `completed` after an observation taken after the last action confirms it. If the app shows an error it reports `error_indicated`, and if it is unsure it reports `unconfirmed` or escalates, rather than claiming success.
- **Three ways to see the screen.** Accessibility tree (AT-SPI), browser DevTools protocol for Chromium, and OCR for apps with no accessibility tree.
- **Pluggable decider.** The step-by-step choice of what to click can come from a hand-written rule-based scorer (offline, no model), a local Ollama model, any OpenAI-compatible server, a cloud model (TypeSafe Jev), or `hybrid`, which uses the rules first and calls a model only when the rules are unsure. See [Decision layer](#decision-layer).
- **Several agents at once.** Tested with up to 8 concurrent agents on an 8-core machine, with a machine-wide queue designed to make extra agents wait instead of failing (queueing above the limit of 8 was not measured).
- **Long real-app tasks.** `cua_wait_for` (poll instead of sleeping), produced-file reporting (`cua_act` `watch_dir`, `cua_files_changed`), `cua_file_dialog`, `cua_read_text` and a `failure_report` on every non-completed result; see [Working on real apps](#working-on-real-apps). `omarchy-agent-cua example list` / `example run <name>` runs the examples.
- **A top-bar widget** for Omarchy: live agent count and latency, a decider switcher, **Peek** at an agent's workspace, and **Stop All**.

## Measured results

Everything below was measured on one machine (8-core CPU, 62 GiB RAM, Hyprland 0.57.2, cua-driver 0.47.5, Chrome 159; details in [docs/BENCHMARKS.md](BENCHMARKS.md)). The machine was shared with other work during the final runs, so **the speed-ups are indicative, not a guarantee.** "Before" is the original code measured the same day, "after" is the final code. Each row is n=5 runs; every run is checked against the app's own ground truth (not just the agent's own report). Times are medians.

![Before/after benchmark chart](../assets/benchmarks.png)

| Flow (hybrid decider, n=5 each) | Before: pass, `cua_act` / total | After: pass, `cua_act` / total |
|---|---|---|
| GTK4 form, Tier 1 | 5/5, 2.93 s / 5.32 s | 5/5, 1.41 s / 1.91 s |
| Dark canvas, OCR only, Tier 1 | 5/5, 1.91 s / 3.61 s | 5/5, 1.16 s / 1.82 s |
| Qt6 form, sandbox | 5/5, 3.04 s / 5.13 s | 5/5, 1.68 s / 2.74 s |
| Chrome, local test page, sandbox | 5/5, 1.40 s / 3.76 s | 5/5, 0.60 s / 3.56 s |
| 3 concurrent agents (batch wall time) | 5/5, 8.89 s | 5/5, 4.25 s |
| 4 concurrent agents | 5/5, 14.33 s | 5/5, 4.65 s |
| 5 concurrent agents | 4/5, 15.66 s | 5/5, 5.33 s |
| 6 concurrent agents | 1/5, 38.85 s | 5/5, 6.23 s |
| 8 concurrent agents | not measured | 5/5, 7.83 s |

- "`cua_act`" is the one action-loop call. "Total" also includes launching the app, starting the MCP process and a final verify call.
- GTK4, Qt6 and OCR flows are roughly 1.9x to 2.8x faster in total time. The Chrome action loop is about 2.4x faster, but browser start-up dominates the Chrome total (about 1.1x to 1.4x faster depending on decider, with multi-second outliers in some runs).
- Two "trap" scenarios that a careless loop would pass falsely: a form that shows a validation error (`neg_validation`, the loop must report `error_indicated`) and a form whose layout shifts mid-way (`relayout`). Both passed 5/5.
- Decider accuracy on an 80-case test set written in one session (47 safety-critical cases), single pass. It was **not frozen before tuning**: the scorer was rewritten about 14 minutes after the "before" run on this same set, so the "after" numbers are optimistic and are not a clean held-out result. The offline-scorer "after" row was re-run on the current tree and is unchanged (63/80, 10 harmful); the hybrid and cloud rows were measured earlier and not re-run (they need a cloud key):

| Decider | Correct, before | Correct, after | Harmful errors before / after |
|---|---|---|---|
| Rule-based scorer (offline) | 36/80 | 63/80 | 28 / 10 |
| Hybrid (rules first, cloud model when unsure; needs a key) | 60/80 | 66/80 | 8 / 4 |
| Cloud model alone (unchanged) | 53/80 | 53/80 | 7 / 7 |

A "harmful error" is a wrong click or wrong text on a safety-critical case. Hybrid's confidently wrong shortcuts (cases where the rules answered without asking the model) went from 10 to 3.

- No screenshot-per-step vision-agent baseline was ever measured, so this project makes **no speed comparison with vision agents.**

All numbers trace to JSON files in [benchmarks/](../benchmarks/); [docs/BENCHMARKS.md](BENCHMARKS.md) lists the file and the exact command for each.

## Working on real apps

Long tasks on real applications (a CAD export, a slicer run, a web form with server round trips) need more than
click-and-type. These tools were added after six trial runs on real apps (see [Examples](#examples)):

| Tool | What it does |
|---|---|
| `cua_wait_for` | Poll until something is true instead of sleeping: `text_appears`, `text_disappears`, `element_enabled`, `window_title`, `window_title_gone`, `file_exists`, `file_stable` (with `stable_ms`); `timeout_ms`, `poll_ms`. Reads pixels (OCR) when the accessibility tree lacks the text. Returns `satisfied`, `timeout` (with the unmet conditions) or `error`. |
| `cua_act` `watch_dir` + `cua_files_changed` | Report the files an action produced (`created`, `modified`, `deleted`, `still_growing`). `cua_files_changed {directory}` returns a token; call it again with `token` for the diff. |
| `cua_file_dialog` | Types a path into a native open/save dialog and confirms it, completed only when the dialog closed (and a saved file is new or changed). Only windows titled like a chooser (starting with Open, Save, Export, ...) are used; ambiguity is refused. `strategy: "name_first"` for Qt dialogs whose path completer blocks input. |
| `cua_read_text` | OCR of a window or region (enhanced for small, low-contrast or light-on-colour text), or the browser page text, with an optional `contains` check. |
| `cua_act` `failure_report` | Every non-completed result explains itself: where it stopped, what it expected, what it saw, the top candidates it considered with scores, visible controls and text, a saved screenshot path and a suggested next step. |
| `cua_act` `dismiss_overlays`, `hover_before_click`, `track_windows` | Opt-in: close one unambiguous consent banner first; hover before clicking OCR targets in a sandbox (apps that only activate a widget after the pointer arrived); report windows the action opened or closed (`windows_opened`). |
| `cua_launch_app` `env` | Per-launch environment (for example a throwaway `HOME`) without a shell prefix. |

`cua_act` also types text that the goal states (`Type "x" into "Field"`) without `text_inputs`, refuses to type into the
wrong field (Password vs Confirm password), refuses to report `completed` when a typed field is still empty or a
validation message appeared, and escalates instead of repeating the same action three times.

## Examples

Six end-to-end examples ship with the plugin (`examples/`): a local web app QA run, a public-web lookup, FreeCAD (box
with a hole to STL), Blender (render to PNG), OrcaSlicer (slice to G-code) and three apps at once.

```bash
omarchy-agent-cua example list
omarchy-agent-cua example run freecad-box-stl --record /tmp/freecad.mp4
```

An example whose app is not installed prints `skipped: <app> not installed` and exits 0. Each one checks the result
against ground truth (the exported file, the rendered PNG, the page state), never against what the tool reported.
`python3 scripts/run_examples.py --reps 3` re-runs all of them and writes `benchmarks/real_world_examples.json`.

Measured on this machine (3 runs each, `benchmarks/real_world_examples.json`). The "native input calls" column counts
the individual native calls (click, type_text, press_key, hotkey; browser page-driving calls for the web cases) made instead of `cua_act`, counted the same way in every case:

| Case | Verdict | Passes/runs | Median s | Native input calls |
|---|---|---|---|---|
| webapp-qa | works with fallbacks | 3/3 | 9.7 | 1 (reload) |
| web-lookup | flaky | 2/3 | 53.7 | 2 (scroll, navigate) |
| freecad-box-stl | works with fallbacks | 3/3 | 37.2 | 42 (icon-only toolbar, workbench combo) |
| blender-render | works with fallbacks | 3/3 | 57.0 | 30 |
| orca-slice-stl | works with fallbacks | 3/3 | 95.2 | 2 (hotkey, popup-list click) |
| three-errands | works with fallbacks | 3/3 | 35.8 | 46 |


## Honest limitations

- **The offline decider is weak.** The rule-based scorer alone got 63/80 on the blind set with 10 harmful errors out of 47 safety-critical cases (28 before the fixes). Offline, it handled only 2/8 non-English UI cases, and "is it already done?" cases are also weak (5/8). Hybrid mode improves this to 66/80 with 4 harmful errors, but its numbers include calls to a cloud model, which needs a key. Treat offline mode as a convenience for simple, labelled UIs, not as something to trust with destructive actions.
- **n is small and the machine was loaded.** 5 runs per row, one machine, other work running. The decider set is a single pass of 80 cases. No claim is made about other hardware.
- **Some apps need the sandbox.** Qt 6 (for typing and right-click), Chromium/Electron and XWayland apps run in a Tier-2 nested Hyprland sandbox, not on a hidden workspace of your main desktop. Tier 1 (GTK) shares two hardware input seats on the main compositor.
- **Separate dependency.** You need `cua-driver` (0.47 or newer) and the separate `cua-hyprland-plugin` from Cua installed and working. This project does not include them.
- **Warm pool costs memory.** By default each MCP bridge keeps one pre-booted empty sandbox ready. One idle pooled sandbox measured about 176 MB of memory and about 0.2% of one core. Set `pool.size` to `0` to turn it off.
- **Idle cost.** The main `cua-driver.service` used about 1% to 3% of one core while idle (1.0% and 3.3% in the two runs).
- **Optional cloud endpoint in the default config.** The default config lists a cloud decider endpoint (`api.typesafe.ai`). It is used only when you provide an API key; with no key, a capability check recorded no non-loopback connection attempts. Loopback probes to local Ollama and OpenAI-compatible ports do happen.
- **Muscle-memory replay cache is opt-in and experimental.** It is off by default because it was not clearly faster (1.14x slower on one form, about 96 ms faster on another) and it cannot record OCR or pixel-targeted apps. See [docs/MEMORY.md](MEMORY.md).
- **Real-world apps: six cases, three runs each, five pass 3/3 and one is flaky (2/3).** Even the passing ones mostly need some native input (see the table in [Examples](#examples)). What the real-app trials showed the tool cannot do yet, by kind of UI:
  - *Popup menus and combo lists* (Qt, GTK and wx, for example FreeCAD's workbench selector and OrcaSlicer's profile list): the driver refuses input while a popup is open, so these need native input. `invoke_menu` also refuses Qt menubar items.
  - *Icon-only toolbars* (FreeCAD): there is no label or accessibility name to target, so every button is a scripted pixel click (42 of them in the FreeCAD case).
  - *Apps with no accessibility tree* (Blender): number fields, tabs and grey-on-grey widgets need pixel input, OCR reads only part of the UI, and `cua_act` escalated on them.
  - *Popup windows of wx apps* (OrcaSlicer): clicks fail with `foreground_unavailable`; the app's own buttons expose no enabled state, so slicing completion is a fixed wait.
  - *Single-glyph keys* (calculator operators + - x / =) are still not read by OCR.
  - *Apps that break under accessibility* (FreeCAD deadlocks with AT-SPI active; AT-SPI registry activation fails in nested sandboxes) and apps that crash under native Wayland (OrcaSlicer).
  - *Native browser UI*: the Chromium "Save password?" bubble cannot be dismissed.
  - *Window geometry and cursor*: X11 dialogs can be larger than the sandbox and `set_window_frame` has no effect on them. The agent cursor overlay is not rendered for X11/XWayland targets (it was not visible in the OrcaSlicer recording).
  - *Judging content*: `cua_verify` cannot judge whether a render or a slice is correct; the examples check the exported file instead.
  - Smaller quirks: the first click after an XWayland launch is ignored, `cua_launch_app` can return a splash-window id, and `action_error` ("prior focus not restored") can appear although the click landed.
  - The `hover_before_click` option and the portal-environment priming were not live-verified on their own, and the evidence is thin: 3 runs per case on one machine.
- **Early solo project.** Expect rough edges.

---

## Quick start

### Requirements

- Omarchy with Hyprland (0.57 or newer in testing) and the Quickshell plugin system
- `cua-driver` 0.47 or newer and `cua-hyprland-plugin` (installed separately)
- Python 3.11+. `Pillow` and `tesseract` are recommended for the OCR fallback.

### 1. Install

```bash
omarchy plugin add https://github.com/CJgarcia1229/omarchy-agent-cua.git --enable
~/.config/omarchy/plugins/io.github.cjgarcia1229.agent-cua/scripts/install.sh
omarchy-agent-cua doctor
```

From a local clone, run `./scripts/install.sh` instead. It needs no `sudo`: it puts `omarchy-agent-cua` and `omarchy-cua-mcp` in `~/.local/bin`, installs the bar plugin and a portable agent skill, and enables a `cua-driver.service` user unit if you do not already have one.

### 2. Connect your agent over MCP

Register `omarchy-cua-mcp` (installed at `~/.local/bin/omarchy-cua-mcp`) as an MCP server:

```json
{
  "mcpServers": {
    "cua-driver": {
      "command": "omarchy-cua-mcp",
      "args": []
    }
  }
}
```

The agent skill ([skill/SKILL.md](../skill/SKILL.md)) is installed to `~/.agents/skills/omarchy-agent-cua` so agents know when and how to use it.

### 3. Optional: choose a decider

The default is `hybrid`, which works offline (rules only) when no model is reachable. **Without a key or local model, hybrid behaves like the rule-based scorer: 63/80 on the test set with 10 harmful errors. The 66/80 and 4 harmful figures need a cloud model.**

```bash
# Local Ollama (add --num-gpu 0 for CPU only)
ollama pull qwen2.5:1.5b
omarchy-agent-cua decider set ollama --model qwen2.5:1.5b

# Any OpenAI-compatible server
omarchy-agent-cua decider set openai-compat --base-url http://127.0.0.1:8080/v1 --model local-model --api-key-env OPENAI_API_KEY

# Cloud model (TypeSafe Jev); the key file must be mode 0600
mkdir -p ~/.config/omarchy-agent-cua && chmod 700 ~/.config/omarchy-agent-cua
printf '%s' "$TYPESAFE_API_KEY" > ~/.config/omarchy-agent-cua/typesafe-key
chmod 600 ~/.config/omarchy-agent-cua/typesafe-key
omarchy-agent-cua decider set hybrid --primary typesafe-jev

omarchy-agent-cua decider bench     # compare the backends you have
omarchy-agent-cua status            # workspaces, sandboxes, sessions, pool
omarchy-agent-cua stop-all          # close everything the agents started
```

### Settings

Put overrides in `~/.config/omarchy-agent-cua/config.json`. Defaults below are read from `engine/config.py` and `engine/mcp_bridge.py`.

| Setting | Default | Meaning |
|---|---|---|
| `pool.size` | `1` (0 disables, capped at 4) | Pre-booted idle sandboxes kept per MCP bridge. Env `OMARCHY_CUA_POOL_SIZE` overrides it for one process. |
| `pool.idle_timeout_sec` | `300` | Unused pooled sandboxes are destroyed after this long. |
| `pool.refill_idle_sec` | `1.0` | Refill only after the bridge has been idle this long. |
| `pool.max_total` | `2` | Machine-wide cap on idle pooled sandboxes. |
| `pool.max_cpu_busy` | `0.85` | Skip refilling while the CPU is busier than this fraction. |
| `concurrency.max_active_acts` | `8` | Concurrent `cua_act` loops, machine-wide. Env `OMARCHY_CUA_MAX_ACTS`. |
| `concurrency.max_boots` | `3` | Concurrent sandbox boots, machine-wide. |
| `concurrency.tier1_seats` | `2` | Tier-1 agents sharing the main desktop's input seats. |
| `concurrency.queue_timeout_sec` | `120` | Extra agents queue this long, then get a `busy` refusal (`retryable: true`, nothing executed). Env `OMARCHY_CUA_QUEUE_TIMEOUT_SEC`. |
| `decider.mode` | `hybrid` | `hybrid`, `typesafe-jev`, `ollama`, `openai-compat` or `local-heuristic`. Env `OMARCHY_CUA_DECIDER`. |
| memory mode (`cua_act` argument `memory`) | `off` | Replay cache: `off`, `auto`, `record-only`, `replay-only`. Set per call; the code default is `DEFAULT_MEMORY_MODE = "off"`. |

---

## How it works

![Omarchy bar widget and Mission Control popup](../assets/showcase-hero.png)

1. **Isolation bridge (`omarchy-cua-mcp`).** Sits in front of `cua-driver`'s MCP server. It refuses foreground takeover on your main desktop, launches Tier-1 apps on hidden `name:cua-*` workspaces, and creates Tier-2 nested Hyprland sandboxes for apps that need them or when more than two agents run at once. Warm sandboxes are kept ready so a new one is handed out in milliseconds.
2. **Action loop (`cua_act`, `cua_locate`, `cua_verify`).** Reads the window, asks the decider for the next step, performs it, re-observes, and repeats until it can confirm the goal or must stop. Independent steps are batched, and the loop re-reads after steps that change the layout.
3. **Bar plugin.** An Omarchy top-bar widget fed by an atomic telemetry file (no polling), with a Mission Control popup.

<a id="decision-layer"></a>
**Decision layer.** The `local-heuristic` decider is a hand-written rule-based scorer, not a machine-learning model. `hybrid` runs the scorer first and only calls the configured model when the scorer's confidence or margin is low (defaults `0.88` and `0.34`), failing over to the scorer if no model is reachable.

<details>
<summary>Diagram and verification commands</summary>

```mermaid
flowchart LR
    S2["Your agent"] -->|stdio MCP| BR["Isolation bridge"]
    BR --> LOOP["Action loop<br/>cua_act, cua_locate, cua_verify"]
    LOOP --> PERC["Perception<br/>AT-SPI, browser CDP, OCR"]
    LOOP --> DEC["Decider<br/>hybrid, rules, Ollama, OpenAI-compatible, cloud"]
    BR --> T1["Tier 1: hidden workspaces<br/>name:cua-*"]
    BR --> T2["Tier 2: nested Hyprland sandboxes"]
    LOOP -.-> TEL["telemetry.json"]
    TEL -.-> BAR["Omarchy bar plugin"]
```

```bash
python3 scripts/audit_privacy.py
python3 -m unittest discover -s tests
omarchy plugin validate .
python3 tests/run_blind_cases_v2.py --reps 1 --out /tmp/blind.json
python3 tests/e2e_benchmark.py --reps 5
python3 tests/verify_capabilities.py --idle-seconds 60
```

</details>

## Security and privacy

See [SECURITY.md](../SECURITY.md). In short: foreground takeover is blocked on the main desktop; API keys are never written to config or telemetry and key files must be mode `0600`, owned by you and not symlinks; remote endpoints must be `https://` (or loopback `http://`); the plugin UI renders plain text only and its helper takes a strict allowlist of commands.

---

## Credits and disclaimer

`omarchy-agent-cua` is an **independent, unofficial, MIT-licensed community project.** It is not affiliated with, sponsored by or endorsed by Cua AI, Inc., Omarchy, Hyprland, Ollama or TypeSafe AI. It does not redistribute `cua-driver` or `cua-hyprland-plugin`; it drives your locally installed copies through their public CLI, MCP and plugin interfaces.

- [Cua Driver by trycua](https://github.com/trycua/cua) (MIT): the accessibility and multi-seat input engine this builds on
- [Hyprland](https://hypr.land/): the Wayland compositor, including nested headless outputs
- [Omarchy](https://omarchy.org/): the Linux desktop and Quickshell plugin framework
- [TypeSafe AI](https://typesafe.ai/) and [Ollama](https://ollama.com/): optional decider backends

## License

[MIT](../LICENSE)
