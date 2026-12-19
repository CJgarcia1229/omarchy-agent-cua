# Benchmarks & Verification

All measurements below were collected on **2026-12-18** over **5 repetitions** (`n=5`) per benchmark row and decider. Raw machine-readable outputs are committed in [benchmarks/results.json](../benchmarks/results.json) (aggregated from `decider_core.json`, `e2e_core.json`, `e2e_scaling.json`, and `capabilities.json`).

## Test Environment

| Component | Version / Spec |
|---|---|
| CPU | Intel Core i7-9700F (8 cores @ 3.00 GHz) |
| GPU | NVIDIA GeForce RTX 2060 SUPER (8 GiB VRAM; ~2.5 GiB free during desktop use) |
| Memory | 62 GiB RAM |
| OS / Compositor | Omarchy 4 (Linux) · Hyprland `0.57.2` |
| CUA Runtime | `cua-driver 0.47.5` (`protocol v3`, 2 hardware agent seats, `CUA_DRIVER_FAST_PATH=on`, `--glide-ms 0 --dwell-ms 0 --cursor-reduced-motion on`) |
| Browser | Google Chrome `159.0.8154.112` |

![Measured System-1 and Live Isolated E2E Benchmarks](../assets/benchmarks.png)

Regenerate the chart directly from raw JSON:

```bash
python3 scripts/render_benchmarks_chart.py benchmarks/results.json assets/benchmarks.png
```

---

## 1. Pluggable System-1 Decision Suite (`n=5` reps)

Reproduce locally:

```bash
python3 tests/decider_benchmark.py --reps 5 --backends local-heuristic,hybrid,typesafe-jev --out benchmarks/decider_core.json
```

Evaluates each backend with caching disabled (`use_cache=False`) on two separate suites:
- **Tuned suite (8 cases)**: `engine.decision_models.BENCHMARK_CASES` — the small original suite that the rule-based scorer (`local-heuristic`) was tuned against.
- **Held-out suite (36 cases)**: `tests/decider_benchmark.py` (`HELD_OUT_CASES`) — 36 new cases across 7 categories (multi-step forms, menus/navigation, dialogs, ambiguous/duplicate labels, icon-only/unlabeled controls, non-English UI labels, disabled controls & `Noul` verification edge cases) written without tuning the rule-based scorer to them.

### 1a. Tuned Suite (8 cases × 5 reps = 40 calls per backend)

| Backend | Model | Median Pass (Range) | Accuracy | Median Latency | Avg Latency | Min–Max Latency | `<1 ms` Bypass |
|---|---|---:|---:|---:|---:|---:|---:|
| `local-heuristic` | `heuristic-v1` (rule-based) | **7/8** (7–7) | **87.5%** | **0.30 ms** | **0.28 ms** | 0.03–1.67 ms | 100.0% (40/40) |
| `hybrid` *(default)* | `heuristic-v1` + `jev-1.14.0` | **8/8** (8–8) | **100.0%** | **0.39 ms** | **26.73 ms** | 0.04–228.64 ms | 75.0% (30/40) |
| `typesafe-jev` | `jev-1.14.0` (HTTPS Keep-Alive) | **8/8** (8–8) | **100.0%** | **84.12 ms** | **92.52 ms** | 68.43–159.30 ms | 0.0% (0/40) |

### 1b. Held-Out Suite (36 cases × 5 reps = 180 calls per backend)

| Backend | Model | Median Pass (Range) | Accuracy | Median Latency | Avg Latency | Min–Max Latency | `<1 ms` Bypass |
|---|---|---:|---:|---:|---:|---:|---:|
| `local-heuristic` | `heuristic-v1` (rule-based) | **16/36** (16–16) | **44.4%** | **0.27 ms** | **0.30 ms** | 0.03–1.03 ms | 100.0% (180/180) |
| `hybrid` *(default)* | `heuristic-v1` + `jev-1.14.0` | **32/36** (32–33) | **88.9%** | **79.01 ms** | **63.67 ms** | 0.12–261.42 ms | 30.6% (55/180) |
| `typesafe-jev` | `jev-1.14.0` (HTTPS Keep-Alive) | **33/36** (32–34) | **91.7%** | **84.38 ms** | **89.13 ms** | 65.29–160.27 ms | 0.0% (0/180) |

