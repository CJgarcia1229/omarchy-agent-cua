# Agent CUA for Omarchy (`omarchy-agent-cua`)

**Isolated multi-agent computer use, pluggable System-1 decision models, and a native Omarchy 4 Mission Control bar plugin.**

Let multiple AI agents operate real Linux desktop apps (GTK 3/4, Qt 6, Electron, Chromium, XWayland, creative tools) concurrently in the background—**without ever stealing your physical cursor, keyboard focus, active window, or workspace layout.**

![Agent CUA for Omarchy Showcase](assets/showcase-hero.png)

---

## Why This Exists

Out-of-the-box desktop automation breaks down fast when you actually use your workstation:

- Bare app launches hijack your active Hyprland workspace and shift your tiled windows.
- Foreground clicks and typing steal your mouse cursor and keyboard mid-sentence.
- Frontier vision-click loops burn 5–10 slow LLM turns just to switch a tab, tick a checkbox, fill an input, and click Export.
- Qt 6 keyboard input, Electron/Chromium windows, XWayland apps, and 3+ concurrent agents hit compositor seat limits.

`omarchy-agent-cua` solves all four with a two-tier Hyprland isolation architecture, a pluggable System-1 decision engine (**use TypeSafe Jev, local Ollama, any OpenAI-compatible model, or 100% offline `<1 ms` heuristics**), and a zero-CPU-polling Omarchy top-bar Mission Control plugin.

---

## Architecture

```mermaid
flowchart LR
    S2["Frontier Agent (System 2)<br/>Claude / Codex / T3 / Cursor / Gemini"] -->|stdio MCP| BR["MCP Bridge Guardrails<br/>Blocks main-desktop focus steal"]
    BR --> LOOP["System-1 Engine<br/>cua_act / cua_locate / cua_verify"]
    LOOP --> PERC["3-Channel Perception<br/>AT-SPI · Browser CDP · 2-Pass Dark OCR"]
    LOOP --> DEC["Pluggable Decision Router<br/>Hybrid · Jev · Ollama · OpenAI · Local"]
    BR --> T1["Tier 1: Silent Named Workspaces<br/>name:cua-* · 2 Hardware Seats"]
    BR --> T2["Tier 2: GPU Nested Hyprland Sandboxes<br/>HEADLESS-1 60Hz · Private D-Bus/AT-SPI/X11"]
    LOOP -.->|atomic 0600 JSON| TEL["telemetry.json"]
    TEL -.->|WatchedFile 0% idle CPU| BAR["Omarchy 4 Top-Bar Plugin<br/>Live HUD · Peek · Switch Model · Stop All"]
```

### Two-Tier Non-Disruptive Isolation

| Tier | Mechanism | Best For | User Disruption |
|---|---|---|---|
| **Tier 1 — Silent Named Workspaces** | Hyprland Lua `hl.dsp.exec_cmd` onto hidden `name:cua-<slot>` workspaces (negative IDs, skipped by the top bar) + 2 compositor seats (`cua-hyprland-plugin` v3) | Native GTK 3/4 apps, read-only inspection of any window, 1–2 concurrent agents | **Zero** — never shifts layout, focus, or cursor |
| **Tier 2 — GPU Nested Hyprland Sandboxes** | Private nested Hyprland compositor on `HEADLESS-1` (60 Hz) with isolated `dbus-run-session`, AT-SPI bus, XWayland, and private Wayland + X11 `cua-driver` daemons | Qt 6 keyboard input, Electron/Chromium, XWayland/Wine, right-click/modals, **3+ parallel agents** | **Zero** — 100% isolated compositor |

---

## Pluggable System-1 Decision Models ("Local Jev or Any Model")

Switch models live from the **Omarchy bar popup**, via CLI (`omarchy-agent-cua decider set ...`), or per MCP call (`decider: "..."`):

| Backend | How It Works | Typical Latency | Privacy / Cost |
|---|---|---:|---|
| **`hybrid`** *(default)* | Stage-0 `<1 ms` deterministic fast-bypass for exact controls → escalates ambiguous semantic steps to your primary neural model → automatic failover down the chain | **`0–50 ms`** | Best of both worlds, works offline too |
| **`local-heuristic`** | Structured multi-step UI state-machine scorer with calibrated softmax confidence & `Noul` verification | **`<1 ms`** | 100% offline, 0 GPU, $0 |
| **`ollama`** | Local Ollama `/api/chat` with **GBNF JSON-Schema constrained decoding** (`temperature: 0`, optional `num_gpu: 0` CPU mode for tight VRAM) | `80–450 ms` | 100% local & private |
| **`openai-compat`** | Any OpenAI-compatible endpoint (`llama-server`, vLLM, LM Studio, MLX, Groq, Cerebras, OpenRouter, OpenAI) via `json_schema` with automatic `json_object` fallback | `50–300 ms` | Local or any cloud provider |
| **`typesafe-jev`** | TypeSafe AI System-1 (`/v1/systemone`, `jev-latest`) over persistent HTTP/1.1 Keep-Alive with LRU caching | `70–150 ms` | Dedicated System-1 API |

---

## Measured Benchmarks

![Measured System-1 and Live Multi-Agent Benchmarks](assets/benchmarks.png)

