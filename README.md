# Agent CUA for Omarchy (`omarchy-agent-cua`)

**Let AI agents use real Linux desktop apps in the background — without ever stealing your mouse, keyboard, active window, or Hyprland workspace layout.**

An open-source Omarchy 4 shell plugin, MCP isolation bridge, and ultra-fast pluggable System-1 decision layer built on top of [Cua Driver](https://github.com/trycua/cua) and [Hyprland](https://hypr.land/).

![Agent CUA in Action — Live Speed Comparison & 3-Agent Parallel Demo](assets/demo-preview.gif)

> **Watch full 1280×720 HD video:** [assets/demo.mp4](assets/demo.mp4) — *100% live isolated Hyprland recordings of real apps (`kitty`, Google Chrome, Omarchy `omawrite`, Omarchy `omacalc`) showing: (1) Before vs After desktop hijacking, (2) 3-way real Chrome speed race, and (3) Cross-app workflow + native Omarchy Mission Control HUD.*

---

## Why Use This?

Desktop AI agents are normally frustrating on a real workstation because they fight you for control of your screen and take forever clicking through menus one LLM turn at a time.

| Everyday Task | Without `omarchy-agent-cua` | With `omarchy-agent-cua` |
|---|---|---|
| **Agent opens an app** | Pops up on your active workspace and shifts your tiled windows | Launches silently on a hidden workspace (`name:cua-*`) — invisible unless you click **Peek** |
| **Agent clicks & types** | Hijacks your physical mouse cursor and keyboard focus mid-sentence | Uses dedicated background seats or a private mini-desktop sandbox; your cursor never moves |
| **Multi-step UI form** | 4–10 slow vision-model turns (~7–25 s, burning vision tokens) | **1 tool call, ~1.2 s** using a local/hybrid System-1 decision model (works 100% offline too) |
| **Qt 6, Electron, XWayland, or 3+ agents** | Hits background-input limits or collides over compositor seats | Auto-routes into private GPU-accelerated nested Hyprland sandboxes — unlimited parallel agents |
| **Visibility & Kill Switch** | Hidden background processes with no quick control | Native **Omarchy top-bar HUD** showing active agents, latency, live model switcher, **Peek**, and **Stop All** |

---

## How It Works (in 3 Simple Pieces)

![Agent CUA Omarchy Bar Plugin and Mission Control HUD](assets/showcase-hero.png)

1. **Safe Isolation Guardrails (`omarchy-cua-mcp`)**
   Sits cleanly in front of `cua-driver`'s MCP server. It blocks foreground takeover on your main desktop, launches Tier-1 apps on hidden named workspaces (`name:cua-*`), and spins up Tier-2 private nested Hyprland sandboxes when an app needs full Qt 6 keyboard, Chromium/Electron, XWayland, or 3+ parallel workers.
2. **Pluggable Fast Decision Engine (`cua_act`, `cua_locate`, `cua_verify`)**
   Instead of making your main coding agent (Claude, Codex, Gemini, Cursor, etc.) take 5 screenshots to click 4 buttons, it hands the goal to a fast System-1 loop backed by **any decision model you choose**:
   - **`Hybrid`** *(default)* — `<1 ms` local fast-path for obvious buttons/inputs, automatically escalating ambiguous steps to your neural model with offline failover.
   - **`Local`** — 100% offline deterministic scorer (`0.1 ms`, 0 GPU, $0).
   - **`Ollama`** — 100% local LLM (`/api/chat` with strict GBNF JSON-schema output, supports GPU or `--num-gpu 0` CPU mode).
   - **`OpenAI-Compat`** — Any local or cloud endpoint (`llama-server`, vLLM, LM Studio, Groq, Cerebras, OpenRouter, OpenAI).
   - **`TypeSafe Jev`** — Cloud System-1 API (`jev-latest`, HTTP Keep-Alive, ~90 ms).
3. **Zero-CPU Omarchy Top-Bar Plugin (`Agent CUA`)**
   Sits quietly in your Omarchy bar (`󰚩`). Watches atomic telemetry via `WatchedFile` (zero polling while idle), lights up with live agent count + avg latency while agents work, and opens a **Mission Control** popup to switch decision models, **Peek** at an agent workspace, or hit **Stop All**.

---

## Measured Speed Benchmarks

![Measured System-1 and Live Multi-Agent Benchmarks](assets/benchmarks.png)

- **System-1 Decision Suite (8 UI cases)**: `Hybrid` hits **100% accuracy at 35.4 ms avg (0 ms p50)**; `Local` runs **100% offline at 0.1 ms avg (87.5%)**; `TypeSafe Jev` hits **100% at 91.9 ms avg**.
- **Real Google Chrome 6-Step Web Form** *(open form, fill title + assignee, select dropdown, tick checkbox, submit #421)*: **1.40 s** (`Hybrid`, `9 ms` decider, `6/6` fast-path) vs **2.62 s** (`TypeSafe Jev`, `681 ms` decider) vs **~9.6 s** (6-turn vision loop).
- **Tier-1 GTK4 4-Step Flow** *(tab switch + hidden checkbox OCR + text input + export)*: **1.23 s** (`Hybrid`, `3 ms` decider) · **1.51 s** (`Local`, 100% offline, `2 ms` decider).
- **Zero-AT-SPI Dark Canvas** *(colored buttons, no accessibility tree)*: **1.78 s** (`1 step`, `1 ms` decider via dark-mode OCR).
- **Tier-2 Qt 6 GPU Sandbox** *(full isolated typing + export)*: **3.16 s** (`2 steps`, `158 ms` decider).
- **3 Concurrent Agents in Parallel** *(2× Tier-1 GTK4 + 1× Tier-2 Qt 6)*: **3/3 PASS in 7.44 s** with **0 changes to the user's active window or workspace**.

Full profiling notes and reproduction commands live in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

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
# Local Ollama (100% private, GBNF JSON-schema constrained; add --num-gpu 0 for CPU-only)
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

- **Desktop safety**: Hard-blocks `bring_to_front`, `escalate_session`, and `delivery_mode="foreground"` on your main Hyprland desktop.
- **Zero leaked secrets**: API keys are never written to `config.json` or `telemetry.json`; key files require strict `0600` non-symlink ownership; remote endpoints enforce `https://` or loopback `http://`.
- **Safe Quickshell UI**: Every QML text node uses `PlainText.qml` (`textFormat: Text.PlainText`), dynamic tooltips pass through `TextSanitizer.js`, and `plugin-helper.py` uses an explicit argv interface with a strict command allowlist (zero shell interpolation).

---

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
    TEL -.->|WatchedFile 0% idle CPU| BAR["Omarchy 4 Bar Plugin"]
```

```bash
python3 scripts/audit_privacy.py              # Privacy, secret & QML safety scan
python3 -m unittest discover -s tests -v      # Unit, mock-LLM & security tests
omarchy plugin validate .                     # Omarchy manifest & symlink check
python3 tests/e2e_benchmark.py                # Live isolated desktop E2E suite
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