**Notes on held-out findings:**
- `local-heuristic` is a fast rule-based matcher for literal/quoted labels; it fails on paraphrased menus/dialogs, non-English goals without quoted labels, disabled-control avoidance, and semantic verification, which is why `hybrid` escalates low-margin/low-confidence cases to a neural backend.
- Known rule-based bypass issues observed on held-out cases: `local-heuristic` does not penalize `state=disabled` controls (causing false high-confidence bypasses on disabled targets), does not treat `"select ... in ..."` clauses as satisfied after typing/selecting, and bypassed onto an already-checked checkbox when two checkboxes were chained.
- **Ollama decider not benchmarked on this host**: local Ollama (`v0.40.2`) had `llama3.2:latest` (2.0 GB) pulled, but with ~2.5 GiB free VRAM on the RTX 2060 SUPER during desktop use, `llama3.2:latest` timed out (>30 s) in default GPU mode and took 28.1 s for a single short JSON reply on CPU (`num_gpu=0`), exceeding the 12 s decider timeout. Users with a smaller pulled model (such as `qwen2.5:1.5b`) or more free VRAM can run `python3 tests/decider_benchmark.py --reps 5 --backends ollama --ollama-model <model>`.

---

## 2. Live Isolated Desktop End-to-End Runs (`n=5` reps)

Every single-agent and multi-agent scenario below runs on hidden Tier-1 workspaces (`name:cua-*`) or Tier-2 nested Hyprland sandboxes (`name:cua-sb-*`). Failed runs are kept in all medians, ranges, and pass rates.

Reproduce core scenarios (`gtk4`, `dark_ocr`, `qt6`, `chrome`, `concurrent3`):

```bash
python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,dark_ocr,qt6,chrome,concurrent3 --deciders local-heuristic,hybrid,typesafe-jev --out benchmarks/e2e_core.json
```

Reproduce 4–6 concurrent agent scaling (`concurrent4`, `concurrent5`, `concurrent6`):

```bash
python3 tests/e2e_benchmark.py --reps 5 --scenarios concurrent4,concurrent5,concurrent6 --deciders hybrid --out benchmarks/e2e_scaling.json
```

*Single-agent rows report both `cua_act` wall time (pure System-1 execution) and total wall time (app/sandbox/browser launch + `cua_act` + `cua_verify`). Concurrent rows report total wall time across the entire parallel batch.*