- **Multi-step GTK4 app (tab switch + hidden checkbox OCR self-heal + text input + export)**: **1.23 s** wall time (`3 ms` total decision time in `hybrid`; **1.49 s** 100% offline in `local-heuristic`!)
- **Zero-AT-SPI dark canvas with colored buttons**: **3.35 s** (`1 ms` decision time, 2-pass dark-mode floor-lift OCR)
- **Tier-2 Qt6 GPU Nested Hyprland Sandbox**: **5.11 s** (`185 ms` decision time, full isolated keyboard typing)
- **3 Concurrent Agents in Parallel** (2× Tier-1 GTK4 + 1× Tier-2 Qt6): **3/3 PASS in 9.73 s** with **zero change to the user's active window or workspace**

Full methodology and reproduction commands live in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

---

## Requirements

- **Omarchy 4** with Hyprland (`0.57+` Lua dispatch) and Quickshell plugin system
- `cua-driver` (`>= 0.47`) and `cua-hyprland-plugin`
- Python 3.11+ (`Pillow` + `tesseract` recommended for adaptive dark-mode OCR)
- `dbus-run-session` and `at-spi-bus-launcher` (standard on Omarchy)

---

## Installation

### 1. Install the Omarchy Shell Plugin

```bash
omarchy plugin add https://github.com/CJgarcia1229/omarchy-agent-cua.git --enable
```

### 2. Run the Zero-Sudo Runtime Installer

This installs the `omarchy-agent-cua` CLI, `omarchy-cua-mcp` MCP server, `cua-driver` user systemd service, low-latency native cursor timing, and portable agent skill into `~/.agents/skills/omarchy-agent-cua`:

```bash
~/.config/omarchy/plugins/io.github.cjgarcia1229.agent-cua/scripts/install.sh
omarchy-agent-cua doctor
```

*(If developing from a local git clone, run `./scripts/install.sh` directly from the repo root.)*

### 3. Register the MCP Server in Your AI Harness

Point your MCP client at `~/.local/bin/omarchy-cua-mcp`:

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

### 4. Configure Your Preferred Decision Model (Optional)

`hybrid` works immediately out of the box with `<1 ms` local fast-path! Add any neural backend whenever you want:

```bash
# Option A: Local Ollama (100% private, GBNF JSON-schema constrained)
ollama pull qwen2.5:1.5b
omarchy-agent-cua decider set ollama --model qwen2.5:1.5b
# Optional CPU-only mode when GPU VRAM is busy with 3D/creative workloads:
omarchy-agent-cua decider set ollama --model qwen2.5:1.5b --num-gpu 0

# Option B: Any OpenAI-compatible server (llama-server, vLLM, LM Studio, Groq, OpenRouter)
omarchy-agent-cua decider set openai-compat \
  --base-url http://127.0.0.1:8080/v1 \
  --model local-model \
  --api-key-env OPENAI_API_KEY

# Option C: TypeSafe Jev cloud System-1
mkdir -p ~/.config/omarchy-agent-cua && chmod 700 ~/.config/omarchy-agent-cua
printf '%s' "$TYPESAFE_API_KEY" > ~/.config/omarchy-agent-cua/typesafe-key
chmod 600 ~/.config/omarchy-agent-cua/typesafe-key
omarchy-agent-cua decider set hybrid --primary typesafe-jev

# Benchmark your configured backends side-by-side:
omarchy-agent-cua decider bench
```

---

## Omarchy Top-Bar Mission Control

Click the **`󰚩`** icon in the Omarchy bar (or summon `io.github.cjgarcia1229.agent-cua`) to:

- Inspect live **Hardware Seats** (`Cua-Agent-1`, `Cua-Agent-2`) and protocol v3 dispatch counts
- View real-time **System-1 KPIs** (rolling average latency, `<1 ms` fast-path hit rate, step count)
- **Switch decision models in one click** (`Hybrid`, `Jev`, `Ollama`, `OpenAI`, `Local`) and run a live **Ping**
- **Peek** (`󰈈`) into any active Tier-1 agent workspace or Tier-2 GPU sandbox—or **Close / Destroy** (`󰅖`) it cleanly
- Hit **Reap Lanes**, **Restart**, or **Stop All** (emergency teardown of all agent workloads without touching any of your own windows)

Zero idle CPU: the widget binds to `Commons.WatchedFile` on `~/.local/state/omarchy-agent-cua/telemetry.json` and runs no background timers while idle and closed.

---

## Security & Privacy

See [SECURITY.md](SECURITY.md) for the full threat model. Key guarantees:

- Hard-blocks foreground desktop takeover on your main Hyprland session.
- Never writes API keys to `config.json` or `telemetry.json`; refuses symlinks and loose permissions (`!= 0600`) on secret files.
- Enforces `PlainText` (`textFormat: Text.PlainText`) across all plugin QML and sanitizes markup before shared Omarchy tooltips.
- Zero shell interpolation in QML `Process` calls (`plugin-helper.py` enforces an explicit argv interface, 64 KiB cap, and strict command allowlist).
- Automated CI tests (`tests/test_security_and_qml.py` + `scripts/audit_privacy.py`) verify privacy hygiene and security boundaries on every commit.

---

## Development & Verification

```bash
# Run privacy, secret, and QML safety audit
python3 scripts/audit_privacy.py

# Run unit, loopback-HTTP decider, and security tests
python3 -m unittest discover -s tests -v

# Validate the Omarchy shell plugin manifest & assets
omarchy plugin validate .

# Run live isolated multi-agent desktop E2E benchmarks (zero focus disruption)
python3 tests/e2e_benchmark.py
```

## License

[MIT](LICENSE)
