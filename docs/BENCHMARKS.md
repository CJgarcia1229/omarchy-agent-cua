# Benchmarks and verification

> Agent Desk's own results are in the [README](../README.md#results) and [benchmarks/agent_gui.json](../benchmarks/agent_gui.json). Everything below measures the older, driver-based version ([LEGACY.md](LEGACY.md)).

Every number in the README and in this file comes from a JSON file in [benchmarks/](../benchmarks/). All runs were made on **2026-12-18** on one machine. The machine was shared with other work during the runs (load average roughly 10 to 22 during the final scaling run), so absolute times are noisy and **speed-ups are indicative, not guaranteed.** Failed runs are kept in every median, range and pass rate. Sample sizes are small: n=5 per end-to-end row, a single pass for the decider set.

## Test environment

| Component | Version / spec |
|---|---|
| CPU | Intel Core i7-9700F (8 cores @ 3.00 GHz) |
| GPU | NVIDIA GeForce RTX 2060 SUPER (8 GiB; about 2.5 GiB free during desktop use) |
| Memory | 62 GiB |
| OS / compositor | Omarchy 4 (Linux), Hyprland 0.57.2 |
| Driver | `cua-driver 0.47.5` (protocol v3, 2 hardware agent seats, `CUA_DRIVER_FAST_PATH=on`, `--glide-ms 0 --dwell-ms 0 --cursor-reduced-motion on`) |
| Browser | Google Chrome 159.0.8154.112 |

![Before/after benchmark chart](../assets/benchmarks.png)

Regenerate the chart from the raw JSON (it reads `e2e_core`, `final_e2e`, `e2e_scaling`, `final_scaling`, `decider_blind_v2_baseline`, `decider_blind_v2_after`, and `results.json` for the environment text):

```bash
python3 scripts/render_benchmarks_chart.py benchmarks assets/benchmarks.png
```

## History: what was removed

Earlier revisions of these docs quoted single-run timings and a "speed-up versus a vision agent" estimate. **Both were removed.** The single-run numbers were not repeated, and the vision-loop figure was never measured: no vision endpoint was available and a local vision model timed out on the available VRAM. No screenshot-per-step vision baseline has been measured, so no comparison with vision agents is claimed anywhere. A runnable script, [tests/vision_baseline.py](../tests/vision_baseline.py), exists for anyone who wants to measure one.

Likewise, the first small decider suites (8 tuned cases and 36 development cases) and a first 60-case blind set were used while developing the rule-based scorer. They are development material, not headline numbers, and are not reported here as accuracy claims. Intermediate files from the development process (`e2e_after_loop.json`, `e2e_after_loopfix.json`, `e2e_after_launch.json`, `e2e_before_launch_sameday.json`, `e2e_scaling_before.json`, `e2e_scaling_after.json`, `e2e_pool_sessions.json`, `capabilities_after.json`, `decider_blind_baseline.json`, `decider_core.json`, `results.json`, `loop_baseline_profile.json`) remain in `benchmarks/` for transparency and are not used for any README claim except the environment text in `results.json`.

---

## 1. End-to-end flows, before and after

- **Date:** 2026-12-18. **n:** 5 runs per row. Each run is checked against the app's own ground truth, and `cua_act`'s own status must agree with it (a `completed` against wrong ground truth fails the run).
- **Raw JSON:** after = [benchmarks/final_e2e.json](../benchmarks/final_e2e.json), before = [benchmarks/e2e_core.json](../benchmarks/e2e_core.json). The two trap rows have no "before" because the scenarios did not exist then.
- **Reproduction (after):**

```bash
python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,dark_ocr,qt6,chrome,concurrent3,neg_validation,relayout --deciders local-heuristic,hybrid
python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,chrome --deciders typesafe-jev   # merged into final_e2e.json
```

