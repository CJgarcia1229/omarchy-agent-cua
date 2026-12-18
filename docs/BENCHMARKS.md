# Benchmarks & Speed Optimizations

All measurements below were collected on **Omarchy 4** + **Hyprland 0.57.2**
running MIT-licensed `cua-driver 0.47.5` (`CUA_DRIVER_FAST_PATH=on`,
`cursor.motion.timing=native`, `--glide-ms 0 --dwell-ms 0 --cursor-reduced-motion on`)
and `cua-hyprland-plugin` (input protocol v3, 2 hardware agent seats).

![Measured System-1 and Live Multi-Agent Benchmarks](../assets/benchmarks.png)

## 1. Pluggable System-1 Decision Suite (8 UI Cases)

Reproduce locally:

```bash
omarchy-agent-cua decider bench
```

Tests GTK4 tab switching, checkbox toggling, Qt6 text entry, dark-canvas OCR
clicking, completion detection, positive/negative `Noul` verification, and
ambiguous semantic disambiguation:

| Decision Backend | Model | Accuracy | Avg Latency | p50 Latency | `<1 ms` Fast-Path | Network / GPU |
|---|---|---:|---:|---:|---:|---|
| `local-heuristic` | `heuristic-v1` | **87.5%** (7/8) | **0.1 ms** | **0 ms** | 100% (8/8) | 100% offline, 0 GPU |
| `hybrid` *(default)* | `heuristic-v1` + `jev-1.14.0` | **100.0%** (8/8) | **35.4 ms** | **0 ms** | 62.5% (5/8) | Fast-path + cloud/local escalation |
| `typesafe-jev` | `jev-1.14.0` (Keep-Alive) | **100.0%** (8/8) | **91.9 ms** | **83 ms** | 0% | Cloud HTTPS Keep-Alive |

## 2. Live Isolated Desktop End-to-End Runs

Reproduce live without touching your active window or workspace:

```bash
python3 tests/e2e_benchmark.py
```

| Live Scenario | Isolation Tier | Decider Mode | Result | Steps | `<1 ms` Fast-Path | Total Decider Time | Act Wall Time | Focus Untouched |
|---|---|---|---:|---:|---:|---:|---:|---:|
| GTK4 Multi-Tab + Hidden Checkbox OCR + Entry + Export | Tier 1 (`name:cua-*`) | `hybrid` | **PASS** | 4 | 5/5 | **3 ms** | **1.23 s** | Yes |
| GTK4 Multi-Tab + Hidden Checkbox OCR + Entry + Export | Tier 1 (`name:cua-*`) | `local-heuristic` *(offline)* | **PASS** | 4 | 5/5 | **2 ms** | **1.51 s** | Yes |
| Zero-AT-SPI Dark Canvas + Colored Button | Tier 1 (`name:cua-*`) | `hybrid` (2-pass OCR) | **PASS** | 1 | 1/1 | **1 ms** | **1.78 s** | Yes |
| GTK4 Multi-Tab + Hidden Checkbox OCR + Entry + Export | Tier 1 (`name:cua-*`) | `typesafe-jev` | **PASS** | 6 | 0/6 | **903 ms** | **2.26 s** | Yes |
| Qt6 App Typing + Apply (full keyboard) | Tier 2 (`HEADLESS-1` sandbox) | `hybrid` | **PASS** | 2 | 1/2 | **158 ms** | **3.16 s** | Yes |
| **Real Google Chrome** 6-Step Issue Tracker Form (CDP) | Tier 2 (`cua_launch_browser`) | `hybrid` | **PASS** | 6 | 6/6 | **9 ms** | **1.40 s** | Yes |
| **Real Google Chrome** 6-Step Issue Tracker Form (CDP) | Tier 2 (`cua_launch_browser`) | `typesafe-jev` | **PASS** | 7 | 0/7 | **681 ms** | **2.62 s** | Yes |
| **3 Agents Concurrent** (2× Tier-1 GTK4 + 1× Tier-2 Qt6) | Tier 1 + Tier-2 parallel | `hybrid` | **3/3 PASS** | 4 / 4 / 2 | 11/12 | **3 / 4 / 163 ms** | **7.44 s total** | **Yes** |

## Speed Optimizations Under the Hood

1. **Zero-Glide Daemon Tuning**: Runs `cua-driver` with `--glide-ms 0 --dwell-ms 0 --cursor-reduced-motion on` so hidden background clicks fire immediately without 200 ms cursor-glide animations.
2. **Stage-0 `<1 ms` Fast-Bypass + Zero-Reobserve Fast-Done**: Unambiguous UI controls resolve locally in `<1 ms`, and completed goals return immediately instead of spending an extra screenshot/OCR cycle just to confirm `done`.
3. **AT-SPI Degraded Fast-Skip Cache**: The first time a Qt6/canvas/non-AT-SPI window reports empty/degraded accessibility, subsequent steps skip the ~460 ms AT-SPI timeout completely and hit `~15 ms` direct capture.
4. **Observation Reuse + Confirmed-Write Zero-Wait**: Reuses the fresh AT-SPI observation captured during adaptive settle (`20 ms` polling), and skips settling altogether (`0 ms`) after synchronous AT-SPI `set_value` (~4 ms).
5. **Inline Single-Step OCR Self-Heal**: Missing controls (such as GTK4 `CheckButton`) trigger native `<=1600 px` dark-mode OCR inline without wasting a retry turn, with automatic offscreen Wayland frame-clock flushing.