| Scenario | Tier | Decider | Pass Rate (`n=5`) | `cua_act` Wall Median (Min–Max) | Total Wall Median (Min–Max) | Decider Median | Steps Median | Fast-Path Bypass Median |
|---|---|---|---:|---:|---:|---:|---:|---:|
| GTK4 4-step flow (tab + checkbox OCR + entry + export) | Tier 1 | `local-heuristic` | **5/5 (100%)** | **2.20 s** (2.05–2.79 s) | 4.99 s (4.21–5.41 s) | 5 ms | 4 | 5 |
| GTK4 4-step flow | Tier 1 | `hybrid` | **5/5 (100%)** | **2.93 s** (2.24–3.47 s) | 5.32 s (4.57–7.13 s) | 9 ms | 4 | 5 |
| GTK4 4-step flow | Tier 1 | `typesafe-jev` | **3/5 (60%)** | **2.90 s** (1.28–3.74 s) | 6.46 s (2.93–6.87 s) | 617 ms | 5 | 0 |
| Zero-AT-SPI dark canvas OCR | Tier 1 | `local-heuristic` | **5/5 (100%)** | **2.12 s** (1.97–2.28 s) | 3.75 s (3.38–4.30 s) | 2 ms | 1 | 1 |
| Zero-AT-SPI dark canvas OCR | Tier 1 | `hybrid` | **5/5 (100%)** | **1.91 s** (1.82–2.30 s) | 3.61 s (3.17–4.50 s) | 2 ms | 1 | 1 |
| Zero-AT-SPI dark canvas OCR | Tier 1 | `typesafe-jev` | **5/5 (100%)** | **3.62 s** (3.44–4.04 s) | 5.02 s (4.89–6.40 s) | 288 ms | 2 | 0 |
| Qt 6 sandbox typing + Apply | Tier 2 | `local-heuristic` | **5/5 (100%)** | **3.31 s** (2.96–4.00 s) | 5.89 s (4.95–6.42 s) | 2 ms | 2 | 2 |
| Qt 6 sandbox typing + Apply | Tier 2 | `hybrid` | **5/5 (100%)** | **3.04 s** (3.01–5.24 s) | 5.13 s (4.78–8.96 s) | 2 ms | 2 | 2 |
| Qt 6 sandbox typing + Apply | Tier 2 | `typesafe-jev` | **5/5 (100%)** | **4.85 s** (3.59–5.06 s) | 7.18 s (5.21–7.28 s) | 369 ms | 3 | 0 |
| Google Chrome 6-step form (local test page on `127.0.0.1`) | Tier 2 (`cua_launch_browser`) | `local-heuristic` | **5/5 (100%)** | **1.49 s** (1.40–1.64 s) | 4.28 s (3.65–5.05 s) | 12 ms | 6 | 6 |
| Google Chrome 6-step form (local test page on `127.0.0.1`) | Tier 2 (`cua_launch_browser`) | `hybrid` | **5/5 (100%)** | **1.40 s** (1.36–1.85 s) | 3.76 s (3.52–3.86 s) | 9 ms | 6 | 6 |
| Google Chrome 6-step form (local test page on `127.0.0.1`) | Tier 2 (`cua_launch_browser`) | `typesafe-jev` | **0/5 (0%)** | **3.57 s** (0.73–3.75 s) | 5.85 s (2.94–6.58 s) | 972 ms | 10 | 0 |
| **3 concurrent agents** (2× Tier-1 GTK4 + 1× Tier-2 Qt 6) | Tier 1 + Tier 2 | `local-heuristic` | **5/5 (100%)** | — | **9.67 s** (8.66–11.85 s) | 29 ms | 10 | 12 |
| **3 concurrent agents** (2× Tier-1 GTK4 + 1× Tier-2 Qt 6) | Tier 1 + Tier 2 | `hybrid` | **5/5 (100%)** | — | **8.89 s** (8.18–9.50 s) | 14 ms | 10 | 12 |
| **4 concurrent agents** (2× Tier-1 GTK4 + 2× Tier-2 Qt 6) | Tier 1 + Tier 2 | `hybrid` | **5/5 (100%)** | — | **14.33 s** (7.47–23.06 s) | 71 ms | 12 | 14 |
| **5 concurrent agents** (2× Tier-1 GTK4 + 3× Tier-2 Qt 6) | Tier 1 + Tier 2 | `hybrid` | **4/5 (80%)** | — | **15.66 s** (11.38–27.19 s) | 117 ms | 14 | 16 |
| **6 concurrent agents** (2× Tier-1 GTK4 + 4× Tier-2 Qt 6) | Tier 1 + Tier 2 | `hybrid` | **1/5 (20%)** | — | **38.85 s** (30.55–49.11 s) | 409 ms | 16 | 16 |

**Failure analysis (kept in results above):**
- **`chrome:typesafe-jev` (0/5)**: In 3/5 runs, the form submitted with `title`, `owner`, and `notify` correct but `Severity` left at `Low` because `engine/cua_loop.py` only dispatches `browser_select` when `action_kind == "type_into_candidate"`, whereas `jev-1.14.0` chooses `click_candidate` on HTML `<select>` comboboxes. The other 2/5 runs escalated to `escalate_system2` at step 2.
- **`gtk4:typesafe-jev` (3/5)**: 2/5 runs escalated early to `escalate_system2` at step 2 before completing the form; the other 3/5 completed and verified cleanly.
- **Concurrency scaling (`concurrent5` 4/5, `concurrent6` 1/5)**: Reliable through **4 concurrent agents** (5/5 pass). At **5 agents** (3 simultaneous nested Hyprland sandboxes + 2 Tier-1 GTK4 workspaces), 1/5 runs had a single Qt 6 sandbox drop typed text (`State: Applied empty`). At **6 agents** (4 nested sandboxes + 2 Tier-1 workspaces on 8 CPU cores), wall time jumped to 38.85 s median and 4/5 runs experienced Qt 6 typing drops or GTK4 `cua_verify` false negatives under host CPU/compositor contention.

---

## 3. Screenshot-per-Step Vision Baseline

**No screenshot-per-step vision-model baseline was measured on this host.**

- No OpenAI-compatible vision endpoint was configured on this machine.
- Local Ollama (`v0.40.2`) had `llava:latest` (4.7 GB) pulled, but with ~2.5 GiB free VRAM on the RTX 2060 SUPER during desktop use, a single vision `/api/chat` turn timed out (>45 s probe; 2m53s–3m0s in earlier full runs).
- Accordingly, **no speed-up ratio (`x faster`) or estimated vision-loop timing is claimed** anywhere in the documentation.
- A runnable script ([tests/vision_baseline.py](../tests/vision_baseline.py)) is included in the repository for anyone with a local Ollama vision model and sufficient VRAM (or an OpenAI-compatible vision endpoint) who wants to measure a real baseline against the same local Chrome test page and GTK4 app.