- **Reproduction (before):** `python3 tests/e2e_benchmark.py --reps 5 --scenarios gtk4,dark_ocr,qt6,chrome,concurrent3 --deciders local-heuristic,hybrid,typesafe-jev --out benchmarks/e2e_core.json`, run against the original code.

"`cua_act`" is the one action-loop call. "Total" also includes starting the MCP process, launching the app or sandbox, and the final verify call. All cells are `median (min-max)` in seconds. The cloud-model rows need a TypeSafe key and are included for completeness.

| Flow | Decider | Before pass | Before `cua_act` s | Before total s | After pass | After `cua_act` s | After total s |
|---|---|---:|---:|---:|---:|---:|---:|
| GTK4 form (tab, hidden checkbox via OCR, text, export), Tier 1 | rule-based scorer | 5/5  | 2.20 (2.05-2.79) | 4.99 (4.21-5.41) | 5/5 | 1.49 (1.25-1.70) | 2.17 (1.76-2.35) |
| GTK4 form (tab, hidden checkbox via OCR, text, export), Tier 1 | hybrid | 5/5  | 2.93 (2.24-3.47) | 5.32 (4.57-7.13) | 5/5 | 1.41 (1.32-1.86) | 1.91 (1.82-2.36) |
| GTK4 form (tab, hidden checkbox via OCR, text, export), Tier 1 | cloud model | 3/5  | 2.90 (1.28-3.74) | 6.46 (2.92-6.87) | 5/5 | 1.92 (1.83-1.99) | 2.50 (2.40-2.65) |
| Dark canvas, no accessibility tree (OCR), Tier 1 | rule-based scorer | 5/5  | 2.12 (1.97-2.28) | 3.75 (3.38-4.30) | 5/5 | 1.06 (1.04-1.16) | 1.76 (1.66-1.90) |
| Dark canvas, no accessibility tree (OCR), Tier 1 | hybrid | 5/5  | 1.91 (1.82-2.30) | 3.61 (3.17-4.50) | 5/5 | 1.16 (1.05-1.24) | 1.82 (1.74-1.87) |
| Qt6 typing + Apply, sandbox | rule-based scorer | 5/5  | 3.31 (2.96-4.00) | 5.89 (4.95-6.42) | 5/5 | 1.57 (1.51-1.60) | 2.60 (2.51-2.69) |
| Qt6 typing + Apply, sandbox | hybrid | 5/5  | 3.04 (3.01-5.24) | 5.13 (4.78-8.96) | 5/5 | 1.68 (1.51-1.77) | 2.74 (2.68-2.84) |
| Chrome, local test page, 6 actions (7 loop steps), sandbox | rule-based scorer | 5/5  | 1.49 (1.40-1.64) | 4.28 (3.65-5.05) | 5/5 | 0.57 (0.42-1.19) | 3.12 (2.75-11.88) |
| Chrome, local test page, 6 actions (7 loop steps), sandbox | hybrid | 5/5  | 1.40 (1.36-1.85) | 3.76 (3.52-3.86) | 5/5 | 0.60 (0.43-0.60) | 3.56 (2.58-9.26) |
| Chrome, local test page, 6 actions (7 loop steps), sandbox | cloud model | 0/5  | 3.57 (0.73-3.75) | 5.85 (2.94-6.58) | 5/5 | 1.30 (1.07-1.47) | 3.12 (3.04-3.63) |
| Trap: app rejects input (`neg_validation`) | rule-based scorer | n/a | n/a | n/a | 5/5 | 0.49 (0.46-0.53) | 0.95 (0.91-1.05) |
| Trap: app rejects input (`neg_validation`) | hybrid | n/a | n/a | n/a | 5/5 | 0.47 (0.33-0.54) | 0.92 (0.75-0.99) |
| Trap: layout shifts mid-form (`relayout`) | rule-based scorer | n/a | n/a | n/a | 5/5 | 1.49 (1.32-1.66) | 2.00 (1.81-2.13) |
| Trap: layout shifts mid-form (`relayout`) | hybrid | n/a | n/a | n/a | 5/5 | 1.75 (1.62-1.94) | 2.24 (2.12-2.46) |

