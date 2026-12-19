# Example: "smoke-test my web app while I keep coding"

A coding agent is asked: *"smoke-test the sign-up and settings flows and tell me what is broken."*
`run.py` does that through the Agent CUA MCP bridge, in a real Google Chrome (throw-away profile
from `cua_launch_browser`) inside a private nested Hyprland sandbox, so the developer's cursor,
focus, windows and workspaces are never touched.

## What is in here

- `app/server.py`: TaskNest, a small stdlib-only (`http.server`) app: `/signup` (client- and
  server-side validation), `/settings` (three toggles + a language dropdown), `/items` (add/delete list).
  It keeps state in memory and writes every request to a JSON-lines log.
  **One bug is planted on purpose**: the settings save handler reads the wrong key for the
  "Weekly digest" toggle, so that toggle is never stored while the API still answers `ok` and the UI says
  "Settings saved".
- `run.py`: the whole use case. Prints each step with timing, writes `report.md`, checks ground truth,
  exits 0/1. Options: `--keep` (leave the sandbox up), `--record out.mp4` (grabs frames from the nested
  headless output only, with the animated agent cursor), `--report path`.
- `report.md`: the findings report from the last run (generated from what the tool observed in the page).

## Goals given to the agent (`cua_act`, text values passed as `text_inputs`)

1. `Type "ab" into Username, type "nope" into Email, type "123" into Password, type "456" into Confirm password, and click "Create account"`
2. `Type "admin" into Username, type "qa@example.test" into Email, type "correct-horse-9" into Password, and click "Create account"`
   (then `Type "correct-horse-9" into Confirm password` and `Click "Create account"`, see Known problems)
3. `Type "qa_tester" into Username and click "Create account"`
4. `Click "Settings"`, `Uncheck "Email notifications", check "Weekly digest", and check "Public profile"`,
   `Select "Deutsch" from "Language"`, `Click "Save settings"`
5. reload `/settings` with `browser_navigate`, read the toggles back with `get_browser_state`
6. `Click "My list"`, `Type "Buy milk" into New item and click "Add item"`, `Click "Delete Write release notes"`

After each phase the page outline (`get_browser_state`) is read back: validation messages per field, whether they
clear when the data is corrected, the welcome page, toggle/dropdown state after reload, list contents.

## Ground truth (independent of the tool)

The server's request log and stored state: client-side validation produced no POST, the duplicate username
was rejected server-side, `qa_tester` was created, the settings POST contained `weekly_digest=true`
but the stored value is `false` while the other three settings were stored, the list ended as `["Buy milk"]`.
Plus: the report must name exactly one finding, the Weekly digest toggle, and must not accuse the working features.

## Requirements

Omarchy with the Agent CUA bridge and `cua-driver` running, Google Chrome, `grim` + `ffmpeg` (only for
`--record`). Python stdlib only. `python3 run.py` takes about 15-20 s.

## Expected output

`RESULT: PASS` and a report like:

    ## What is broken
    - **'Weekly digest' persists after reload** (settings): expected `True`, observed `False`.
      - Server log: the browser sent `weekly_digest=true` in `POST /api/settings`, the server answered ok, but the stored value is `false`. ...

## Known problems with the tool found while building this (details in the run notes)

- **Password fields:** the sign-up form uses a masked *text* input instead of `type=password`. With a real
  password field, Chrome shows its native "Save password?" bubble after sign-up; it covers the page, is not in the
  accessibility tree or `cua_locate`, pointer clicks on it are refused (`foreground_unavailable`) and `Escape` is
  sent in foreground mode with no effect, so an agent cannot dismiss it.
- **Two fields, same kind of value:** in one `cua_act` call, `text_inputs` `{"password": X, "confirm": X}` (same value) or
  keys `"password"` / `"confirm password"` typed both values into "Password" and left "Confirm password" empty,
  yet `cua_act` reported `completed`. `run.py` detects the empty confirm field and fills it in a separate call.
- **Step order:** `Type "..." into Confirm password and click "Create account"` once clicked the button first and typed
  afterwards, so `run.py` types and clicks in separate calls.
- **Validation errors are not recognised as errors:** after submitting bad data `cua_act` returned `completed`
  (not `error_indicated`) because messages like "Passwords do not match" or "Enter a valid email address" contain none of
  the keywords the engine looks for, so `run.py` reads the messages itself.