---

## 4. Capability Verification Checks (a)–(e)

Reproduce locally:

```bash
python3 tests/verify_capabilities.py --idle-seconds 60 --out benchmarks/capabilities.json
```

| Check | Result | Measured Evidence (`benchmarks/capabilities.json`) |
|---|---|---|
| **(a) Non-disruption during Tier-1 & Tier-2 runs** | **PASS** | 77 continuous `hyprctl` samples across live Tier-1 (`dark_ocr`) + Tier-2 (`qt6`) runs: **0** active window changes, **0** active workspace changes across all 4 monitors, **0** samples with an agent window focused, **0** samples with an agent window on any visible workspace. *(Physical cursor moved only due to live user activity on the host desktop.)* |
| **(b) Foreground takeover refusal on main desktop** | **PASS** | `omarchy-cua-mcp` returned `isError: true` blocking `bring_to_front`, `escalate_session`, and `click(..., delivery_mode="foreground")`. |
| **(c) Idle CPU over 60 s (no agents running)** | **PASS** | Over 60.31 s with 0 workspaces/sandboxes/sessions: `cua-driver.service` consumed **0.61 s CPU (1.01% of 1 core)** (`systemd CPUUsageNSec` = `1.0145%`, `/proc/<pid>/stat` = `1.0115%`). Bar plugin path: uses `Commons.WatchedFile`, active-only timer disabled while idle, **0** `plugin-helper.py` spawns, **0** `telemetry.json` writes. *(Host `quickshell` process averaged 28.09% CPU during active user desktop use; that figure covers the entire desktop shell and is not isolated to Agent CUA.)* |
| **(d) Zero remote network traffic without API key** | **PASS** | Socket instrumentation across both a fast-bypass case and an ambiguous escalation case in `hybrid` mode with no key configured recorded **0** non-loopback connection attempts (only loopback probes to `127.0.0.1:11434` and `127.0.0.1:8080`, failing over cleanly to `local-heuristic`). |
| **(e) Full cleanup leaves zero leftovers** | **PASS** | Launched 1 Tier-1 app + 1 Tier-2 sandbox, ran `omarchy-agent-cua stop-all` (`closed_windows: 1, destroyed_sandboxes: 1`), and verified **0** active sessions, **0** `cua-*` Hyprland workspaces, **0** sandbox state JSON files, and **0** sandbox runtime directories remaining. |

### 2b. Action-loop correctness re-validation (`benchmarks/e2e_after_loopfix.json`, `n=5`)

After the loop review (batching, completion honesty, text affinity, AT-SPI degrade, OCR crop, state escaping) every row below passes 5/5, and every run also asserts that `cua_act`'s own `status` agrees with ground truth (`completed` with wrong ground truth fails the run even if a later verify passes). Two scenarios were added: `neg_validation` (the app rejects the input; `cua_act` must not report `completed`, it reports `error_indicated`) and `relayout` (a toggle reveals fields and shifts the layout before the next field is filled).

```bash
python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,dark_ocr,qt6,chrome,concurrent3,neg_validation,relayout --deciders local-heuristic,hybrid --out benchmarks/e2e_after_loopfix.json
```

The loop is slower than the unsafe fast version (`benchmarks/e2e_after_loop.json`) and still much faster than the original (`benchmarks/e2e_core.json`): the extra time is the first-read cold-start budget, the observation that confirms the result, and one re-observation after each layout-changing step.

---


### 2c. Launch speed, warm pool and scaling (`benchmarks/e2e_after_launch.json`, `e2e_scaling_after.json`, `e2e_pool_sessions.json`, `capabilities_after.json`, `n=5`)

Commands:

```
python3 tests/e2e_benchmark.py --scenarios gtk4,dark_ocr,qt6,chrome,concurrent3,neg_validation,relayout --deciders local-heuristic,hybrid --reps 5 --out benchmarks/e2e_after_launch.json
python3 tests/e2e_benchmark.py --scenarios concurrent3,concurrent4,concurrent5,concurrent6,concurrent7,concurrent8 --deciders hybrid --reps 5 --out benchmarks/e2e_scaling_after.json
python3 tests/e2e_benchmark.py --scenarios qt6_session,chrome_session --deciders local-heuristic --reps 5 --out benchmarks/e2e_pool_sessions.json
python3 tests/verify_capabilities.py --idle-seconds 60 --out benchmarks/capabilities_after.json
```

