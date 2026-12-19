# Agent CUA (`omarchy-agent-cua`)

**AI coding agents can use real Linux desktop apps in the background. Your mouse, keyboard focus, active window and tiling layout are left alone, and a multi-step UI task is one tool call.**

Normally a desktop-driving agent fights you for the screen: windows pop up on your workspace, clicks land in whatever you are typing into, and the agent needs one round trip per click. This project runs the agent's apps on hidden Hyprland workspaces, or inside a private nested Hyprland desktop (a "sandbox"), and gives the agent a single tool, `cua_act`, that takes a goal such as "fill in the form and submit it" and carries out the whole sequence locally. It talks to the agent over MCP, so it works with Claude Code, Codex, Cursor, OpenCode and other MCP clients.

![Agent CUA in action: isolated multi-app demo](assets/demo-preview.gif)

[![Each agent gets its own cursor; click to play the demo video](assets/demo-poster.png)](assets/demo.mp4)

> **Demo video:** [assets/demo.mp4](assets/demo.mp4) (about 30 s, no sound). It is composited from real recordings made in isolated nested sandboxes: a normal app launch wrecking a tiled layout, three agents working beside an untouched coding session, one `cua_act` Chrome form run next to a rejected-input run that reports `error_indicated`, and the measured numbers (single-run times on screen are labelled as such, with the n=5 median beside them) from [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

This is an early, solo-developer project. It is independent and unofficial (see [Credits](#credits-and-disclaimer)).

---

## What you get

- **Background apps.** Apps launch on hidden `name:cua-*` workspaces (Tier 1) or inside private nested Hyprland sandboxes (Tier 2). A capability check recorded 41 samples with 0 changes to your active window, 0 to the active workspace on any monitor, 0 to the cursor position, and no agent window focused or on a visible workspace in any of the 41 samples (point samples; a brief change between polls would not be seen).
- **Foreground takeover refused.** `bring_to_front`, `escalate_session` and `delivery_mode="foreground"` are blocked on your main desktop by the MCP bridge.
- **One call per task.** `cua_act` runs a multi-step goal (click, type, select, tick, submit) in a local loop and only reports `completed` after an observation taken after the last action confirms it. If the app shows an error it reports `error_indicated`, and if it is unsure it reports `unconfirmed` or escalates, rather than claiming success.
- **Three ways to see the screen.** Accessibility tree (AT-SPI), browser DevTools protocol for Chromium, and OCR for apps with no accessibility tree.
- **Pluggable decider.** The step-by-step choice of what to click can come from a hand-written rule-based scorer (offline, no model), a local Ollama model, any OpenAI-compatible server, a cloud model (TypeSafe Jev), or `hybrid`, which uses the rules first and calls a model only when the rules are unsure. See [Decision layer](#decision-layer).
- **Several agents at once.** Tested with up to 8 concurrent agents on an 8-core machine, with a machine-wide queue designed to make extra agents wait instead of failing (queueing above the limit of 8 was not measured).
- **A top-bar widget** for Omarchy: live agent count and latency, a decider switcher, **Peek** at an agent's workspace, and **Stop All**.

## Measured results

Everything below was measured on one machine (8-core CPU, 62 GiB RAM, Hyprland 0.57.2, cua-driver 0.47.5, Chrome 159; details in [docs/BENCHMARKS.md](docs/BENCHMARKS.md)). The machine was shared with other work during the final runs, so **the speed-ups are indicative, not a guarantee.** "Before" is the original code measured the same day, "after" is the final code. Each row is n=5 runs; every run is checked against the app's own ground truth (not just the agent's own report). Times are medians.

![Before/after benchmark chart](assets/benchmarks.png)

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

All numbers trace to JSON files in [benchmarks/](benchmarks/); [docs/BENCHMARKS.md](docs/BENCHMARKS.md) lists the file and the exact command for each.

## Honest limitations

- **The offline decider is weak.** The rule-based scorer alone got 63/80 on the blind set with 10 harmful errors out of 47 safety-critical cases (28 before the fixes). Offline, it handled only 2/8 non-English UI cases, and "is it already done?" cases are also weak (5/8). Hybrid mode improves this to 66/80 with 4 harmful errors, but its numbers include calls to a cloud model, which needs a key. Treat offline mode as a convenience for simple, labelled UIs, not as something to trust with destructive actions.
- **n is small and the machine was loaded.** 5 runs per row, one machine, other work running. The decider set is a single pass of 80 cases. No claim is made about other hardware.
- **Some apps need the sandbox.** Qt 6 (for typing and right-click), Chromium/Electron and XWayland apps run in a Tier-2 nested Hyprland sandbox, not on a hidden workspace of your main desktop. Tier 1 (GTK) shares two hardware input seats on the main compositor.
- **Separate dependency.** You need `cua-driver` (0.47 or newer) and the separate `cua-hyprland-plugin` from Cua installed and working. This project does not include them.
- **Warm pool costs memory.** By default each MCP bridge keeps one pre-booted empty sandbox ready. One idle pooled sandbox measured about 176 MB of memory and about 0.2% of one core. Set `pool.size` to `0` to turn it off.
- **Idle cost.** The main `cua-driver.service` used about 1% to 3% of one core while idle (1.0% and 3.3% in the two runs).
- **Optional cloud endpoint in the default config.** The default config lists a cloud decider endpoint (`api.typesafe.ai`). It is used only when you provide an API key; with no key, a capability check recorded no non-loopback connection attempts. Loopback probes to local Ollama and OpenAI-compatible ports do happen.
- **Muscle-memory replay cache is opt-in and experimental.** It is off by default because it was not clearly faster (1.14x slower on one form, about 96 ms faster on another) and it cannot record OCR or pixel-targeted apps. See [docs/MEMORY.md](docs/MEMORY.md).
- **Real-world apps are untested at scale.** Benchmarks use small local forms and a local test page, not real websites with logins or slow pages.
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

The agent skill ([skill/SKILL.md](skill/SKILL.md)) is installed to `~/.agents/skills/omarchy-agent-cua` so agents know when and how to use it.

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

![Omarchy bar widget and Mission Control popup](assets/showcase-hero.png)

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

See [SECURITY.md](SECURITY.md). In short: foreground takeover is blocked on the main desktop; API keys are never written to config or telemetry and key files must be mode `0600`, owned by you and not symlinks; remote endpoints must be `https://` (or loopback `http://`); the plugin UI renders plain text only and its helper takes a strict allowlist of commands.

---

## Credits and disclaimer

`omarchy-agent-cua` is an **independent, unofficial, MIT-licensed community project.** It is not affiliated with, sponsored by or endorsed by Cua AI, Inc., Omarchy, Hyprland, Ollama or TypeSafe AI. It does not redistribute `cua-driver` or `cua-hyprland-plugin`; it drives your locally installed copies through their public CLI, MCP and plugin interfaces.

- [Cua Driver by trycua](https://github.com/trycua/cua) (MIT): the accessibility and multi-seat input engine this builds on
- [Hyprland](https://hypr.land/): the Wayland compositor, including nested headless outputs
- [Omarchy](https://omarchy.org/): the Linux desktop and Quickshell plugin framework
- [TypeSafe AI](https://typesafe.ai/) and [Ollama](https://ollama.com/): optional decider backends

## License

[MIT](LICENSE)
