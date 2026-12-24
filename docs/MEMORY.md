# Muscle Memory (Learned Semantic Replay Cache)

> This page is about the 1.x bridge ([LEGACY.md](LEGACY.md)). How Agent Desk remembers jobs is described in the [README](../README.md#jobs-it-has-done-before).

`omarchy-agent-cua` includes a learned replay cache (`engine/trace_memory.py`, integrated in `engine/mcp_bridge.py`) that records verified `cua_act` runs as reusable, privacy-safe semantic recipes and replays them on repeated goals with **zero decision-model calls**.

> **Status: opt-in, experimental. Default is `off`.** `DEFAULT_MEMORY_MODE` in `engine/mcp_bridge.py` stays `"off"`. Live runs (see "Measured results") showed replay is correct and fails safe, but it is not faster in a way that matters on the apps where it works, and it cannot record OCR/pixel-located apps at all. Pass `memory: "auto"` (or `"record-only"` / `"replay-only"`) per `cua_act` call to opt in.

## How It Works

### 1. Recording (Verified, Complete Runs Only)
When `cua_act` runs in `memory: "auto"` or `memory: "record-only"`, `BridgeServer` wraps the native `cua-driver` executor with a fail-open `TracingExecutor`:

- Only runs that end in `status: "completed"`, capture **every** mutating action kind faithfully, and pass verification (explicit completion or verified post-condition predicates on the post-action UI state) are stored.
- Runs containing unrepresentable actions (e.g. `double_click`, `right_click`, `drag`, `invoke_menu`, `browser_navigate`, `set_window_frame`, browser `press_key`/`hotkey`, or unsupported steps inside `run_steps`) are skipped rather than recorded with missing steps.
- **App identity**:
  - Desktop apps: normalized `app_id` / `window_class` / `app_name` (never window titles). Desktop windows belonging to known web browsers (or exposing a web document URL) are refused for desktop-only identity so recipes cannot cross-contaminate sites — use CDP `target_id` + `tab_id` for browser recipes.
  - Browsers: URL `origin` (`scheme://host[:port]`) + normalized `path_pattern` (numeric IDs -> `:id`, UUIDs -> `:uuid`, dates -> `:date`, emails -> `:email`, JWTs/hex/opaque tokens and segments after sensitive prefixes like `/reset/`, `/verify/`, `/invite/`, `/auth/` -> `:token`; query strings, fragments, and credentials are stripped; `file://` paths are redacted).
- **Semantic targets only**:
  - Each step stores canonical `role`, accessible `name` (or a one-way `name_hash` for content-bearing `listitem`/`treeitem`/`cell`/`link` rows so personal text is never persisted raw), document-title-free `container_path`, sibling disambiguation index `nth`, state `preconditions` (`enabled`, `checked`, `selected`), and browser `cdp_selector` when present.
  - Raw pixel coordinates, empty target names (without `cdp_selector`/`name_hash`), and dead snapshot handles (`element_token`, browser `ref`) are **never** stored as recipe targets.
- **Parameterised slots**:
  - Values passed via `text_inputs`, observed during `set_value` / `type_text` / `browser_type` / `browser_select`, or embedded in common goal patterns (`export as hero.png`, `type "foo" into "Title"`, `type 7 into quantity`, `set X to "Y"`, `search for "Z"`) become `{slot:<name>}` placeholders.
  - Both multi-character and single-character typed values are parameterized and scrubbed; if any literal typed value remains unextracted in a recipe before write, recording refuses to persist the recipe.

### 2. Matching (Exact First, Then Conservative Fuzzy)
1. **App identity gate**: Only non-quarantined recipes with the exact same desktop `app_id` or browser `(origin, path_pattern)` are eligible.
2. **Pass 1 — Exact normalized match**: Matches either direct normalized template equality or anchored `{slot:<name>}` template extraction (so `"export as hero.png"` and `"export as logo.png"` hit the exact same recipe with different bound slot values).
3. **Pass 2 — Conservative fuzzy match**: Preserves single-character alphanumeric tokens and requires all of:
   - Unambiguous binding of all required recipe slots.
   - Zero antonym, negation, or polarity conflicts (`on`/`off`, `not`, `no`, `never`, `un*`, `dis*`, `public`/`private`, `export`/`import`, `check`/`uncheck`, `confirm`/`cancel`, etc.).
   - Identical number tokens and number words (`1` vs `9`, `5` vs `15`, `once` vs `twice`).
   - Exact content-token multiset equality modulo pure grammatical filler stop words (`please`, `and`, `the`, …) and narrow non-destructive UI verb synonyms (`click`/`tap`, `select`/`choose`/`pick`) — different fields, controls, counts, adjectives, or target objects never fuzzy-match.
   - Preservation of non-slot quoted UI control labels.
   - High token Jaccard (`>= 0.72`), sequence similarity (`>= 0.78`), combined score (`>= 0.76`), and unambiguous margin over runner-up (`>= 0.06`).
   - **When in doubt, does not match** and falls through to normal `cua_act`.

### 3. Target-Pinned Replay, Safe Batching & Mid-Replay Fallback
- **Strict target resolution**: `resolve_semantic_target` refuses empty targets, enforces exact role matching (no cross-role fallback), and verifies `container_path` even when only one element matches by role and name.
- **Target pinning & bridge guardrails**: Every replayed action — including `hotkey`, `press_key`, `scroll`, and every nested step of a batched `run_steps` — is pinned to the caller's `pid`/`window_id` (desktop) or `target_id`/`tab_id` (browser, using `browser_pointer` for scroll and refusing un-pinnable browser keystrokes). `BridgeServer._call_native` enforces main-desktop guardrails (`BLOCKED_MAIN_TOOLS`, `delivery_mode="background"`, `foreground_fallback=False`) and sandbox foreground defaulting on both top-level `run_steps` and every nested step (`{tool, args}` and `{<tool>: args}` shorthand).
- **Safe batching boundaries**: Desktop recipes use 1 batched `run_steps` call only when all steps can be safely verified by `run_steps` (no OCR/hashed targets, no `checked` expects, no mid-batch `checked`/`selected` preconditions, and no unverified cross-screen `container_path`). Recipes with mid-batch checkboxes or cross-screen containers automatically run step-by-step so a control already in the target state is never toggled back.
- **Mid-replay mismatch & fail-open**: On the first resolution, precondition, action, or verification failure, replay halts immediately. If a batched `run_steps` sub-step fails in the `expect`/`verify` phase (meaning its action already ran), it is counted as executed so the residual goal handed to `cua_act` never repeats it. Any internal exception in the memory layer (probe, match, replay, bookkeeping, tracing, or store I/O) fails open so `cua_act` still completes via the normal loop and reports the error only under `result.memory.error`.

### 4. Learning Hygiene
- Each recipe tracks `success_count`, `failure_count`, `consecutive_failures`, `baseline_elapsed_ms`, `avg_replay_ms`, and `total_time_saved_ms`.
- After `N` consecutive replay failures (default `3`, override via `OMARCHY_CUA_MEMORY_QUARANTINE_FAILURES`), the recipe is **quarantined** and skipped on future lookups.
- A subsequent successful, verified normal `cua_act` run for the same `(app_identity, goal_template)` replaces the quarantined recipe and resets its failure counters.
- Store size is capped with deterministic LRU eviction using a monotonic `access_seq` counter (default `256`, override via `OMARCHY_CUA_MEMORY_MAX_RECIPES`).

### 5. Safety & Privacy
- **Storage**: `${XDG_STATE_HOME:-~/.local/state}/omarchy-agent-cua/memory/recipes.json` (override via `OMARCHY_CUA_MEMORY_FILE`, validated against path traversal and system directories).
  - Newly created store directories use mode `0700` (pre-existing directories such as `$HOME` are never chmod'ed); recipe and lock files use `0600`.
  - Symlinks are refused TOCTOU-safely via `O_NOFOLLOW` + `fstat`. Recipe IDs are strictly validated (`^rcp_[0-9a-f]{12}$`).
  - Writes use temp file + `fsync` + atomic `os.replace` under `fcntl.flock` so concurrent bridge processes never corrupt or lose writes.
  - Corrupt store files are quarantined to unique `recipes.json.corrupt.<ns>.<rand>` backups (bounded to 5 files) and malformed field values (e.g. non-integer counters or non-dict `stats`) are handled safely without crashing.
  - All regexes over goal/label text are linear-time with input length caps.
- **Never persisted in plaintext**: typed text values (including 1-char values), passwords, clipboard contents, screenshots, window titles, URL query strings/fragments/path tokens, dead element tokens/refs, or content-bearing row labels (hashed via `name_hash`). Runs touching `password text` fields or clipboard tools are skipped for recording.
- **Destructive-action guardrail**: Goals, slot values (`text_inputs`), and recorded step targets/containers containing destructive verbs/phrases (English synonyms/inflections, common European languages, or non-ASCII scripts fail-closed) are **neither auto-recorded nor auto-replayed** unless the caller explicitly sets `allow_destructive_replay: true`.

## MCP Tools & `cua_act` Parameters

### `cua_act` additions
- `memory`: `"off"` *(default, opt-in feature)* | `"auto"` | `"record-only"` | `"replay-only"`
  - `"off"`: Bypass muscle memory completely (exact passthrough to normal `cua_act`).
  - `"auto"`: Try replay; on miss/fallback run normal `cua_act` and record verified runs.
  - `"record-only"`: Skip replay; run normal `cua_act` and record verified runs.
  - `"replay-only"`: Try replay; on miss/fallback run normal `cua_act` without recording new recipes.
- `allow_destructive_replay`: `boolean` *(default `false`)* — opt in to recording/replaying destructive goals.

### `cua_act` result fields
In addition to all existing fields, `cua_act` reports:
- `memory_hit`: `bool`
- `steps_replayed`: `int`
- `steps_decided`: `int`
- `time_saved_ms_est`: `int`
- `memory`: detailed object with `mode`, `hit`, `match_type`, `match_score`, `recipe_id`, `recorded`, `record_skip_reason`, `fallback`, `fallback_reason`, `quarantined`, `destructive_refused`, and `error`.

### Memory management MCP tools
- `cua_memory_list` — list recipes (`app_id?`, `include_quarantined?`, `limit?`) and store statistics.
- `cua_memory_inspect` — inspect one recipe in full (`recipe_id`).
- `cua_memory_forget` — delete one recipe (`recipe_id` or `goal` + `app_id`).
- `cua_memory_clear` — clear recipes (`app_id?`, `quarantined_only?`).

## CLI Subcommands

```bash
bin/omarchy-agent-cua memory list [--app APP] [--hide-quarantined] [--limit N]
bin/omarchy-agent-cua memory inspect <recipe_id>
bin/omarchy-agent-cua memory forget <recipe_id>
bin/omarchy-agent-cua memory clear [--app APP] [--quarantined-only]
bin/omarchy-agent-cua memory stats
```

`python3 -m engine.trace_memory <same subcommands>` is equivalent. Pass `--store /path/to/recipes.json` to target a custom store file.

## Telemetry

Replay hits and fallbacks emit standard `record_decision_event` entries (`backend: "trace-memory"`, `model: "recipe-v1"`, `bypassed: true` on hit) and additively maintain a `memory` counter object (`hits`, `misses`, `replays_ok`, `replays_failed`, `fallbacks`, `recipes_recorded`, `destructive_refused`, `time_saved_ms`) inside `telemetry.json` without changing `schema_version: 1`.

## Measured Results (live, real apps)

Data: `benchmarks/memory_live.json`. Decider `hybrid`, 5 replays per recordable scenario, each against a temporary store. Every run asserts ground truth (the app's own result file or page submission) and that the `cua_act` status agrees with it. Times are `cua_act` wall time in ms, median (min-max). "Normal" is `memory: off`, "replay" is a memory hit with a different typed value.

| Scenario | Normal | Replay | Hit rate | Correct | Notes |
|---|---|---|---|---|---|
| GTK form, Tier 1 hidden workspace (AX) | 554 (486-577) | 632 (606-878) | 5/5 | 5/5 new value | replay about 1.14x slower, decider time 0 ms in replay vs 6 ms normal |
| Chrome form, sandbox (CDP) | 367 (311-481) | 271 (254-319) | 5/5 | 5/5 new value | replay about 96 ms faster (0.74x) |
| GTK4 export dialog | 1298 | not recordable | 0/2 | 2/2 | `ocr_target_not_replayable`, normal loop used |
| Qt6 in sandbox | 1755 | not recordable | 0/2 | 2/2 | Qt6 exposes only the window to AX in this build, so targets are OCR/pixel only |
| Relayout, dark_ocr | 1578, 1002 | not recordable | 0/2 | 2/2 each | OCR/pixel targets |
| neg_validation | n/a | n/a | never recorded, never hit | status `error_indicated` | an app-rejected run is never learned |

A second, separate regression run with memory off (`tests/e2e_benchmark.py --reps 3`, gtk4, qt6, chrome, neg_validation, relayout) passed 15/15 and the focus invariant held.

**Forced mismatches** (an app instance whose initial state differs from the recorded one):
- GTK form, Details tab already selected: fallback at `step_0:precondition_failed:selected=True`, nothing replayed, the normal loop completed with correct output.
- GTK form, Owner field renamed: batch failed at `step_2:find:not_found` after 2 executed steps, the residual goal started after them, nothing was re-sent, nothing was written to the result file (the normal loop also cannot complete this variant). After 3 consecutive failures the recipe was quarantined and not tried again.
- Chrome form, Notify pre-checked: fallback at `step_4:precondition_failed:checked=True` after 4 executed steps (a checkbox is never toggled blind). The final page state was correct, but the loop reported `escalate_system2` rather than `completed`, so status and ground truth did not agree there. This is the conservative direction (under-claiming), not a false completed.
- In no run was there a false `completed`, a repeated action, or a wrong write. But not every mismatch run finished the task: both GTK "Owner field renamed" runs (2 of the 4 GTK mismatch runs) ended `escalate_system2` with no output, because the task was impossible on that variant, and both Chrome mismatch runs reported `escalate_system2` although the page state was correct (under-reporting). Fail-safe here means nothing wrong was done or claimed, not that every task completed.

### Why the default stays off
Auto would be justified only if replay were correct everywhere (it was in the benchmark), mismatches failed safe without a wrong write or false `completed` (they did, though some could not finish the task), nothing sensitive was stored (clean), and replay were clearly faster by a margin that matters (it was not): about +78 ms (slower) on the Tier-1 form and about 96 ms faster on the sandbox browser form. The normal loop's deterministic deciders already cost 6-26 ms on these forms, so replay mostly removes decider time that was not the bottleneck. Replay should pay off when the normal loop needs slow model decisions, but that was not measured. `auto` also adds a probe to every miss (about 25 ms on AX windows, about 170-250 ms on windows without an AX tree).

### Browser replay and typed values (fixed after the benchmark)
A review found that when several `browser_type`/`browser_select` steps ran back to back on one snapshot, the per-step value checks (`element_value_slot`) of all but the last field were skipped, and the final post-condition (`Submit` gone, status contains `created`) does not check values. A replay that typed a wrong value into an earlier field could therefore still report `completed`. The replay now defers those checks and verifies them together at the next observation, before the submit click (regression test `TestBrowserReplayVerifiesBatchedTypedValues`). The published benchmark numbers were measured before this fix; it adds no extra driver round trip, but they were not re-measured live.

### Live validation of the integration assumptions
- **run_steps failure schema**: a failed batch returns `isError` with structured `{code, executed (includes the failed step), failed_step, steps[] with {index, ok, phase: find|action|expect, code: not_found|unexpected_state|stale_observation, message}, total, observation}`. There is no `error` or `action_ok` key. Replay parses exactly this; `phase=expect` counts as executed, `stale_observation` means nothing was sent and the batch is retried from that step.
- **run_steps observe**: by default it is a diff (`since_status: diff|no_change`). `since: null` is needed for the full tree and `tree_format: "both"` for status-line text (only in the markdown). Replay now requests both. A click effect can land about 200 ms after the driver returns on a hidden workspace, so confirmation polls up to 1.5 s.
- **Sandbox Qt6**: not applicable. AX exposes only the window, so Qt6 runs are refused at record time rather than recorded and failing later.
- **Main-desktop Tier 1**: every request that reached cua-driver during replay was `get_window_state` or `run_steps` with `delivery_mode` background and no `foreground_fallback`. hyprctl sampling showed no hidden workspace visible or active, and active window, monitors and cursor position unchanged.
- **Browser pinning**: with two windows on the same origin (target and decoy) in both launch orders, every browser call carried the target `target_id`/`tab_id`, the decoy was untouched, and no desktop-level input tool was used.

### Bugs found by the live runs and fixed
1. Browser URL was not read from `structured["page"]["url"]`, so no browser recipe had an identity.
2. A typed value such as `bob` matched the role `combobox`, refusing valid recipes; structural keys are now skipped in the leak scan (real leaks are still refused).
3. Recipes with OCR, pixel or unnamed targets were recorded but could never replay; they are now refused at record time.
4. False `completed` on replay when the Save click had not yet landed: the post-condition had no effect check, observations used the element-only tree, were diffs, and were read once. Now `tree_format both`, `since: null`, a settle poll, a generic status keyword (saved, exported, ...) even when the line contains the typed value, and recipes whose last step has no effect check are not recorded.
5. When every step had replayed but the post-condition failed, the normal loop was re-run from the top and clicked the form fields again; replay now returns `unconfirmed` and repeats nothing.
6. `stale_observation` from run_steps was treated as a hard failure; it is now retried from the failed step only.
7. Failure parsing used keys that do not exist in the real schema; it now uses `phase`/`code`/`index`, and "unsupported" is detected only when the result has no batch report.
8. Browser replay used the slow `dom_event` route and an unconditional `replace`; it now mirrors the loop (trusted/foreground clicks inside a sandbox, `dom_event` on the main desktop, `replace` only when the field has a value), which took replay from 2.7x slower to 0.74x.
9. The benchmark's local test server was single threaded, so Chrome's idle preconnect socket could block the page's POST (a test-harness flake, not a cache bug).

Each fix has a unit test in `tests/test_trace_memory_live_fixes.py`.

### Limitations
- Only AX or CDP addressable, non-destructive, text/click/select flows are replayable. Canvas, OCR-only and Qt6-in-sandbox apps are never replayed.
- All Python-launched apps share the app id `python3`, so their recipes share an identity.
- The benchmark apps are small local forms. Real-world sites with dynamic layouts, logins or slow pages were not measured.
- Replay speedup against a slow vision/LLM decider was not measured.
- A recipe is quarantined after 3 consecutive failures (a layout change costs up to 3 wasted attempts first).
- Memory telemetry (counts and app class only) is written to the normal telemetry file even for temporary stores.

### Reproduce
```bash
python3 tests/memory_benchmark.py --replays 5 --mismatches 2 --out /tmp/memory_bench.json   # the published benchmarks/memory_live.json merges this and the validation run
python3 tests/memory_validation.py --out /tmp/memory_validation.json
python3 tests/e2e_benchmark.py --reps 3 --scenarios gtk4,qt6,chrome,neg_validation,relayout --deciders hybrid --out /tmp/e2e.json
python3 -m unittest discover -s tests
```
All three live scripts use temporary stores and hidden `name:cua-*` workspaces or private sandboxes only.