Every row passed 5/5. Scaling (hybrid, `cua_act` median ms): 3 agents 3984, 4 agents 4725, 5 agents 5289, 6 agents 6039, 7 agents 7057, 8 agents 7985, all 5/5. Cold sandbox boot is about 560 ms (was about 820 ms). A pooled sandbox is handed out in 1-2 ms. One idle pooled sandbox costs about 175 MB PSS and about 0.25% of one core. The pool is per bridge process, so one-shot bridges see no benefit; the `*_session` scenarios show it.
The machine was shared with other work (load average 6-15), so absolute timings are noisy. Compare against `e2e_before_launch_sameday.json` and `e2e_scaling_before.json`.

Correction to the launch narrative: `e2e_scaling_before.json` does contain 3 and 4 agent rows (hybrid, 5/5 each), so before/after comparisons exist for 3 to 8 agents. `cua_act` median ms, before to after: 3 agents 4279 to 3984 (faster), 4 agents 4813 to 4725 (faster), 5 agents 5780 to 5289 (faster), 6 agents 5872 to 6039 (slower), 7 agents 6761 to 7057 (slower), 8 agents 7028 to 7985 (slower). Only the 6 to 8 agent rows were slower after the change; the machine was busier during that run (load average 6-15), which is a plausible but unproven cause.

### 2d. Final run after independent review fixes (`benchmarks/final_e2e.json`, `final_scaling.json`, `final_capabilities.json`, `n=5`)

Commands:

```
python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,dark_ocr,qt6,chrome,concurrent3,neg_validation,relayout --deciders local-heuristic,hybrid
python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,chrome --deciders typesafe-jev   # merged into final_e2e.json
python3 tests/e2e_benchmark.py --reps 5 --scenarios concurrent3,concurrent4,concurrent5,concurrent6,concurrent8 --deciders hybrid --out benchmarks/final_scaling.json
python3 tests/verify_capabilities.py --idle-seconds 60 --out benchmarks/final_capabilities.json
```

Every row passed 5/5, including the stricter `neg_validation` criterion (the app must record `rejected:not-an-email` and `cua_act` must return `error_indicated`). `cua_act` median ms, original (`e2e_core.json`, `e2e_scaling.json`) to final: gtk4 local 2204 to 1493, gtk4 hybrid 2929 to 1406, dark_ocr local 2117 to 1060, dark_ocr hybrid 1910 to 1159, qt6 local 3307 to 1568, qt6 hybrid 3037 to 1684, chrome local 1492 to 569, chrome hybrid 1400 to 596, concurrent3 local 9668 to 4266, concurrent3 hybrid 8889 to 4260, gtk4 typesafe-jev 2902 (3/5) to 1917 (5/5), chrome typesafe-jev 3574 (0/5) to 1296 (5/5). Scaling (hybrid): 4 agents 14333 to 4650, 5 agents 15664 (4/5) to 5328, 6 agents 38852 (1/5) to 6231, 8 agents 7835 (no original). The machine was shared (load average 10-22 during the scaling run), so treat absolute numbers as noisy. Chrome end-to-end wall time has occasional multi-second outliers in browser startup that do not appear in `cua_act` time.

## Speed Optimizations Under the Hood

1. **Zero-Glide Daemon Tuning**: Runs `cua-driver` with `--glide-ms 0 --dwell-ms 0 --cursor-reduced-motion on` so hidden background clicks fire immediately without cursor-glide animations.
2. **Stage-0 `<1 ms` Fast-Bypass + Post-State-Confirmed Done**: Unambiguous UI controls resolve locally in `<1 ms`. `cua_act` only reports `completed` after an observation taken *after* the final action shows the expected change and no new error (otherwise `unconfirmed` / `error_indicated`); the confirming observation is usually the one the loop takes anyway.
3. **AT-SPI Degraded Fast-Skip (bounded)**: A window whose AT-SPI tree reads empty/degraded three times in a row skips AT-SPI for a few observations and is then re-probed, so one bad read is never permanent. A window's first read keeps the driver's cold-start budget.
4. **Observation Reuse + Confirmed-Write Zero-Wait**: Reuses the fresh AT-SPI observation captured during adaptive settle (`20 ms` polling), and skips settling altogether (`0 ms`) after synchronous AT-SPI `set_value`.
5. **Inline Single-Step OCR Self-Heal**: Missing controls (such as GTK4 `CheckButton`) trigger native `<=1600 px` dark-mode OCR inline without wasting a retry turn, with automatic offscreen Wayland frame-clock flushing.
