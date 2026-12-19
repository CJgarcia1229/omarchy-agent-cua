# Agent CUA for Omarchy (`omarchy-agent-cua`)

**Let AI agents use real Linux desktop apps in the background — without stealing your active window, keyboard focus, or Hyprland workspace layout.**

An open-source Omarchy 4 shell plugin, MCP isolation bridge, and pluggable System-1 decision layer built on top of [Cua Driver](https://github.com/trycua/cua) and [Hyprland](https://hypr.land/).

![Agent CUA in Action — Isolated Multi-App Demo](assets/demo-preview.gif)

> **Watch full 1280×720 HD video:** [assets/demo.mp4](assets/demo.mp4) — *a composited demo built from recordings of real apps running in isolated nested Hyprland sandboxes (`kitty`, Google Chrome, Omarchy `omawrite`, Omarchy `omacalc`). Note: the video was captured during an earlier single-run session and displays outdated single-run timings and an unmeasured vision-loop estimate; see [Measured Benchmarks](#measured-benchmarks) and [docs/BENCHMARKS.md](docs/BENCHMARKS.md) for current 5-repetition reproducible measurements.*

---

## Why Use This?

Desktop AI agents are normally frustrating on a real workstation because they fight you for control of your screen and click through menus one LLM turn at a time.

| Everyday Task | Without `omarchy-agent-cua` | With `omarchy-agent-cua` |
|---|---|---|
| **Agent opens an app** | Pops up on your active workspace and shifts your tiled windows | Launches silently on a hidden workspace (`name:cua-*`) — invisible unless you click **Peek** |
| **Agent clicks & types** | Hijacks your active window and keyboard focus mid-sentence | Uses dedicated background seats or a private mini-desktop sandbox; active window and monitor workspaces stay unchanged |
| **Multi-step UI form** | One screenshot and one vision-model turn per click | **1 tool call** (1.40 s median on the Chrome 6-step local test page; 2.20–2.93 s median on the GTK4 4-step flow) using a rule-based fast path with optional model escalation |
| **Qt 6, Electron, XWayland, or 3+ agents** | Hits background-input limits or collides over compositor seats | Auto-routes into private GPU-accelerated nested Hyprland sandboxes — tested with 3–6 concurrent agents (5/5 pass at 3–4 agents; degrades at 5–6 under host contention) |
| **Visibility & Kill Switch** | Hidden background processes with no quick control | Native **Omarchy top-bar HUD** showing active agents, latency, live model switcher, **Peek**, and **Stop All** |

---

## How It Works (in 3 Simple Pieces)

![Agent CUA Omarchy Bar Plugin and Mission Control HUD](assets/showcase-hero.png)

1. **Safe Isolation Guardrails (`omarchy-cua-mcp`)**
   Sits cleanly in front of `cua-driver`'s MCP server. It blocks foreground takeover on your main desktop, launches Tier-1 apps on hidden named workspaces (`name:cua-*`), and spins up Tier-2 private nested Hyprland sandboxes when an app needs full Qt 6 keyboard, Chromium/Electron, XWayland, or 3+ parallel workers.
2. **Pluggable Fast Decision Engine (`cua_act`, `cua_locate`, `cua_verify`)**
   Instead of making your main coding agent (Claude, Codex, Gemini, Cursor, etc.) take 5 screenshots to click 4 buttons, it hands the goal to a System-1 loop backed by **any decision model you choose**:
   - **`Hybrid`** *(default)* — `<1 ms` local rule-based fast-path for unambiguous buttons/inputs, escalating ambiguous steps to your primary neural model with automatic offline failover.
   - **`Local`** — fully offline rule-based scorer (`0.3 ms` median, 0 GPU, $0).
   - **`Ollama`** — local LLM (`/api/chat` with strict GBNF JSON-schema output, supports GPU or `--num-gpu 0` CPU mode; latency depends on local VRAM/CPU).
   - **`OpenAI-Compat`** — any local or cloud endpoint (`llama-server`, vLLM, LM Studio, Groq, Cerebras, OpenRouter, OpenAI).
   - **`TypeSafe Jev`** — cloud System-1 API (`jev-latest` / `jev-1.14.0`, HTTP Keep-Alive, ~84 ms median).
3. **Event-Driven Omarchy Top-Bar Plugin (`Agent CUA`)**
   Sits quietly in your Omarchy bar (`󰚩`). Watches atomic telemetry via `WatchedFile` (0 `plugin-helper.py` spawns and 0 `telemetry.json` writes over 60 s idle; host `cua-driver.service` averaged 1.01% of 1 CPU core while idle), lights up with live agent count + avg latency while agents work, and opens a **Mission Control** popup to switch decision models, **Peek** at an agent workspace, or hit **Stop All**.

---

## Measured Benchmarks

All figures below were measured on **2026-12-18** over **5 repetitions** per row and decider (`Intel Core i7-9700F`, `NVIDIA GeForce RTX 2060 SUPER 8 GiB`, `62 GiB RAM`, `Omarchy 4`, `Hyprland 0.57.2`, `cua-driver 0.47.5`, `Google Chrome 159.0.8154.112`). Raw JSON outputs live in [benchmarks/results.json](benchmarks/results.json).

![Measured System-1 and Live Isolated E2E Benchmarks](assets/benchmarks.png)

- **System-1 Decision Suite (8 tuned + 36 held-out cases, `n=5` reps)**:
  - **`Local` (`heuristic-v1`, offline rule-based scorer)**: **7/8 (87.5%)** on the tuned set, **16/36 (44.4%)** on held-out — `0.30 ms` median (`0.03–1.67 ms`).
  - **`Hybrid` (`heuristic-v1` + `jev-1.14.0`)**: **8/8 (100.0%)** on the tuned set (`0.39 ms` median, 75.0% bypass), **32/36 (88.9%)** on held-out (`79.0 ms` median / `63.7 ms` avg, 30.6% bypass).
  - **`TypeSafe Jev` (`jev-1.14.0`, HTTPS Keep-Alive)**: **8/8 (100.0%)** on the tuned set (`84.1 ms` median), **33/36 (91.7%)** on held-out (`84.4 ms` median / `89.1 ms` avg).
- **Google Chrome 6-Step Form, local test page (`n=5` reps)** *(open form, fill title + assignee, select dropdown, tick checkbox, submit #421)*:
  - `Hybrid`: **5/5 PASS**, **1.40 s** median `cua_act` (`1.36–1.85 s`, `9 ms` decider, `6/6` fast-path; `3.76 s` median including browser launch & verify).
  - `Local`: **5/5 PASS**, **1.49 s** median `cua_act` (`1.40–1.64 s`, `12 ms` decider, `6/6` fast-path).
  - `TypeSafe Jev`: **0/5 PASS** (`3.57 s` median; known engine issue — `cua_loop.py` only dispatches `browser_select` on `type_into_candidate`, while `jev-1.14.0` emits `click_candidate` on `<select>` comboboxes).
- **Tier-1 GTK4 4-Step Flow (`n=5` reps)** *(tab switch + hidden checkbox OCR + text input + export)*:
  - `Local`: **5/5 PASS**, **2.20 s** median `cua_act` (`2.05–2.79 s`, `5 ms` decider, `5/5` fast-path).
  - `Hybrid`: **5/5 PASS**, **2.93 s** median `cua_act` (`2.24–3.47 s`, `9 ms` decider, `5/5` fast-path).
  - `TypeSafe Jev`: **3/5 PASS**, **2.90 s** median `cua_act` (`1.28–3.74 s`, `617 ms` decider; 2 runs escalated early at step 2).
- **Zero-AT-SPI Dark Canvas OCR (`n=5` reps)** *(colored button, no accessibility tree)*:
  - `Hybrid`: **5/5 PASS**, **1.91 s** median `cua_act` (`1.82–2.30 s`, `1 step`, `2 ms` decider).
  - `Local`: **5/5 PASS**, **2.12 s** median `cua_act` (`1.97–2.28 s`, `1 step`, `2 ms` decider).
  - `TypeSafe Jev`: **5/5 PASS**, **3.62 s** median `cua_act` (`3.44–4.04 s`, `2 steps`, `288 ms` decider).
- **Tier-2 Qt 6 GPU Sandbox (`n=5` reps)** *(full isolated typing + Apply)*:
  - `Hybrid`: **5/5 PASS**, **3.04 s** median `cua_act` (`3.01–5.24 s`, `2 steps`, `2 ms` decider).
  - `Local`: **5/5 PASS**, **3.31 s** median `cua_act` (`2.96–4.00 s`, `2 steps`, `2 ms` decider).
  - `TypeSafe Jev`: **5/5 PASS**, **4.85 s** median `cua_act` (`3.59–5.06 s`, `3 steps`, `369 ms` decider).
- **Concurrent Multi-Agent Scaling (`n=5` reps, `Hybrid`, 2× Tier-1 GTK4 + (N−2)× Tier-2 Qt 6)**:
  - **3 agents**: **5/5 PASS**, **8.89 s** median total batch wall time (`8.18–9.50 s`; `Local`: **5/5 PASS**, **9.67 s** median).
  - **4 agents**: **5/5 PASS**, **14.33 s** median (`7.47–23.06 s`).
  - **5 agents**: **4/5 PASS**, **15.66 s** median (`11.38–27.19 s`; 1 Qt 6 sandbox dropped typing under load).
  - **6 agents**: **1/5 PASS**, **38.85 s** median (`30.55–49.11 s`; degrades under host CPU/compositor contention).
- **Vision-loop baseline**: No screenshot-per-step vision-model baseline was measured on this host (no OpenAI-compatible vision server was configured, and local Ollama `llava:latest` timed out with ~2.5 GiB free VRAM available during desktop use). No speed-up multiple is claimed.

Full tables, capability verification results (a)–(e), known issues, and exact reproduction commands live in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

---

## Quick Start

### Requirements

- **Omarchy 4** with **Hyprland** (`0.57+`) and the Quickshell plugin system
- **Cua Driver** (`cua-driver >= 0.47`) and `cua-hyprland-plugin` (MIT-licensed, installed separately via Omarchy / Arch packages)
- Python 3.11+ (`Pillow` + `tesseract` recommended for dark-mode OCR fallback)

### 1. Install the Omarchy Plugin & Runtime (Zero `sudo`)

```bash
omarchy plugin add https://github.com/CJgarcia1229/omarchy-agent-cua.git --enable
~/.config/omarchy/plugins/io.github.cjgarcia1229.agent-cua/scripts/install.sh
omarchy-agent-cua doctor
```

*(From a local git clone, run `./scripts/install.sh` directly.)*

### 2. Connect Your AI Coding Agent via MCP

Register `~/.local/bin/omarchy-cua-mcp` in Claude Code, Codex, Cursor, T3 Code, OpenCode, or Gemini/Antigravity:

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

A portable agent skill ([skill/SKILL.md](skill/SKILL.md)) is automatically installed to `~/.agents/skills/omarchy-agent-cua` so agents know when and how to use desktop automation proactively.

### 3. Pick Any Decision Model (Optional — Works Offline Out of the Box!)

Switch live from the top-bar popup or CLI:

```bash
# Local Ollama (private, GBNF JSON-schema constrained; add --num-gpu 0 for CPU-only)
ollama pull qwen2.5:1.5b
omarchy-agent-cua decider set ollama --model qwen2.5:1.5b

# Any OpenAI-compatible server (llama-server, vLLM, LM Studio, Groq, OpenRouter)
omarchy-agent-cua decider set openai-compat \
  --base-url http://127.0.0.1:8080/v1 \
  --model local-model \
  --api-key-env OPENAI_API_KEY

# TypeSafe Jev (cloud System-1, paired with <1 ms Hybrid fast-bypass)
mkdir -p ~/.config/omarchy-agent-cua && chmod 700 ~/.config/omarchy-agent-cua
printf '%s' "$TYPESAFE_API_KEY" > ~/.config/omarchy-agent-cua/typesafe-key
chmod 600 ~/.config/omarchy-agent-cua/typesafe-key
omarchy-agent-cua decider set hybrid --primary typesafe-jev

# Benchmark your available backends side-by-side
omarchy-agent-cua decider bench
```

---

## Security & Privacy

See [SECURITY.md](SECURITY.md) for the full threat model:

- **Desktop safety**: Hard-blocks `bring_to_front`, `escalate_session`, and `delivery_mode="foreground"` on your main Hyprland desktop (verified by `tests/verify_capabilities.py`).
- **Zero leaked secrets**: API keys are never written to `config.json` or `telemetry.json`; key files require strict `0600` non-symlink ownership; remote endpoints enforce `https://` or loopback `http://`. With no API key configured, `hybrid` mode sends zero remote network traffic.
- **Safe Quickshell UI**: Every QML text node uses `PlainText.qml` (`textFormat: Text.PlainText`), dynamic tooltips pass through `TextSanitizer.js`, and `plugin-helper.py` uses an explicit argv interface with a strict command allowlist (zero shell interpolation).

---

### Warm sandbox pool and concurrency gates

Booting a Tier-2 sandbox costs about half a second of wall time. Each MCP bridge keeps `pool.size`
(default `1`, `0` disables) pre-booted, empty sandboxes ready, so `cua_sandbox_create` and
`cua_launch_browser` hand one out in a few milliseconds and refill in the background.

- Lazy: nothing boots until the agent first asks for a sandbox, and it only refills while the bridge is idle
  and the machine is not oversubscribed (`pool.max_cpu_busy`).
- Never leaks: pooled sandboxes are destroyed on bridge exit, by `omarchy-agent-cua stop-all` (which also
  stops live bridges from refilling), after `pool.idle_timeout_sec` unused, and by a sweep when their owner
  process has died. A machine-wide cap (`pool.max_total`) bounds idle ones.
- Invisible and honest: they live on hidden named workspaces, never appear in `sandboxes`/telemetry as active
  agents (status reports them under `pool`), and a handed-out sandbox is verified to have zero windows first.
  Browsers always start on a fresh throwaway profile, so no state carries between agents.
- Cost of one idle pooled sandbox: see `docs/BENCHMARKS.md` section 2c (about 175 MB PSS, ~0.3% of one core).

`concurrency.max_active_acts`, `concurrency.max_boots` and `concurrency.tier1_seats` bound the machine-wide
load. Extra agents queue (up to `concurrency.queue_timeout_sec`) instead of failing, then get a clean
`status: "busy"` refusal with `retryable: true` and nothing executed. Set them in
`~/.config/omarchy-agent-cua/config.json`; `OMARCHY_CUA_POOL_SIZE` overrides the pool size for one process.

## Architecture (For Power Users)

<details>
<summary>Expand system diagram & verification commands</summary>

```mermaid
flowchart LR
    S2["Frontier Agent (System 2)"] -->|stdio MCP| BR["MCP Bridge Guardrails"]
    BR --> LOOP["System-1 Engine<br/>cua_act · cua_locate · cua_verify"]
    LOOP --> PERC["3-Channel Perception<br/>AT-SPI · Browser CDP · 2-Pass OCR"]
    LOOP --> DEC["Pluggable Decision Router<br/>Hybrid · Local · Ollama · OpenAI · Jev"]
    BR --> T1["Tier 1: Silent Named Workspaces<br/>name:cua-*"]
    BR --> T2["Tier 2: GPU Nested Hyprland<br/>HEADLESS-1 60Hz · WL + X11"]
    LOOP -.->|atomic 0600 JSON| TEL["telemetry.json"]
    TEL -.->|WatchedFile, no polling| BAR["Omarchy 4 Bar Plugin"]
```

```bash
python3 scripts/audit_privacy.py                                  # Privacy, secret & QML safety scan
python3 -m unittest discover -s tests -v                          # Unit, mock-LLM & security tests
omarchy plugin validate .                                         # Omarchy manifest & symlink check
python3 tests/decider_benchmark.py --reps 5                       # Tuned (8) + held-out (36) decider suite
python3 tests/e2e_benchmark.py --reps 5                           # Live isolated desktop E2E suite
python3 tests/verify_capabilities.py --idle-seconds 60            # Isolation, refusal, idle CPU & cleanup checks
```

</details>

---

## Credits & Disclaimer

`omarchy-agent-cua` is an **independent, unofficial MIT-licensed community plugin**. It is **not affiliated with, sponsored by, or endorsed by** Cua AI, Inc., Omarchy, Hyprland, Ollama, or TypeSafe AI.

It does not redistribute any upstream `cua-driver` or `cua-hyprland-plugin` binaries or source code; it orchestrates your locally installed tools via their public CLI, MCP, and plugin interfaces:

- **[Cua (`trycua/cua`)](https://github.com/trycua/cua)** (MIT) — `cua-driver` & `cua-hyprland-plugin` accessibility and multi-seat input engine
- **[Omarchy](https://omarchy.org/)** — Linux desktop and Quickshell plugin framework
- **[Hyprland](https://hypr.land/)** — Wayland compositor and nested `HEADLESS-1` output support
- **[TypeSafe AI](https://typesafe.ai/)** & **[Ollama](https://ollama.com/)** — Optional System-1 and local model backends

## License

[MIT](LICENSE)
