# Muscle Memory (Learned Semantic Replay Cache)

`omarchy-agent-cua` includes a learned replay cache (`engine/trace_memory.py`, integrated in `engine/mcp_bridge.py`) that records verified `cua_act` runs as reusable, privacy-safe semantic recipes and replays them on repeated goals with **zero decision-model calls**.

> **Default mode**: `DEFAULT_MEMORY_MODE` in `engine/mcp_bridge.py` is currently `"off"` until live replay validation is completed. Pass `memory: "auto"` (or `"record-only"` / `"replay-only"`) per `cua_act` call to opt in.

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
- `memory`: `"off"` *(current default)* | `"auto"` | `"record-only"` | `"replay-only"`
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
python3 -m engine.trace_memory list [--app APP] [--hide-quarantined] [--limit N]
python3 -m engine.trace_memory inspect <recipe_id>
python3 -m engine.trace_memory forget <recipe_id>
python3 -m engine.trace_memory clear [--app APP] [--quarantined-only]
python3 -m engine.trace_memory stats
```

Pass `--store /path/to/recipes.json` to target a custom store file.

## Telemetry

Replay hits and fallbacks emit standard `record_decision_event` entries (`backend: "trace-memory"`, `model: "recipe-v1"`, `bypassed: true` on hit) and additively maintain a `memory` counter object (`hits`, `misses`, `replays_ok`, `replays_failed`, `fallbacks`, `recipes_recorded`, `destructive_refused`, `time_saved_ms`) inside `telemetry.json` without changing `schema_version: 1`.
