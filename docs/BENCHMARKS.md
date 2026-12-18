# Benchmarks & Performance Notes

All numbers below were measured on an Omarchy 4 + Hyprland desktop running
`cua-driver 0.47.5` (`CUA_DRIVER_FAST_PATH=on`, `cursor.motion.timing=native`,
`--dwell-ms 20`) and `cua-hyprland-plugin` (input protocol v3, 2 hardware agent
seats).

![Benchmark Summary](../assets/benchmarks.png)

## 1. Pluggable System-1 Decision Suite (8 UI Cases)

Reproduce locally with:

```bash
omarchy-agent-cua decider bench
```

The built-in suite tests GTK4 tab switching, checkbox toggling, Qt6 text entry,
dark-canvas OCR clicking, multi-step completion detection, positive/negative
`Noul` verification, and ambiguous semantic disambiguation:

| Decision Backend | Model | Accuracy | Avg Latency | p50 Latency | `<1ms` Fast-Bypass Rate | Network / GPU |
|---|---|---:|---:|---:|---:|---|
| `local-heuristic` | `heuristic-v1` | **87.5%** (7/8) | **0.1 ms** | **0 ms** | 100% (8/8) | 100% offline, 0 GPU |
| `hybrid` *(default)* | `heuristic-v1` + `jev-1.14.0` | **100.0%** (8/8) | **49.8 ms** | **0 ms** | 62.5% (5/8) | Fast-path + cloud/local escalation |
| `typesafe-jev` | `jev-1.14.0` (Keep-Alive) | **100.0%** (8/8) | **93.5 ms** | **96 ms** | 0% | Cloud HTTPS Keep-Alive |

> `hybrid` gets **100% accuracy** by resolving deterministic control matches in
> `<1 ms` locally and automatically escalating ambiguous semantic prompts (such
> as distinguishing "Purge Old Staging Snapshot" vs "Duplicate Staging Snapshot"
> vs "Archive Production Cluster") to the configured neural backend.

## 2. Live Isolated Desktop E2E Benchmarks

Reproduce live (zero disturbance to your active window or workspace!) with:

```bash
python3 tests/e2e_benchmark.py
```

| Live Scenario | Isolation Tier | Decider Mode | Result | Steps | `<1ms` Bypass | Total Decider Time | Act Wall Time | Focus Untouched |
|---|---|---|---:|---:|---:|---:|---:|---:|
| GTK4 Multi-Tab + Hidden Checkbox OCR + Entry + Export | Tier 1 (`name:cua-*`) | `hybrid` | **PASS** | 6 | 6/6 | **3 ms** | **1.23 s** | Yes |
| GTK4 Multi-Tab + Hidden Checkbox OCR + Entry + Export | Tier 1 (`name:cua-*`) | `local-heuristic` *(offline)* | **PASS** | 6 | 6/6 | **4 ms** | **1.49 s** | Yes |
| GTK4 Multi-Tab + Hidden Checkbox OCR + Entry + Export | Tier 1 (`name:cua-*`) | `typesafe-jev` | **PASS** | 6 | 0/6 | **903 ms** | **2.26 s** | Yes |
| Zero-AT-SPI Dark Canvas + Colored Button | Tier 1 (`name:cua-*`) | `hybrid` (2-pass OCR) | **PASS** | 2 | 2/2 | **1 ms** | **3.35 s** | Yes |
| Qt6 App Typing + Apply (full keyboard) | Tier 2 (`HEADLESS-1` sandbox) | `hybrid` | **PASS** | 3 | 2/3 | **185 ms** | **5.11 s** | Yes |
| **3 Agents Concurrent** (2× Tier-1 GTK4 + 1× Tier-2 Qt6) | Tier 1 + Tier 2 parallel | `hybrid` | **3/3 PASS** | 6 / 6 / 3 | 14/15 | **7 / 14 / 243 ms** | **9.73 s total** | **Yes** |

## Key Engineering Optimizations Behind These Numbers

1. **Stage-0 `<1 ms` Fast-Bypass (`DecisionRouter`)**: Unambiguous UI state
   transitions bypass neural inference completely while preserving calibrated
   margin/confidence escalation for tricky semantic decisions.
2. **Adaptive UI Settle Polling**: Polls AT-SPI state-fingerprint deltas every
   `35 ms` (up to `220 ms`) instead of fixed sleeps, advancing the millisecond
   the toolkit commits a mutation.
3. **AT-SPI `set_value` First (~10 ms)**: Writes text fields directly via
   `EditableText` with zero focus ambiguity, falling back automatically to
   pixel focus + `type_text` on Qt6/Electron/XWayland/OCR inputs.
4. **Adaptive 2-Pass Dark-Mode OCR**: Runs native `<=1600 px` plain invert first
   (`~150 ms`) and adds a dark-mode floor-lift pass (`px < 132 -> 255`) to
   rescue white text on colored buttons where standard Otsu thresholding fails.
5. **Offscreen Wayland Frame-Clock Flush**: On hidden Hyprland named workspaces,
   GTK4/Qt pause `wl_surface.frame` repaints until `ext-image-copy` wakes the
   frame clock; `cua_verify` and final screenshot capture automatically flush
   the frame clock so verification always inspects freshly painted pixels.