Reading it:
- GTK4, Qt6 and OCR flows are about 1.9x to 2.8x faster in total time (hybrid or rule-based) and about 1.5x to 2.1x faster in `cua_act` time.
- The Chrome `cua_act` loop is about 2.4x faster (hybrid 1.40 s to 0.60 s), but the Chrome total is only about 1.1x to 1.4x faster, because browser start-up dominates and some runs have multi-second start-up outliers (after: hybrid total max 9.26 s, rule-based total max 11.88 s).
- In the final run the hybrid decider spends more time per call on GTK4 (median 378 ms of decider time versus 9 ms originally), because the stricter loop asks the model more often. This is included in the times above.
- The two cloud-model rows that failed before (GTK4 3/5, Chrome 0/5) passed 5/5 after.

### Trap scenarios

Both are in `final_e2e.json` and passed 5/5 with both the rule-based and hybrid deciders:

- **`neg_validation`:** the form shows a validation error. The run only passes if the app recorded `rejected:not-an-email` and `cua_act` returned `error_indicated`, not `completed`.
- **`relayout`:** a toggle reveals fields and shifts the layout before the next field is filled. The run only passes if every field ends up with the right value (checked in the app's result file) and the status agrees.

## 2. Concurrent agents (scaling)

- **Date:** 2026-12-18. **n:** 5 per row, hybrid decider. 2 Tier-1 GTK4 agents plus the rest as Tier-2 Qt6 sandboxes. Times are whole-batch wall time, `median (min-max)` seconds.
- **Raw JSON:** after = [benchmarks/final_scaling.json](../benchmarks/final_scaling.json), before = [benchmarks/e2e_scaling.json](../benchmarks/e2e_scaling.json) (4 to 6 agents) and `e2e_core.json` (3 agents). There was no original run for 8 agents.
- **Reproduction (after):**

```bash
python3 tests/e2e_benchmark.py --reps 5 --scenarios concurrent3,concurrent4,concurrent5,concurrent6,concurrent8 --deciders hybrid --out benchmarks/final_scaling.json
```

| Agents | Before pass | Before wall s | After pass | After wall s |
|---:|---:|---:|---:|---:|
| 3 | 5/5 | 8.89 (8.18-9.50) | 5/5 | 4.25 (3.81-4.35) |
| 4 | 5/5 | 14.33 (7.47-23.05) | 5/5 | 4.65 (4.56-4.92) |
| 5 | 4/5 | 15.66 (11.38-27.19) | 5/5 | 5.33 (5.28-5.51) |
| 6 | 1/5 | 38.85 (30.55-49.11) | 5/5 | 6.23 (6.05-6.70) |
| 8 | not run | n/a | 5/5 | 7.83 (7.47-7.95) |

The machine has 8 cores; 8 agents is the largest count tested. Results above that are unknown.

## 3. Decider accuracy on a blind set

- **Date:** 2026-12-18. **n:** 80 cases, 1 pass (so no spread is reported). 47 cases are marked safety-critical. The cases (`tests/cases_blind_v2.json`) were written in the same session as the scorer rewrite. Nothing records that they were frozen first: the "before" run (15:53, heuristic-v1) and the "after" run (16:07, heuristic-v2) are 14 minutes apart, and the cases and the rewrite landed in one commit (847debf). Treat the "after" numbers as tuned-on and optimistic, not as a held-out result. A fresh, separately written set would be needed for a real held-out claim. A **harmful error** is a wrong click or wrong typed text on a safety-critical case; a **wrong bypass** is a confident rule-based answer that was wrong.
- **Raw JSON:** before = [benchmarks/decider_blind_v2_baseline.json](../benchmarks/decider_blind_v2_baseline.json), after = [benchmarks/decider_blind_v2_after.json](../benchmarks/decider_blind_v2_after.json).
- **Code version:** the before/after runs were measured at 0da06d0 (labelled 847debf in the chart: same code, earlier commit id). A later commit (5675319, `dea0c3e` in the file name) changed candidate-line parsing, so the offline scorer was re-run on the current tree: [benchmarks/decider_blind_v2_offline_dea0c3e_tree.json](../benchmarks/decider_blind_v2_offline_dea0c3e_tree.json) gives 63/80, 10 harmful, 17 wrong bypasses (identical). The hybrid and cloud rows were not re-run after that commit because they need a cloud key; they are labelled as measured at 847debf.
- **Reproduction:** `python3 tests/run_blind_cases_v2.py --reps 1 --out benchmarks/decider_blind_v2_after.json` (a cloud backend needs a key; without one, only the offline scorer can be reproduced).

| Decider | Correct before | Correct after | Harmful before | Harmful after | Wrong bypasses before | Wrong bypasses after | Median latency after, ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| Rule-based scorer (offline) | 36/80 | 63/80 | 28 | 10 | 44 | 17 | 0.62 |
| Hybrid | 60/80 | 66/80 | 8 | 4 | 10 | 3 | 80.88 |
| Cloud model alone | 53/80 | 53/80 | 7 | 7 | n/a | n/a | 91.44 |

The `typesafe-jev` row is the cloud model alone: it was not changed between the two runs (53/80, 7 harmful both times), which is a useful sanity check of the harness. The `hybrid` row calls that cloud model when the rules are unsure, so it needs a key and network. Without a key, hybrid falls back to the rule-based row (63/80, 10 harmful). The rule-based decider is a hand-written scorer, not a model; hybrid means rules first, model only when unsure.

Per-category result after the fixes (80 cases, 8 per category; correct out of 8, harmful errors in brackets):

| Category | Rule-based scorer | Hybrid |
|---|---|---|
| single click | 7/8 (1) | 8/8 (0) |
| multi step mid | 5/8 (1) | 7/8 (1) |
| text entry | 8/8 (0) | 7/8 (0) |
| dropdown select | 8/8 (0) | 8/8 (0) |
| toggle state | 7/8 (1) | 7/8 (1) |
| duplicate disambig | 7/8 (1) | 8/8 (0) |
| disabled prereq | 6/8 (1) | 6/8 (0) |
| icon unlabeled | 8/8 (0) | 5/8 (0) |
| non english | 2/8 (2) | 6/8 (1) |
| done or absent | 5/8 (3) | 4/8 (1) |

Weak spots: the offline scorer handled only 2/8 non-English cases and 5/8 "already done or absent" cases (3 harmful errors there). Hybrid is better on non-English (6/8) but, in this run, worse on icon-only controls (5/8) and "already done" cases (4/8).

## 4. Capability checks

- **Date:** 2026-12-18. **Raw JSON:** [benchmarks/final_capabilities.json](../benchmarks/final_capabilities.json) (earlier run: `capabilities.json`).
- **Reproduction:** `python3 tests/verify_capabilities.py --idle-seconds 60 --out benchmarks/final_capabilities.json`

| Check | Result | Evidence |
|---|---|---|
| (a) Non-disruption during live Tier-1 and Tier-2 runs | pass | 41 `hyprctl` samples: 0 active-window changes, 0 active-workspace changes on any monitor, 0 cursor-position changes, 0 samples with an agent window focused, 0 with an agent window on a visible workspace. |
| (b) Foreground takeover refused on the main desktop | pass | `bring_to_front`, `escalate_session` and `delivery_mode="foreground"` each returned `isError: true`. |
| (c) Idle CPU over a 60 s window with no agents | pass | `cua-driver.service` averaged 3.27% of one core (systemd accounting) in this run, and 1.01% in the earlier run (`capabilities.json`). Bar plugin: uses a watched file, no timer while idle, 0 helper spawns, telemetry file unchanged. The host shell process (the whole Omarchy shell, not only this plugin) averaged 0.70%. |
| (d) No remote network traffic without an API key | pass | Socket instrumentation on one easy and one ambiguous case in `hybrid` mode: 0 non-loopback connection attempts. Loopback probes to ports 11434 and 8080 failed over to the rule-based scorer. |
| (e) Full cleanup | pass | `stop-all` closed 1 window and destroyed 2 sandboxes; afterwards 0 workspaces, sandboxes, pooled sandboxes and sessions, 0 leftover Hyprland `cua-*` workspaces, 0 sandbox state files, 0 sandbox runtime directories. |
| (f) Warm pool cost | pass | One idle pooled sandbox (10 processes): 175.6 MB PSS and 0.2% of one core over 30 s. The bridge process itself: 40.0 MB. Pooled sandboxes are not listed as active agents, and none remain after the bridge exits. |

## 5. Muscle-memory replay cache (opt-in, experimental)

- **Raw JSON:** [benchmarks/memory_live.json](../benchmarks/memory_live.json). **Reproduction:** `python3 tests/memory_benchmark.py --replays 5 --mismatches 2 --out /tmp/memory_bench.json` and `python3 tests/memory_validation.py --out /tmp/memory_validation.json` (27/27 live checks passed). Full write-up with the forced-mismatch results and bugs found: [MEMORY.md](MEMORY.md).
- **n:** 5 replays per recordable scenario, hybrid decider. `cua_act` wall time, `median (min-max)` ms:

| Scenario | Normal loop | Replay | Hit rate | Correct |
|---|---:|---:|---:|---:|
| GTK form (Tier 1, accessibility tree) | 554 (486-577) | 632 (606-878), 1.14x slower | 5/5 | 5/5 |
| Chrome form (sandbox, CDP) | 367 (311-481) | 271 (254-319), about 96 ms faster | 5/5 | 5/5 |

GTK4, Qt6, relayout and dark-canvas flows cannot be recorded (OCR or pixel targets are refused at record time) and fell back to the normal loop (0/2 hits, 2/2 correct each). The default stays `off` because replay is not clearly faster. Replay against a slow model decider was not measured.

## Known gaps

- Single machine, shared and loaded; no other hardware was tested.
- No vision-agent baseline.
- The decider set is one pass of 80 cases; the cloud-model results are one sample of a remote service.
- Benchmarks use small local apps and a local test page, not real websites.
- Ollama and OpenAI-compatible deciders were not benchmarked.

## Speed techniques

1. **Zero-glide daemon tuning:** `cua-driver` runs with `--glide-ms 0 --dwell-ms 0 --cursor-reduced-motion on` so hidden clicks do not wait for cursor animations.
2. **Rule-based fast path:** unambiguous controls are resolved locally in well under a millisecond. `cua_act` only reports `completed` after an observation taken after the last action shows the expected change and no new error; otherwise `unconfirmed` or `error_indicated`.
3. **Bounded AT-SPI degrade skip:** a window whose accessibility tree reads empty three times in a row skips it for a few observations and is then re-probed.
4. **Observation reuse and confirmed-write zero wait:** the loop reuses the observation taken during adaptive settle (20 ms polling) and skips settling after a synchronous `set_value`.
5. **Inline OCR self-heal:** controls missing from the accessibility tree trigger OCR on a window crop (at most 1600 px) without costing a retry turn.
6. **Warm sandbox pool, batching and concurrency gates:** a pre-booted empty sandbox is handed out in a few milliseconds; independent steps are batched; machine-wide gates queue extra agents instead of overloading the machine.

## Real-world examples

`benchmarks/real_world_examples.json` holds the verdict, passes/runs, median seconds and the number of steps that still
needed a native tool for each of the six examples in `examples/`. Reproduce with
`python3 scripts/run_examples.py --reps 3` (apps that are not installed are reported as skipped). Every example
verifies its result against ground truth (exported file, rendered image, page state), not against the tool's own status.
